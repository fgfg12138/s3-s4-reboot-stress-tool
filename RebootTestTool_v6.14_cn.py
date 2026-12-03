#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Windows 循环重启测试工具 v6.14
- 修复 PyInstaller 单文件打包后路径错误问题
- 日志、配置文件始终保存在 exe 所在目录
- 默认设备列表为空，用户需自己添加设备

v6.14 (2026-07-28)
  - [新增] show_pass_dialog() 添加居中计算逻辑
  - [新增] show_fail_dialog() 添加居中计算逻辑
  - [修复] 修复超时回调泄漏，点击确定后取消超时回调

v6.13 (2026-06-30)
  - 停止测试时自动移除开机自启动（下次不会自动运行）
  - 暂停后关机再开机：不自启，等待用户手动开始
  - 暂停后点停止再关机：移除自启任务
  - 直接点停止再关机：移除自启任务

v6.12 (2026-06-25)
  - InstanceId 精准匹配，避免设备名 #编号 变更导致误判
  - 首次匹配时自动学习 InstanceId 映射并持久化
  - 缺失/改名时日志带 InstanceId 或当前名称提示
  - on_stop 停止后同步刷新异常次数 UI 显示
  - 裸 except: 改为 except Exception:
  - 清理死代码及文件末尾空字节
"""

import os
import sys
import subprocess
import json
import datetime
import re
import tkinter as tk
from tkinter import messagebox, scrolledtext
import ctypes
import threading
import time

# ---------------------------------------------------------------------------
# 获取程序所在目录（正确处理 PyInstaller 打包）
# ---------------------------------------------------------------------------
def get_base_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    else:
        return os.path.dirname(os.path.abspath(__file__))

SCRIPT_DIR = get_base_dir()
COUNT_FILE = os.path.join(SCRIPT_DIR, "reboot_count.json")
DEVICE_LIST_FILE = os.path.join(SCRIPT_DIR, "device_list.txt")
LOG_DIR = os.path.join(SCRIPT_DIR, "log")

APP_NAME = "RebootTestTool"
AUTO_START_FLAG = "--auto" in sys.argv
VERSION = "v6.13"

# ---------------------------------------------------------------------------
# 管理员权限检测与提权
# ---------------------------------------------------------------------------
def is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin()
    except Exception:
        return False

def run_as_admin():
    if is_admin():
        return True
    safe_args = subprocess.list2cmdline(sys.argv[1:])
    if getattr(sys, "frozen", False):
        params = safe_args
    else:
        params = f'"{os.path.abspath(sys.argv[0])}" {safe_args}'
    try:
        ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, params, None, 1
        )
        sys.exit(0)
    except Exception as e:
        if "--auto" not in sys.argv:
            messagebox.showerror("权限不足", f"需要管理员权限才能运行。\n错误: {e}")
        sys.exit(1)

# ---------------------------------------------------------------------------
# 启动项管理
# ---------------------------------------------------------------------------
def is_in_startup():
    try:
        res = subprocess.run(["schtasks", "/query", "/tn", APP_NAME],
                             capture_output=True, text=True,
                             creationflags=subprocess.CREATE_NO_WINDOW)
        return res.returncode == 0
    except Exception:
        return False

def add_to_startup():
    if not is_admin():
        messagebox.showwarning("权限不足", "添加自启动需要管理员权限。")
        return False
    try:
        if getattr(sys, "frozen", False):
            cmd = f'"{sys.executable}" --auto'
        else:
            cmd = f'"{sys.executable}" "{os.path.abspath(sys.argv[0])}" --auto'
        subprocess.run(["schtasks", "/delete", "/tn", APP_NAME, "/f"],
                       capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        res = subprocess.run([
            "schtasks", "/create", "/tn", APP_NAME, "/tr", cmd,
            "/sc", "onlogon", "/rl", "highest", "/f"
        ], capture_output=True, text=True,
           creationflags=subprocess.CREATE_NO_WINDOW)
        return res.returncode == 0
    except Exception as e:
        print(f"[ERROR] 添加启动项失败: {e}")
        return False

def remove_from_startup():
    try:
        subprocess.run(["schtasks", "/delete", "/tn", APP_NAME, "/f"],
                       capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        return True
    except Exception:
        return False

# ---------------------------------------------------------------------------
# 持久化（含原子保存 + fsync）
# ---------------------------------------------------------------------------
def load_reboot_count():
    default = {
        "count": 0,
        "last_reboot_time": None,
        "log_file": None,
        "target_count": 0,
        "all_ok_so_far": True,
        "countdown_seconds": 15,
        "failed_count": 0,
        "ignore_yellow": False,
        "device_map": {},
        "paused_by_user": False,
    }
    if os.path.exists(COUNT_FILE):
        try:
            with open(COUNT_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            for k, v in default.items():
                data.setdefault(k, v)
            return data
        except Exception:
            pass
    return default.copy()

def save_reboot_count(data):
    tmp = COUNT_FILE + ".tmp"
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, COUNT_FILE)
    except Exception as e:
        print(f"[ERROR] 保存计数失败: {e}")

def reset_reboot_count():
    data = load_reboot_count()
    data["count"] = 0
    data["last_reboot_time"] = None
    data["log_file"] = None
    data["all_ok_so_far"] = True
    data["failed_count"] = 0
    save_reboot_count(data)
    return data

def get_or_create_log_file(data):
    log_file = data.get("log_file")
    if log_file and os.path.exists(log_file):
        return log_file, data
    os.makedirs(LOG_DIR, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    new_log = os.path.join(LOG_DIR, f"reboot_log_{timestamp}.txt")
    data["log_file"] = new_log
    save_reboot_count(data)
    return new_log, data

# ---------------------------------------------------------------------------
# 设备列表管理
# ---------------------------------------------------------------------------
def load_device_list():
    if os.path.exists(DEVICE_LIST_FILE):
        try:
            with open(DEVICE_LIST_FILE, 'r', encoding='utf-8') as f:
                return [line.strip() for line in f if line.strip()]
        except Exception:
            pass
    return []

def save_device_list(devices):
    try:
        with open(DEVICE_LIST_FILE, 'w', encoding='utf-8') as f:
            for d in devices:
                f.write(d + '\n')
    except Exception as e:
        print(f"[ERROR] 保存设备列表失败: {e}")

def get_all_device_names():
    try:
        ps_cmd = (
            "Get-PnpDevice -PresentOnly | "
            "Select-Object -ExpandProperty FriendlyName | "
            "Where-Object { $_ } | Sort-Object -Unique"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True, text=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW
        )
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    except Exception:
        return []

# ---------------------------------------------------------------------------
# 日志记录（增加 fsync + 版本信息）
# ---------------------------------------------------------------------------
def log_reboot(log_file, count, user_results, extra_yellows, has_error_this_time=False, version=VERSION, ignore_yellow=False):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"\n========== 第 {count} 次重启 ==========",
        f"重启时间: {now}",
        f"工具版本: {version}",
        f"本次检查是否有异常: {'是' if has_error_this_time else '否'}",
    ]
    if ignore_yellow:
        lines.append("（黄感不计入异常模式）")
    lines.append("指定设备状态检查结果:")
    for name, status in user_results.items():
        lines.append(f"  - {name}: {status}")
    if extra_yellows:
        lines.append("系统中其他异常设备（黄感）:")
        for dev in extra_yellows:
            lines.append(f"    * {dev}")
    else:
        lines.append("系统中无其他异常设备。")
    lines.append("=================================\n")
    try:
        with open(log_file, 'a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
            f.flush()
            os.fsync(f.fileno())
    except Exception as e:
        print(f"[ERROR] 写入日志失败: {e}")

def log_final_summary(log_file, total_count, failed_count, all_ok, target_count, version=VERSION):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"\n========== 测试终止 ==========",
        f"结束时间: {now}",
        f"工具版本: {version}",
        f"总共完成重启次数: {total_count}",
        f"目标次数: {target_count if target_count > 0 else '无限循环'}",
        f"",
        f"***** 失败汇总 *****",
        f"异常次数: {failed_count} / {total_count}",
        f"异常率: {failed_count / total_count * 100:.1f}%" if total_count > 0 else "异常率: N/A",
        f"********************",
        f"",
        f"最终结果: {'✅ 通过（所有检查均正常）' if all_ok else '❌ 失败（出现过设备异常）'}",
    ]
    lines.append("=================================\n")
    try:
        with open(log_file, 'a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
            f.flush()
            os.fsync(f.fileno())
    except Exception as e:
        print(f"[ERROR] 写入日志失败: {e}")

# ---------------------------------------------------------------------------
# 设备检查（InstanceId 精准匹配，避免 #编号 漂移导致的误判）
# ---------------------------------------------------------------------------
def _strip_tag(name):
    """去掉设备名末尾的 ' #数字' 后缀，用于模糊匹配"""
    return re.sub(r'\s*#\d+\s*$', '', name).strip()

def check_devices(device_names, device_map=None):
    """检查设备状态，返回 (user_results, extra_yellows, device_map)

    匹配优先级：
      1. 已有 device_map → 按 InstanceId 精准定位
      2. 无映射 → 按 FriendlyName 精确匹配（不区分大小写）
      3. 仍无匹配 → 去掉 #数字 后缀模糊匹配

    参数：
      device_names : list[str]  用户填写的设备名列表
      device_map   : dict[str,str]  设备名 → InstanceId 映射
    返回：
      user_results    : dict[str,str]  设备名 → 状态描述
      extra_yellows   : list[str]  系统中未匹配的异常设备名
      device_map      : dict[str,str]  更新后的映射
    """
    if device_map is None:
        device_map = {}

    user_results = {}
    extra_yellow_devices = []
    device_map_out = {}
    matched_instance_ids = set()

    try:
        ps_cmd = (
            "Get-PnpDevice -PresentOnly | "
            "Select-Object Status, FriendlyName, Problem, InstanceId | "
            "ConvertTo-Json -Depth 3"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True, text=True, timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW
        )
        if proc.returncode != 0:
            for name in device_names:
                user_results[name] = "检查失败(PowerShell错误)"
            return user_results, extra_yellow_devices, device_map

        raw = proc.stdout.strip()
        if not raw:
            for name in device_names:
                user_results[name] = "检查失败(PowerShell无输出)"
            return user_results, extra_yellow_devices, device_map

        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        elif not isinstance(data, list):
            data = []

        # 建立索引: InstanceId → dev, FriendlyName_lower → dev
        by_iid = {}
        by_fn = {}
        by_base = {}  # base_lower → [dev, ...] 可能有多个同名设备
        for dev in data:
            iid = dev.get("InstanceId")
            fn = dev.get("FriendlyName")
            if not iid or not fn:
                continue
            by_iid[iid] = dev
            fn_lower = fn.lower()
            by_fn.setdefault(fn_lower, dev)
            base = _strip_tag(fn_lower)
            by_base.setdefault(base, []).append(dev)

        # ---------- 第一轮：按 device_map 的 InstanceId 匹配 ----------
        for name in device_names:
            iid = device_map.get(name)
            if iid and iid in by_iid:
                dev = by_iid[iid]
                fn = dev.get("FriendlyName", "")
                status = dev.get("Status", "Unknown")
                problem = dev.get("Problem", 0)
                is_error = (status != "OK") or (problem != 0 and problem is not None)

                if is_error:
                    user_results[name] = "❌ 存在但驱动异常"
                else:
                    # 检测编号变化
                    old_tag = re.search(r'#\d+', name)
                    new_tag = re.search(r'#\d+', fn)
                    if old_tag and new_tag and old_tag.group() != new_tag.group():
                        user_results[name] = f"✅ 存在且正常（当前名称: {new_tag.group()}）"
                    else:
                        user_results[name] = "✅ 存在且正常"

                device_map_out[name] = iid
                matched_instance_ids.add(iid)
                continue

            if iid and iid not in by_iid:
                # InstanceId 在系统中不存在 → 设备真正掉了
                short = iid.split("\\")[-1] if "\\" in iid else iid
                user_results[name] = f"❌ 缺失（未找到对应设备，实例路径: ...\\{short}）"
                device_map_out[name] = iid  # 保留记录，方便判断
                continue

            # 无映射 → 留给后续轮次
            user_results[name] = None

        # ---------- 第二轮：精确 FriendlyName 匹配（补遗漏） ----------
        for name in device_names:
            if user_results.get(name) is not None:
                continue
            dev = by_fn.get(name.lower())
            if dev is None:
                continue
            iid = dev.get("InstanceId", "")
            # 排除已被其他名字匹配的实例（同 InstanceId 不重复匹配）
            if iid in matched_instance_ids:
                user_results[name] = "✅ 存在且正常"
                continue
            status = dev.get("Status", "Unknown")
            problem = dev.get("Problem", 0)
            is_error = (status != "OK") or (problem != 0 and problem is not None)
            user_results[name] = "❌ 存在但驱动异常" if is_error else "✅ 存在且正常"
            device_map_out[name] = iid
            matched_instance_ids.add(iid)

        # ---------- 第三轮：模糊匹配（去掉 #数字 后缀） ----------
        for name in device_names:
            if user_results.get(name) is not None:
                continue
            base = _strip_tag(name.lower())
            candidates = by_base.get(base, [])
            # 找第一个未被匹配的
            chosen = None
            for dev in candidates:
                iid = dev.get("InstanceId", "")
                if iid not in matched_instance_ids:
                    chosen = dev
                    break
            if chosen is None:
                continue
            iid = chosen.get("InstanceId", "")
            fn = chosen.get("FriendlyName", "")
            status = chosen.get("Status", "Unknown")
            problem = chosen.get("Problem", 0)
            is_error = (status != "OK") or (problem != 0 and problem is not None)

            if is_error:
                user_results[name] = "❌ 存在但驱动异常"
            else:
                old_tag = re.search(r'#\d+', name)
                new_tag = re.search(r'#\d+', fn)
                if old_tag and new_tag and old_tag.group() != new_tag.group():
                    user_results[name] = f"✅ 存在且正常（当前名称: {new_tag.group()}）"
                else:
                    user_results[name] = "✅ 存在且正常"

            device_map_out[name] = iid
            matched_instance_ids.add(iid)

        # ---------- 仍未匹配的 → 缺失 ----------
        for name in device_names:
            if user_results.get(name) is None:
                user_results[name] = "❌ 缺失（未找到对应设备）"

        # ---------- 检测额外黄感（排除已匹配的设备） ----------
        for dev in data:
            fn = dev.get("FriendlyName", "")
            iid = dev.get("InstanceId", "")
            if not fn:
                continue
            if iid in matched_instance_ids:
                continue
            status = dev.get("Status", "Unknown")
            problem = dev.get("Problem", 0)
            is_error = (status != "OK") or (problem != 0 and problem is not None)
            if is_error:
                extra_yellow_devices.append(fn)

        extra_yellow_devices = sorted(set(extra_yellow_devices))

    except json.JSONDecodeError:
        for name in device_names:
            user_results[name] = "检查失败(PowerShell输出解析错误)"
        return user_results, extra_yellow_devices, device_map
    except Exception as e:
        for name in device_names:
            user_results[name] = f"检查失败({str(e)[:50]})"
        return user_results, extra_yellow_devices, device_map

    return user_results, extra_yellow_devices, device_map_out

# ---------------------------------------------------------------------------
# 执行重启（带返回值检测）
# ---------------------------------------------------------------------------
def do_reboot(app=None):
    res = subprocess.run(["shutdown", "/r", "/t", "0", "/f"],
                         capture_output=True, text=True,
                         creationflags=subprocess.CREATE_NO_WINDOW)
    if res.returncode != 0:
        if app is not None:
            app._log_status(f"⚠ 重启命令失败 (返回码: {res.returncode}): {res.stderr.strip()}")
        return False
    return True

# ---------------------------------------------------------------------------
# 自定义绿色/红色弹窗（指定父窗口 + 自动关闭超时，安全销毁）
# ---------------------------------------------------------------------------
def show_pass_dialog(parent=None, timeout=15000):
    win = tk.Toplevel(parent)
    win.title("测试完成")
    win.geometry("300x150")
    win.resizable(False, False)
    win.configure(bg="#d4ffd4")
    if parent:
        win.transient(parent)
        parent.update_idletasks()
        parent_x = parent.winfo_x()
        parent_y = parent.winfo_y()
        parent_w = parent.winfo_width()
        parent_h = parent.winfo_height()
        x = parent_x + (parent_w - 300) // 2
        y = parent_y + (parent_h - 150) // 2
        win.geometry(f"+{x}+{y}")
    else:
        win.update_idletasks()
        screen_w = win.winfo_screenwidth()
        screen_h = win.winfo_screenheight()
        x = (screen_w - 300) // 2
        y = (screen_h - 150) // 2
        win.geometry(f"+{x}+{y}")
    frame = tk.Frame(win, bg="#d4ffd4")
    frame.pack(expand=True, fill=tk.BOTH)
    tk.Label(frame, text="✓ PASS", font=("Microsoft YaHei", 24, "bold"), fg="green", bg="#d4ffd4").pack(pady=15)
    tk.Label(frame, text="所有设备检查正常，测试通过！", font=("Microsoft YaHei", 10), bg="#d4ffd4").pack()
    
    after_id = win.after(timeout, win.destroy)
    
    def on_ok():
        try:
            win.after_cancel(after_id)
        except tk.TclError:
            pass
        win.destroy()
    
    tk.Button(frame, text="确定", command=on_ok, width=10).pack(pady=10)
    win.grab_set()
    win.focus_force()
    win.wait_window()

def show_fail_dialog(parent=None, timeout=15000):
    win = tk.Toplevel(parent)
    win.title("测试完成")
    win.geometry("300x150")
    win.resizable(False, False)
    win.configure(bg="#ffd4d4")
    if parent:
        win.transient(parent)
        parent.update_idletasks()
        parent_x = parent.winfo_x()
        parent_y = parent.winfo_y()
        parent_w = parent.winfo_width()
        parent_h = parent.winfo_height()
        x = parent_x + (parent_w - 300) // 2
        y = parent_y + (parent_h - 150) // 2
        win.geometry(f"+{x}+{y}")
    else:
        win.update_idletasks()
        screen_w = win.winfo_screenwidth()
        screen_h = win.winfo_screenheight()
        x = (screen_w - 300) // 2
        y = (screen_h - 150) // 2
        win.geometry(f"+{x}+{y}")
    frame = tk.Frame(win, bg="#ffd4d4")
    frame.pack(expand=True, fill=tk.BOTH)
    tk.Label(frame, text="✗ FAIL", font=("Microsoft YaHei", 24, "bold"), fg="red", bg="#ffd4d4").pack(pady=15)
    tk.Label(frame, text="测试过程中出现过设备异常，请查看日志。", font=("Microsoft YaHei", 10), bg="#ffd4d4").pack()
    
    after_id = win.after(timeout, win.destroy)
    
    def on_ok():
        try:
            win.after_cancel(after_id)
        except tk.TclError:
            pass
        win.destroy()
    
    tk.Button(frame, text="确定", command=on_ok, width=10).pack(pady=10)
    win.grab_set()
    win.focus_force()
    win.wait_window()

# ---------------------------------------------------------------------------
# GUI 主类
# ---------------------------------------------------------------------------
class RebootTestApp:
    def __init__(self, root):
        self.root = root
        self.root.title("循环重启测试工具 v6.13")
        self.root.geometry("820x720")
        self.root.resizable(True, True)

        self.count_data = load_reboot_count()
        self.device_names = load_device_list()
        self.remaining = 0
        self.timer_running = False
        self.paused = False
        self.after_id = None
        self.reboot_after_id = None
        self.log_file = self.count_data.get("log_file")
        self._importing = False
        self.summary_written = False
        self._destroying = False
        self.test_active = False
        self._test_activity_this_session = False

        self._build_ui()

        if AUTO_START_FLAG:
            self.root.after(1000, self.auto_start)
        else:
            self._log_status("程序手动启动，请点击「开始测试」以开始循环。")

    # -----------------------------------------------------------------------
    # UI 构建
    # -----------------------------------------------------------------------
    def _build_ui(self):
        # 顶部大数字区域：重启次数
        count_frame = tk.Frame(self.root, bg="#f0f0f0", relief=tk.RIDGE, bd=2)
        count_frame.pack(fill=tk.X, padx=10, pady=(5, 0))
        tk.Label(count_frame, text="已重启次数", font=("Microsoft YaHei", 14), bg="#f0f0f0").pack(side=tk.LEFT, padx=10)
        self.lbl_count_value = tk.Label(count_frame, text=str(self.count_data.get('count', 0)),
                                         font=("Courier New", 32, "bold"), fg="#0066cc", bg="#f0f0f0")
        self.lbl_count_value.pack(side=tk.LEFT, padx=10, pady=5)

        self.lbl_failed_label = tk.Label(count_frame, text="异常次数", font=("Microsoft YaHei", 12), bg="#f0f0f0", fg="#cc3300")
        self.lbl_failed_label.pack(side=tk.LEFT, padx=(0, 2))
        self.lbl_failed_value = tk.Label(count_frame, text=str(self.count_data.get('failed_count', 0)),
                                          font=("Courier New", 20, "bold"), fg="#cc3300", bg="#f0f0f0")
        self.lbl_failed_value.pack(side=tk.LEFT, padx=(0, 15))

        btn_reset = tk.Button(count_frame, text="清空计数", command=self.on_reset_count, bg="#ffcc00")
        btn_reset.pack(side=tk.RIGHT, padx=10)

        # 倒计时大数字区域
        cd_frame = tk.Frame(self.root, bg="#e0e0e0", relief=tk.RIDGE, bd=2)
        cd_frame.pack(fill=tk.X, padx=10, pady=5)
        tk.Label(cd_frame, text="剩余倒计时", font=("Microsoft YaHei", 14), bg="#e0e0e0").pack(side=tk.LEFT, padx=10)
        self.lbl_remaining_value = tk.Label(cd_frame, text="--", font=("Courier New", 32, "bold"), fg="#cc3300", bg="#e0e0e0")
        self.lbl_remaining_value.pack(side=tk.LEFT, padx=10, pady=5)
        tk.Label(cd_frame, text="秒", font=("Microsoft YaHei", 14), bg="#e0e0e0").pack(side=tk.LEFT)

        # 控制面板
        control_frame = tk.LabelFrame(self.root, text="测试设置")
        control_frame.pack(fill=tk.X, padx=10, pady=5)

        row1 = tk.Frame(control_frame)
        row1.pack(fill=tk.X, padx=5, pady=5)
        tk.Label(row1, text="倒计时(秒):").pack(side=tk.LEFT, padx=5)
        self.entry_countdown = tk.Entry(row1, width=8)
        self.entry_countdown.pack(side=tk.LEFT, padx=5)
        saved_cd = self.count_data.get("countdown_seconds", 15)
        self.entry_countdown.insert(0, str(saved_cd))

        tk.Label(row1, text="目标次数(0=无限):").pack(side=tk.LEFT, padx=(15, 5))
        self.entry_target = tk.Entry(row1, width=8)
        self.entry_target.insert(0, str(self.count_data.get("target_count", 0)))
        self.entry_target.pack(side=tk.LEFT, padx=5)
        self.entry_target.bind("<KeyRelease>", lambda e: self._update_inf_check_state())
        self.entry_target.bind("<FocusOut>", lambda e: self._update_inf_check_state())

        self.inf_var = tk.IntVar()
        self.inf_check = tk.Checkbutton(row1, text="无限循环",
                                         variable=self.inf_var,
                                         command=self.on_inf_toggle)
        self.inf_check.pack(side=tk.LEFT, padx=10)

        self.status_label = tk.Label(row1, text="状态：未开始", fg="gray")
        self.status_label.pack(side=tk.RIGHT, padx=10)

        btn_frame = tk.Frame(control_frame)
        btn_frame.pack(fill=tk.X, pady=5)
        self.btn_start = tk.Button(btn_frame, text="开始测试", width=12, command=self.on_start, bg="#4caf50", fg="white")
        self.btn_start.pack(side=tk.LEFT, padx=5)
        self.btn_pause = tk.Button(btn_frame, text="暂停", width=10, command=self.on_pause, state=tk.DISABLED)
        self.btn_pause.pack(side=tk.LEFT, padx=5)
        self.btn_resume = tk.Button(btn_frame, text="继续", width=10, command=self.on_resume, state=tk.DISABLED)
        self.btn_resume.pack(side=tk.LEFT, padx=5)
        self.btn_stop = tk.Button(btn_frame, text="停止测试", width=10, command=self.on_stop, bg="#f44336", fg="white", state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=5)

        # 设备列表区域
        dev_frame = tk.LabelFrame(self.root, text="设备精确名称列表（从设备管理器复制，每行一个）")
        dev_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        self.txt_devices = scrolledtext.ScrolledText(dev_frame, height=6)
        self.txt_devices.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)
        self.txt_devices.insert(tk.END, '\n'.join(self.device_names))

        dev_btn_frame = tk.Frame(dev_frame)
        dev_btn_frame.pack(fill=tk.X, padx=5, pady=2)
        tk.Button(dev_btn_frame, text="保存设备列表", command=self.on_save_devices).pack(side=tk.LEFT, padx=5)
        tk.Button(dev_btn_frame, text="从设备管理器导入", command=self.import_devices).pack(side=tk.LEFT, padx=5)
        tk.Label(dev_btn_frame, text="提示：名称必须与设备管理器完全一致", fg="gray").pack(side=tk.LEFT, padx=10)

        # 高级选项区域
        adv_frame = tk.LabelFrame(self.root, text="高级选项")
        adv_frame.pack(fill=tk.X, padx=10, pady=5)
        self.ignore_yellow_var = tk.IntVar(value=self.count_data.get("ignore_yellow", False))
        tk.Checkbutton(adv_frame, text="检测到黄感不计入异常（日志中仍会记录）",
                        variable=self.ignore_yellow_var).pack(anchor=tk.W, padx=10, pady=5)

        # 运行状态日志区域
        status_frame = tk.LabelFrame(self.root, text="运行状态")
        status_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        self.txt_status = scrolledtext.ScrolledText(status_frame, height=10, state=tk.DISABLED)
        self.txt_status.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        # 底部自启动控制栏
        bottom_frame = tk.Frame(self.root)
        bottom_frame.pack(fill=tk.X, padx=10, pady=5)

        self.startup_var = tk.StringVar(value="已添加" if is_in_startup() else "未添加")
        tk.Label(bottom_frame, textvariable=self.startup_var).pack(side=tk.LEFT, padx=5)
        tk.Button(bottom_frame, text="添加自启动", command=self.on_add_startup).pack(side=tk.LEFT, padx=5)
        tk.Button(bottom_frame, text="移除自启动", command=self.on_remove_startup).pack(side=tk.LEFT, padx=5)
        tk.Button(bottom_frame, text="打开日志文件夹", command=self.on_open_log_dir).pack(side=tk.LEFT, padx=5)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._update_inf_check_state()

    # -----------------------------------------------------------------------
    # 辅助方法
    # -----------------------------------------------------------------------
    def _update_inf_check_state(self):
        try:
            val = int(self.entry_target.get().strip())
            self.inf_var.set(1 if val == 0 else 0)
        except Exception:
            self.inf_var.set(0)

    def on_inf_toggle(self):
        if self.inf_var.get():
            self.entry_target.delete(0, tk.END)
            self.entry_target.insert(0, "0")
        else:
            if self.entry_target.get().strip() == "0":
                self.entry_target.delete(0, tk.END)
                self.entry_target.insert(0, "100")

    def _log_status(self, msg):
        def _update():
            if self._destroying:
                return
            now = datetime.datetime.now().strftime("%H:%M:%S")
            self.txt_status.config(state=tk.NORMAL)
            self.txt_status.insert(tk.END, f"[{now}] {msg}\n")
            self.txt_status.see(tk.END)
            self.txt_status.config(state=tk.DISABLED)
        try:
            self.root.after(0, _update)
        except tk.TclError:
            pass

    def _stop_timer(self):
        self.timer_running = False
        self.paused = False
        if self.after_id:
            try:
                self.root.after_cancel(self.after_id)
            except tk.TclError:
                pass
            self.after_id = None
        if self.reboot_after_id:
            try:
                self.root.after_cancel(self.reboot_after_id)
            except tk.TclError:
                pass
            self.reboot_after_id = None

    def _timer_tick(self):
        if not self.timer_running:
            return
        if self.paused:
            self.after_id = self.root.after(200, self._timer_tick)
            return

        self.remaining -= 1
        self.lbl_remaining_value.config(text=str(max(self.remaining, 0)))

        if self.remaining <= 0:
            self.timer_running = False
            self._do_reboot_sequence()
            return

        self._log_status(f"倒计时: {self.remaining} 秒")
        self.after_id = self.root.after(1000, self._timer_tick)

    def _write_final_summary_once(self):
        if self.summary_written:
            return
        self.summary_written = True
        if self.log_file and os.path.exists(self.log_file) \
                and self.count_data.get("count", 0) > 0:
            log_final_summary(
                self.log_file,
                self.count_data.get("count", 0),
                self.count_data.get("failed_count", 0),
                self.count_data.get("all_ok_so_far", True),
                self.count_data.get("target_count", 0),
                version=VERSION
            )

    def _do_reboot_sequence(self):
        self._test_activity_this_session = True

        devices = self._get_device_list()
        ignore_yellow = self.count_data.get("ignore_yellow", False)

        if devices:
            self._log_status("倒计时结束，执行最终设备检查...")
            user_results, extra_yellows, new_map = check_devices(
                devices, self.count_data.get("device_map", {})
            )
            if new_map:
                self.count_data["device_map"] = new_map

            has_error = False
            for status in user_results.values():
                if "存在且正常" not in status:
                    has_error = True
                    break
            if extra_yellows and not ignore_yellow:
                has_error = True
        else:
            self._log_status("倒计时结束（空跑模式，跳过设备检查）...")
            user_results, extra_yellows = {}, []
            has_error = False

        self.count_data = load_reboot_count()
        # 保存备份，用于重启命令失败时回滚计数
        self._reboot_backup = {
            "count": self.count_data.get("count", 0),
            "all_ok_so_far": self.count_data.get("all_ok_so_far", True),
            "failed_count": self.count_data.get("failed_count", 0),
        }
        old_count = self.count_data.get("count", 0)
        self.count_data["count"] = old_count + 1
        self.count_data["last_reboot_time"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if has_error:
            self.count_data["all_ok_so_far"] = False
            self.count_data["failed_count"] = self.count_data.get("failed_count", 0) + 1

        if self.log_file and os.path.exists(self.log_file):
            if self.count_data.get("log_file") != self.log_file:
                self.count_data["log_file"] = self.log_file
        else:
            self.log_file, self.count_data = get_or_create_log_file(self.count_data)

        save_reboot_count(self.count_data)
        log_reboot(self.log_file, self.count_data["count"], user_results, extra_yellows, has_error, version=VERSION, ignore_yellow=ignore_yellow)

        self._log_status(f"执行重启 (第 {self.count_data['count']} 次)...")
        self.lbl_count_value.config(text=str(self.count_data['count']))
        self.lbl_failed_value.config(text=str(self.count_data.get('failed_count', 0)))
        self.lbl_remaining_value.config(text="0")
        self.status_label.config(text="状态：重启中...", fg="orange")

        target = self.count_data.get("target_count", 0)
        current_count = self.count_data["count"]
        if target > 0 and current_count >= target:
            self._log_status(f"已达到目标次数 {target} 次，停止测试。")
            self._stop_timer()
            self.test_active = False
            self.btn_start.config(state=tk.NORMAL)
            self.btn_pause.config(state=tk.DISABLED)
            self.btn_resume.config(state=tk.DISABLED)
            self.btn_stop.config(state=tk.DISABLED)
            self._write_final_summary_once()
            self.status_label.config(text="状态：已完成", fg="blue")
            if self.count_data["all_ok_so_far"]:
                self._log_status("测试通过！所有设备检查均正常。")
                show_pass_dialog(parent=self.root)
            else:
                self._log_status("测试失败！出现过设备异常，请查看日志。")
                show_fail_dialog(parent=self.root)
            return

        self.test_active = True
        self._log_status("准备重启，等待文件系统缓存落盘...")
        self.reboot_after_id = self.root.after(1000, lambda: self._do_reboot_cmd())

    def _do_reboot_cmd(self):
        if not self.test_active:
            return
        if do_reboot(app=self):
            pass
        else:
            self._log_status("重启命令失败，停止测试循环。")
            # 回滚计数：重启并未实际执行
            if hasattr(self, '_reboot_backup'):
                self.count_data = load_reboot_count()
                self.count_data["count"] = self._reboot_backup["count"]
                self.count_data["all_ok_so_far"] = self._reboot_backup["all_ok_so_far"]
                self.count_data["failed_count"] = self._reboot_backup.get("failed_count", 0)
                save_reboot_count(self.count_data)
                self.lbl_count_value.config(text=str(self.count_data['count']))
                self._log_status(f"已回滚计数至 {self._reboot_backup['count']}")
            self._stop_timer()
            self.test_active = False
            self.btn_start.config(state=tk.NORMAL)
            self.btn_pause.config(state=tk.DISABLED)
            self.btn_resume.config(state=tk.DISABLED)
            self.btn_stop.config(state=tk.DISABLED)
            self.status_label.config(text="状态：重启失败", fg="red")

    def _get_device_list(self):
        text = self.txt_devices.get("1.0", tk.END)
        return [line.strip() for line in text.splitlines() if line.strip()]

    # -----------------------------------------------------------------------
    # 设备管理器导入（防重复 + 非阻塞 + 选中状态正确）
    # -----------------------------------------------------------------------
    def import_devices(self):
        if self._importing:
            self._log_status("正在获取设备列表，请勿重复点击")
            return
        self._importing = True
        self._log_status("正在获取设备列表，请稍候...")

        def _fetch():
            try:
                names = get_all_device_names()
                self.root.after(0, lambda: self._show_device_selector(names))
            except Exception as e:
                self.root.after(0, lambda: self._log_status(f"获取设备列表失败: {e}"))
                self.root.after(0, self._import_done)

        threading.Thread(target=_fetch, daemon=True).start()

    def _import_done(self):
        self._importing = False

    def _show_device_selector(self, all_names):
        if self._destroying:
            self._import_done()
            return
        if not all_names:
            messagebox.showinfo("提示", "未找到任何设备。")
            self._import_done()
            return

        select_win = tk.Toplevel(self.root)
        select_win.title("选择要监控的设备")
        select_win.geometry("600x500")
        select_win.transient(self.root)
        select_win.grab_set()

        search_frame = tk.Frame(select_win)
        search_frame.pack(fill=tk.X, padx=10, pady=5)
        tk.Label(search_frame, text="搜索关键词:").pack(side=tk.LEFT)
        search_var = tk.StringVar()
        search_entry = tk.Entry(search_frame, textvariable=search_var)
        search_entry.pack(side=tk.LEFT, padx=5, fill=tk.X, expand=True)

        list_frame = tk.Frame(select_win)
        list_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)
        scrollbar = tk.Scrollbar(list_frame)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        listbox = tk.Listbox(list_frame, selectmode=tk.MULTIPLE,
                             yscrollcommand=scrollbar.set)
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.config(command=listbox.yview)

        for name in all_names:
            listbox.insert(tk.END, name)

        selected_names = set()

        def filter_list(*args):
            nonlocal selected_names
            keyword = search_var.get().lower()

            current_visible = set()
            current_selected = set()
            for i in range(listbox.size()):
                name = listbox.get(i)
                current_visible.add(name)
                if i in listbox.curselection():
                    current_selected.add(name)

            deselected = current_visible - current_selected
            selected_names = (selected_names | current_selected) - deselected

            listbox.delete(0, tk.END)
            for name in all_names:
                if keyword in name.lower():
                    listbox.insert(tk.END, name)
            for i in range(listbox.size()):
                if listbox.get(i) in selected_names:
                    listbox.select_set(i)

        search_var.trace_add("write", filter_list)

        btn_frame = tk.Frame(select_win)
        btn_frame.pack(pady=10)

        def on_confirm():
            for i in listbox.curselection():
                selected_names.add(listbox.get(i))
            if not selected_names:
                messagebox.showwarning("警告", "未选择任何设备", parent=select_win)
                return
            current_text = self.txt_devices.get(1.0, tk.END).strip()
            existing = {line.strip().lower() for line in current_text.splitlines() if line.strip()}
            to_add = [n for n in selected_names if n.lower() not in existing]
            if to_add:
                if current_text:
                    self.txt_devices.insert(tk.END, "\n" + "\n".join(to_add))
                else:
                    self.txt_devices.insert(tk.END, "\n".join(to_add))
                self.on_save_devices()
                self._log_status(f"已添加 {len(to_add)} 个设备并保存")
            else:
                messagebox.showinfo("提示", "所选设备已全部在列表中", parent=select_win)
            self._import_done()
            select_win.destroy()

        def on_cancel():
            self._import_done()
            select_win.destroy()

        tk.Button(btn_frame, text="确定", command=on_confirm).pack(side=tk.LEFT, padx=10)
        tk.Button(btn_frame, text="取消", command=on_cancel).pack(side=tk.LEFT, padx=10)

        select_win.protocol("WM_DELETE_WINDOW", on_cancel)

    # -----------------------------------------------------------------------
    # 自动开始
    # -----------------------------------------------------------------------
    def auto_start(self):
        if self.count_data.get("paused_by_user", False):
            self._log_status("上次测试被用户暂停后关闭，等待手动点击「开始测试」继续。")
            return
        self._log_status("开机自启动模式，自动开始测试循环...")
        self.on_start()

    # -----------------------------------------------------------------------
    # 按钮事件
    # -----------------------------------------------------------------------
    def on_start(self):
        if not is_admin():
            ans = messagebox.askyesno("权限不足", "执行系统重启需要管理员权限。\n\n是否现在提权？")
            if ans:
                run_as_admin()
            return

        devices = self._get_device_list()
        if not devices:
            self._log_status("设备列表为空，以空跑模式运行（跳过设备检查）。")

        if not AUTO_START_FLAG and not is_in_startup():
            resp = messagebox.askyesnocancel(
                "自启动未添加",
                "⚠️ 未添加自启动！\n\n如果不添加自启动，本次重启后程序不会自动运行，只能测试一次。\n\n是否现在添加自启动？\n• 是(Y)：添加自启动并开始测试\n• 否(N)：仅本次测试，重启后不自动运行\n• 取消：取消本次操作"
            )
            if resp is None:
                return
            elif resp:
                if not add_to_startup():
                    messagebox.showerror("添加失败", "添加自启动失败，请以管理员权限运行本程序后再试。")
                    if not messagebox.askyesno("继续测试", "添加自启动失败，是否仍要继续本次测试（仅一次）？"):
                        return

        try:
            val = int(self.entry_countdown.get().strip())
            if val < 1:
                raise ValueError
        except ValueError:
            messagebox.showwarning("输入错误", "请输入有效的正整数倒计时秒数。")
            return

        try:
            target_val = int(self.entry_target.get().strip())
            if target_val < 0:
                raise ValueError
        except ValueError:
            messagebox.showwarning("输入错误", "目标次数必须为非负整数（0表示无限循环）。")
            return

        self.count_data = load_reboot_count()
        current_count = self.count_data.get("count", 0)
        if target_val > 0 and current_count >= target_val:
            messagebox.showinfo("提示", f"当前已重启次数 {current_count} 已达到或超过目标次数 {target_val}。\n请先清空计数或增大目标次数。")
            return

        self._stop_timer()
        self.test_active = False

        if self.log_file and os.path.exists(self.log_file):
            self._log_status(f"继续使用当前测试周期的日志文件: {os.path.basename(self.log_file)}")
        else:
            self.log_file, self.count_data = get_or_create_log_file(self.count_data)
            self._log_status(f"开始新的测试周期，日志文件: {os.path.basename(self.log_file)}")

        self.count_data["target_count"] = target_val
        self.count_data["countdown_seconds"] = val
        self.count_data["ignore_yellow"] = bool(self.ignore_yellow_var.get())
        self.count_data["paused_by_user"] = False
        save_reboot_count(self.count_data)

        self._log_status("=" * 40)
        if devices:
            self._log_status("正在检查设备状态，请稍候...")

            def _check():
                results, yellows, new_map = check_devices(
                    devices, self.count_data.get("device_map", {})
                )
                if new_map:
                    self.count_data["device_map"] = new_map
                    save_reboot_count(self.count_data)
                self.root.after(0, lambda: self._on_device_check_done(results, yellows, val, target_val))

            threading.Thread(target=_check, daemon=True).start()
        else:
            self._log_status("空跑模式，跳过设备检查，直接开始倒计时。")
            self.root.after(0, lambda: self._on_device_check_done({}, [], val, target_val))
        self.btn_start.config(state=tk.DISABLED)

    def _on_device_check_done(self, user_results, extra_yellows, val, target_val):
        if self._destroying:
            return
        if not user_results and not extra_yellows:
            self._log_status("空跑模式，无设备检查任务。")
        else:
            ok_count = sum(1 for s in user_results.values() if "存在且正常" in s)
            err_count = sum(1 for s in user_results.values() if "异常" in s)
            miss_count = sum(1 for s in user_results.values() if "缺失" in s)

            for name, status in user_results.items():
                self._log_status(f"  {name}: {status}")
            self._log_status(f"指定设备检查完成: {ok_count}正常, {err_count}异常, {miss_count}缺失")

            if extra_yellows:
                self._log_status("【额外发现的其他异常设备（黄感）】:")
                for dev in extra_yellows:
                    self._log_status(f"  - {dev}")
            else:
                self._log_status("未发现其他异常设备。")

        self.status_label.config(text="状态：运行中", fg="green")
        self._log_status(f"开始倒计时 ({val}秒)...")
        self.timer_running = True
        self.paused = False
        self.remaining = val
        self.lbl_remaining_value.config(text=str(val))
        self.after_id = self.root.after(1000, self._timer_tick)

        self.btn_start.config(state=tk.DISABLED)
        self.btn_pause.config(state=tk.NORMAL)
        self.btn_resume.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL)

    def on_pause(self):
        self.paused = True
        self.btn_pause.config(state=tk.DISABLED)
        self.btn_resume.config(state=tk.NORMAL)
        self._log_status("倒计时已暂停")
        self.status_label.config(text="状态：已暂停", fg="orange")
        self.count_data["paused_by_user"] = True
        save_reboot_count(self.count_data)

    def on_resume(self):
        self.paused = False
        self.btn_pause.config(state=tk.NORMAL)
        self.btn_resume.config(state=tk.DISABLED)
        self._log_status("倒计时继续...")
        self.status_label.config(text="状态：运行中", fg="green")
        self.count_data["paused_by_user"] = False
        save_reboot_count(self.count_data)

    def on_stop(self):
        """停止本次测试，计数清零，记录日志，不关闭窗口"""
        if not self.timer_running and not self.test_active:
            return
        self._stop_timer()
        self.test_active = False
        self._log_status("用户手动停止测试。")
        remove_from_startup()
        self._log_status("已移除开机自启动。")

        # 写终止日志
        if self._test_activity_this_session:
            self._write_final_summary_once()

        # 计数清零
        self.count_data = reset_reboot_count()
        self.log_file = None
        self.lbl_count_value.config(text="0")
        self.lbl_failed_value.config(text="0")
        self.summary_written = False
        self._test_activity_this_session = False

        # 恢复UI
        self.btn_start.config(state=tk.NORMAL)
        self.btn_pause.config(state=tk.DISABLED)
        self.btn_resume.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.DISABLED)
    def on_reset_count(self):
        if self.timer_running or self.test_active:
            messagebox.showwarning("提示", "测试进行中，请先停止测试后再清空计数。")
            return
        if messagebox.askyesno("确认清空", "确定要将重启次数重置为0吗？\n这将开始新的测试周期，并生成新的日志文件。"):
            self.count_data = reset_reboot_count()
            self.log_file = None
            self.lbl_count_value.config(text="0")
            self.lbl_failed_value.config(text="0")
            self.status_label.config(text="状态：未开始", fg="gray")
            self._log_status("重启计数已清零，all_ok_so_far 已重置，下次开始测试将生成新日志文件。")

    def on_add_startup(self):
        if add_to_startup():
            self.startup_var.set("已添加")
            self._log_status("已添加到计划任务自启动，下次开机将自动开始测试。")
        else:
            messagebox.showerror("失败", "添加自启动失败。\n请确保以管理员权限运行本程序。")

    def on_remove_startup(self):
        if remove_from_startup():
            self.startup_var.set("未添加")
            self._log_status("已从计划任务移除自启动。")
        else:
            messagebox.showerror("失败", "移除自启动失败。")

    def on_save_devices(self):
        devices = self._get_device_list()
        save_device_list(devices)
        self._log_status(f"设备列表已保存，共 {len(devices)} 个精确名称。")

    def on_open_log_dir(self):
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            os.startfile(LOG_DIR)
        except Exception as e:
            self._log_status(f"打开日志文件夹失败: {e}")

    def on_close(self):
        if self._destroying:
            return
        self._destroying = True
        self._stop_timer()
        self.test_active = False
        if self._test_activity_this_session:
            self._write_final_summary_once()
        self.root.destroy()


# ---------------------------------------------------------------------------
# 主入口（自动模式权限处理优化）
# ---------------------------------------------------------------------------
def main():
    if not is_admin():
        if AUTO_START_FLAG:
            try:
                os.makedirs(LOG_DIR, exist_ok=True)
                with open(os.path.join(LOG_DIR, "startup_errors.log"), 'a', encoding='utf-8') as f:
                    f.write(f"[{datetime.datetime.now()}] 自动模式非管理员，尝试提权\n")
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                pass
            run_as_admin()
            sys.exit(1)
        else:
            run_as_admin()

    root = tk.Tk()
    app = RebootTestApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
