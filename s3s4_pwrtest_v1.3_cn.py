#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Windows S3/S4 循环唤醒测试工具 v1.3 (PwrTest 引擎版)
====================================================

基于微软官方 PwrTest.exe 引擎的睡眠/休眠压力测试工具。
- GUI 界面（tkinter）设置测试参数、实时显示进度
- 核心执行引擎: PwrTest.exe /sleep /c:1 逐周期调用
- 设备快照监控: PowerShell Get-PnpDevice 前后对比
- 日志: 自定义设备对比日志 + PwrTest 原始输出存档

Changelog:
  v1.3 (2026-07-28)
    - [修复] 添加 _atomic_write() 原子写函数
    - [修复] save_state() 改为使用原子写，避免崩溃时状态文件损坏
    - [修复] is_admin() 裸 except: 改为 except Exception:

  v1.2 (2026-07-04)
    - [新增] UI 实时显示失败次数（红色醒目提示）
    - [修复] FriendlyName 为 null 的设备导致 AttributeError 崩溃
    - [修复] 旧 state.json 的 device_map 映射过时导致设备检查持续失败
    - [改进] 设备状态详情显示 InstanceId 后 20 位便于排查

  v1.1 (2026-07-01)
    - [新增] 三轮 InstanceId 精准匹配策略 — 彻底解决设备 #2 → #3 编号漂移
    - [新增] device_map 自动学习映射并持久化到 state.json，后续启动直接复用
    - [新增] UI 实时显示失败次数（红色醒目提示）
    - [修复] load_state() 未被调用导致上次测试状态不恢复
    - [修复] reset_counter() 未清空 device_map 导致内存与文件不一致
    - [修复] 同名设备（多张同型号网卡）匹配行为，优先选状态正常的
    - [修复] 异常退出时 device_map 未同步回主线程
    - [修复] FriendlyName 为 null 的设备导致 AttributeError 崩溃
    - [改进] 设备状态详情显示 InstanceId 后 20 位便于排查

  v1.0 (2026-06-xx)
    - 初始版本，基于 PwrTest.exe 引擎
    - S3/S4/混合模式循环唤醒测试
    - PowerShell 全设备快照对比
    - tkinter GUI + 日志系统

打包方式:
  pyinstaller --onefile --uac-admin --noconsole ^
    --add-data "tools\\PwrTest.exe;tools" ^
    s3s4_pwrtest_v1.2_cn.py

注意:
  PwrTest 的 /d:n（进入前延迟）在 /c:1 模式下无效，
  因为每次调用都是 PwrTest 的"第一周期"。
  进入前倒计时由 Python 在调用 PwrTest 前自行处理。
"""

import sys
import os
import json
import re
import time
import ctypes
import subprocess
import logging
import threading
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, filedialog

# -------------------- 路径修复：支持 PyInstaller 打包 --------------------
if getattr(sys, 'frozen', False):
    # PyInstaller --onefile 打包
    # sys._MEIPASS → 解压临时目录（内含 tools/PwrTest.exe）
    BUNDLE_DIR = Path(sys._MEIPASS)
    # sys.argv[0] → .exe 实际所在目录（用户放置 .exe 的地方）
    SCRIPT_DIR = Path(os.path.dirname(os.path.abspath(sys.argv[0])))
else:
    BUNDLE_DIR = Path(__file__).resolve().parent
    SCRIPT_DIR = BUNDLE_DIR

LOG_DIR = SCRIPT_DIR / "Logs"
LOG_DIR.mkdir(exist_ok=True)

def _atomic_write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path) + ".tmp"
    last_err = None
    for _ in range(3):
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, str(path))
            return True
        except Exception as e:
            last_err = e
            time.sleep(0.2)
    print(f"[ERROR] 原子写失败 {path}: {last_err}")
    return False

# PwrTest 配置
PWRTEST_FILENAME = "pwrtest.exe"   # 磁盘上实际是 lowercase
PWRTEST_FILENAME_ALT = "PwrTest.exe"  # 兼容大小写
# 搜索优先级: BUNDLE_DIR(打包内置) > SCRIPT_DIR/tools(手动放置) > PATH > WDK
PWRTEST_SEARCH_PATHS = [
    BUNDLE_DIR / "tools" / PWRTEST_FILENAME,
    BUNDLE_DIR / "tools" / PWRTEST_FILENAME_ALT,
    SCRIPT_DIR / "tools" / PWRTEST_FILENAME,
    SCRIPT_DIR / "tools" / PWRTEST_FILENAME_ALT,
    Path("C:/Program Files (x86)/Windows Kits/10/Tools"),
    Path("C:/Program Files (x86)/Windows Kits/11/Tools"),
    Path("C:/Program Files/Windows Kits/10/Tools"),
    Path("C:/Program Files/Windows Kits/11/Tools"),
]

# -------------------- 管理员提权 --------------------
def is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin()
    except Exception:
        return False

def run_as_admin():
    if sys.argv[0].endswith('.py'):
        app_path = sys.executable
        script = os.path.abspath(sys.argv[0])
        extra_args = ' '.join(f'"{arg}"' for arg in sys.argv[1:])
        params = f'"{script}" {extra_args}'
    else:
        app_path = os.path.abspath(sys.argv[0])
        params = ' '.join(f'"{arg}"' for arg in sys.argv[1:])
    ctypes.windll.shell32.ShellExecuteW(None, "runas", app_path, params, None, 1)
    sys.exit()

if not is_admin():
    run_as_admin()


# ============================================================
#  PwrTest 引擎
# ============================================================

def find_pwrtest():
    """
    查找 PwrTest.exe，优先级:
      1. PyInstaller 打包内置的 tools/PwrTest.exe (BUNDLE_DIR)
      2. 脚本目录下的 tools/PwrTest.exe (SCRIPT_DIR)
      3. 系统 PATH 中的 PwrTest.exe
      4. 常见 WDK/SDK 安装目录
    返回绝对路径（字符串），未找到返回 None。
    """
    # 1) 内置 / 用户放置的 tools/PwrTest.exe
    for candidate in PWRTEST_SEARCH_PATHS:
        if candidate.exists():
            return str(candidate.resolve())

    # 2) 搜索 PATH
    path_dirs = os.environ.get("PATH", "").split(os.pathsep)
    for p in path_dirs:
        p = p.strip()
        if not p:
            continue
        for fname in (PWRTEST_FILENAME, PWRTEST_FILENAME_ALT):
            candidate = Path(p) / fname
            if candidate.exists():
                return str(candidate.resolve())

    # 3) 递归搜索常见 WDK 目录（额外兜底）
    for base in PWRTEST_SEARCH_PATHS[4:]:  # 跳过 tools/ 和大小写变体
        if base.is_dir():
            for root, _dirs, files in os.walk(str(base)):
                if PWRTEST_FILENAME in files or PWRTEST_FILENAME_ALT in files:
                    fname = PWRTEST_FILENAME if PWRTEST_FILENAME in files else PWRTEST_FILENAME_ALT
                    return os.path.join(root, fname)

    return None


def run_pwrtest_cycle(pwrtest_path, mode, wake_seconds=None, xml_path=None):
    """
    调用 PwrTest.exe 执行一次睡眠/休眠唤醒循环。

    PwrTest /sleep 语法（旧版 Vista 版）:
        pwrtest /sleep [/s:1|3|4|all|rnd] [/c:n] [/d:n]
                       [/p:n] [/h:y|n] [/e:n] [/l:path]

    ⚠ 重要: /d:n（进入前延迟）在 /c:1 模式下无效。
      PwrTest 每次执行都当作"第一周期"立即入睡。
      进入前的倒计时由调用方（Python）在调用前自行处理。

    参数:
        pwrtest_path  : str — PwrTest.exe 完整路径
        mode          : str — "S3" 或 "S4"
        wake_seconds  : int or None — 睡眠持续时间（秒），None=手动唤醒
        xml_path      : str or None — XML 日志文件路径（/l:path）

    返回:
        (returncode, stdout_text, stderr_text)
    """
    state_num = mode.upper().replace("S", "")

    cmd = [
        pwrtest_path,
        "/sleep",
        f"/s:{state_num}",
        "/c:1",
    ]

    if wake_seconds is not None:
        cmd.append(f"/p:{wake_seconds}")

    if xml_path:
        cmd.append(f"/l:{xml_path}")

    # 计算超时: 定时模式 = 秒数×2 + 120s 缓冲；手动模式 = 12 小时
    proc_timeout = (wake_seconds * 2 + 120) if wake_seconds is not None else 43200

    proc = subprocess.run(
        cmd,
        capture_output=True, text=True,
        timeout=proc_timeout,
        encoding='utf-8', errors='replace'
    )
    return proc.returncode, proc.stdout, proc.stderr


def parse_pwrtest_output(stdout):
    """
    从 PwrTest 控制台输出中提取关键时序信息。

    返回:
        dict {
            "enter_time_str" : str or None — 进入睡眠的时间戳原文
            "wake_time_str"  : str or None — 唤醒的时间戳原文
            "sleep_seconds"  : int or None — 睡眠持续秒数
        }
    """
    result = {
        "enter_time_str": None,
        "wake_time_str": None,
        "sleep_seconds": None,
    }

    for line in stdout.splitlines():
        # 匹配: PwrTest: Entering Sleep (S3) at 2024-01-15 10:30:00.000
        m = re.search(
            r'Entering\s+Sleep\s+\(S[34]\)\s+at\s+(.+)',
            line
        )
        if m:
            result["enter_time_str"] = m.group(1).strip()

        # 匹配: PwrTest: Wake from Sleep (S3) at 2024-01-15 10:30:35.123
        m = re.search(
            r'Wake\s+from\s+Sleep\s+\(S[34]\)\s+at\s+(.+)',
            line
        )
        if m:
            result["wake_time_str"] = m.group(1).strip()

        # 匹配: PwrTest: Sleep time = 35 seconds
        m = re.search(r'Sleep\s+time\s*=\s*(\d+)\s*seconds?', line)
        if m:
            result["sleep_seconds"] = int(m.group(1))

    return result


# 常见 PwrTest / Windows 电源管理错误码对照表
PWRTEST_ERROR_TABLE = {
    1:    "ERROR_INVALID_FUNCTION — PwrTest 功能调用无效",
    5:    "ERROR_ACCESS_DENIED — 权限不足（请以管理员身份运行）",
    87:   "ERROR_INVALID_PARAMETER — 参数格式错误",
    1285: "ERROR_PLATFORM_NOT_MATCH — 可执行文件架构不匹配（32位/64位不兼容）或文件损坏",
    1639: "ERROR_INVALID_COMMAND_LINE — 命令行语法错误（请检查参数拼写）",
}

def lookup_pwrtest_error(exit_code):
    """返回退出码的人类可读描述"""
    desc = PWRTEST_ERROR_TABLE.get(exit_code)
    if desc:
        return f"0x{exit_code:X} / {exit_code} — {desc}"
    else:
        return f"0x{exit_code:X} / {exit_code} — 未知（请检查 PwrTest 原始输出日志获取详情）"


def check_system_sleep_capability():
    """
    通过 PowerShell 检查系统支持的 ACPI 睡眠状态。
    返回 (支持S3: bool, 支持S4: bool, 详情: str)
    """
    try:
        result = subprocess.run(
            ["powercfg.exe", "/a"],
            capture_output=True, timeout=15,
        )
        # 中文 Windows 的 powercfg 输出是 GBK/GB18030 编码
        raw = result.stdout + result.stderr
        output = None
        for enc in ('gb18030', 'gbk', 'utf-8'):
            try:
                output = raw.decode(enc)
                break
            except (UnicodeDecodeError, UnicodeError):
                continue
        if output is None:
            output = raw.decode('utf-8', errors='replace')

        # 按行分析 powercfg /a 输出
        s3_ok = False
        s4_ok = False
        in_available = True  # 第一段是"可用"的睡眠状态
        for line in output.splitlines():
            stripped = line.strip()
            # "此系统上没有以下睡眠状态" -> 切换到不可用段落
            if "没有以下睡眠状态" in stripped:
                in_available = False
                continue
            # "此系统上有以下睡眠状态" -> 可用段落（第一段默认就是，不过显式标一下）
            if "上的以下睡眠状态" in stripped:
                in_available = True
                continue

            if not in_available:
                continue

            # S3 检测:
            if re.search(r'待机\s*\(S3\)', stripped) or 'S3' in stripped.upper():
                if '不' not in stripped and 'unavail' not in stripped.lower():
                    s3_ok = True
            # S4/休眠检测:
            if re.search(r'(休眠|Hibernate)', stripped) or '休眠' in stripped:
                if '不' not in stripped and 'unavail' not in stripped.lower():
                    s4_ok = True

        return s3_ok, s4_ok, output.strip()
    except Exception as e:
        return False, False, f"无法检查电源能力: {e}"


# ============================================================
#  设备快照监控（纯 PowerShell）
# ============================================================

def execute_powershell(command, timeout=30):
    prefix = (
        "$OutputEncoding = [System.Text.Encoding]::UTF8; "
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    )
    full_cmd = prefix + command
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", full_cmd],
            capture_output=True, text=True, timeout=timeout,
            encoding='utf-8', errors='replace'
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip())
        return proc.stdout.strip()
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"PowerShell 命令超时 ({timeout}秒)")


def get_all_devices_snapshot():
    cmd = (
        "Get-PnpDevice -PresentOnly | "
        "Select-Object FriendlyName, InstanceId, Class, Status, Problem | "
        "ConvertTo-Json"
    )
    data = execute_powershell(cmd, timeout=30)
    devices = json.loads(data)
    if isinstance(devices, dict):
        devices = [devices]
    snapshot = {}
    skipped = 0
    for dev in devices:
        iid = dev.get("InstanceId")
        if not iid:
            skipped += 1
            continue
        problem_val = dev.get("Problem")
        try:
            problem_val = int(problem_val) if problem_val is not None else 0
        except (ValueError, TypeError):
            problem_val = 0
        snapshot[iid] = {
            "FriendlyName": dev.get("FriendlyName") or "",
            "Class": dev.get("Class", ""),
            "Status": dev.get("Status", "Unknown"),
            "Problem": problem_val,
        }
    return snapshot, skipped


def check_specified_devices(device_names, current_snapshot, device_map=None,
                            friendly_map_out=None):
    """
    三轮 InstanceId 精准匹配策略 — 彻底解决 #2 → #3 编号漂移。

    匹配优先级:
      Round 1: device_map[FriendlyName] InstanceId 精准匹配（已有映射的快速检查）
      Round 2: FriendlyName 精确匹配（不区分大小写，首次运行或新增设备）
      Round 3: 去除尾部 #数字 后缀模糊匹配（首次运行时编号已变化）

    匹配成功时自动更新 friendly_map_out（如果传入），
    调用方在 run_loop 中将其写回 self._device_map / self.device_map → state.json 持久化。

    参数:
        device_names      : list[str] — 要检查的设备友好名称列表
        current_snapshot  : dict — get_all_devices_snapshot() 的返回值 {InstanceId: {...}}
        device_map        : dict or None — 上一次保存的 FriendlyName → InstanceId 映射
        friendly_map_out  : dict or None — 传出参数，调用方传入空 dict，函数将更新后的映射写回

    返回:
        (all_ok, details)
        all_ok : bool
        details : list[(name, status_str, ok)]
    """
    if device_map is None:
        device_map = {}
    if friendly_map_out is None:
        friendly_map_out = {}  # 仅用于内部更新
    # 确保 friendly_map_out 包含 device_map 的历史映射（只读基线）
    for k, v in device_map.items():
        friendly_map_out.setdefault(k, v)

    details = []
    all_ok = True

    # 预构建 FriendlyName → [(InstanceId, dev)] 索引，以及去除 #数字 后的索引
    # 使用列表支持同名设备（如多张同型号网卡）
    fn_index = {}   # lowercase FriendlyName → [(InstanceId, dev), ...]
    base_index = {}  # lowercase base_name → [(InstanceId, dev), ...]
    for iid, dev in current_snapshot.items():
        fn = dev.get("FriendlyName", "")
        fn_lower = fn.lower()
        if fn_lower:
            fn_index.setdefault(fn_lower, []).append((iid, dev))
        base = re.sub(r'\s*#\d+\s*$', '', fn).strip().lower()
        if base:
            base_index.setdefault(base, []).append((iid, dev))

    for name in device_names:
        matched_dev = None
        match_round = 0

        # ---- Round 1: device_map InstanceId 精准匹配 ----
        known_iid = friendly_map_out.get(name)
        if known_iid and known_iid in current_snapshot:
            matched_dev = (known_iid, current_snapshot[known_iid])
            match_round = 1

        # ---- Round 2: FriendlyName 精确匹配（不区分大小写） ----
        if matched_dev is None:
            candidates = fn_index.get(name.lower(), [])
            if candidates:
                # 优先选状态正常的设备
                normal = next(
                    ((iid, d) for iid, d in candidates
                     if d["Status"] == "OK" and d["Problem"] == 0),
                    None
                )
                matched_dev = normal or candidates[0]
                match_round = 2

        # ---- Round 3: 去除 #数字 后缀模糊匹配 ----
        if matched_dev is None:
            name_base = re.sub(r'\s*#\d+\s*$', '', name).strip().lower()
            if name_base:
                candidates = base_index.get(name_base, [])
                if candidates:
                    normal = next(
                        ((iid, d) for iid, d in candidates
                         if d["Status"] == "OK" and d["Problem"] == 0),
                        None
                    )
                    matched_dev = normal or candidates[0]
                    match_round = 3

        # ---- 写入结果 ----
        if matched_dev is None:
            details.append((name, "缺失", False))
            all_ok = False
        else:
            iid, dev = matched_dev
            # 如果是通过 Round 2/3 匹配到的，更新映射
            if match_round > 1:
                friendly_map_out[name] = iid

            normal = dev["Status"] == "OK" and dev["Problem"] == 0
            if normal:
                # 日志中显示 InstanceId 后 20 位做标识，完整路径也可查
                iid_short = iid[-20:] if len(iid) > 20 else iid
                details.append(
                    (name, f"存在且正常 (InstanceId: ...{iid_short})", True)
                )
            else:
                details.append(
                    (name,
                     f"存在但驱动异常 (Status={dev['Status']}, Problem={dev['Problem']})",
                     False)
                )
                all_ok = False

    return all_ok, details


def compare_snapshots(before, after, ignore_status_change=False):
    """对比快照，返回 lost, new, changes。每个设备字典包含 InstanceId"""
    lost = [{**before[i], "InstanceId": i} for i in (set(before) - set(after))]
    new = [{**after[i], "InstanceId": i} for i in (set(after) - set(before))]
    changes = []
    if not ignore_status_change:
        for i in set(before) & set(after):
            b, a = before[i], after[i]
            if b["Status"] != a["Status"] or b["Problem"] != a["Problem"]:
                if a["Status"] != "OK" or a["Problem"] != 0:
                    changes.append({
                        **a,
                        "InstanceId": i,
                        "BeforeStatus": b["Status"],
                        "BeforeProblem": b["Problem"],
                        "AfterStatus": a["Status"],
                        "AfterProblem": a["Problem"],
                    })
    return lost, new, changes


# ============================================================
#  日志设置
# ============================================================

def setup_logging(log_path=None):
    logger = logging.getLogger("S3S4PwrTest")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    if log_path is None:
        log_path = LOG_DIR / f"s3s4_pwrtest_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    fh = logging.FileHandler(log_path, encoding='utf-8')
    fh.setLevel(logging.INFO)
    fh.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(fh)
    return logger, log_path


# ============================================================
#  主 GUI 应用
# ============================================================

class S3S4PwrTestApp:
    def __init__(self, root):
        self.root = root
        self.root.title("S3/S4 PwrTest 循环唤醒测试工具 v1.1")
        self.root.geometry("860x680")
        self.root.minsize(750, 580)

        self.test_type_var = tk.StringVar(value="S3")
        self.test_running = False
        self.stop_requested = False
        self.logger = None
        self.log_file = None
        self.test_thread = None
        self.state_file = SCRIPT_DIR / "s3s4_pwrtest_state.json"
        self.current_cycle = 0
        self.target_cycles = 1000
        self.all_ok_so_far = True
        self.device_list = []
        self.device_map = {}  # FriendlyName → InstanceId 映射（睡眠唤醒前后复用）
        self.fail_count = 0  # 失败次数（UI 实时显示）

        self.enable_snapshot = tk.BooleanVar(value=True)
        self.loss_as_fail = tk.BooleanVar(value=True)
        self.ignore_status_change = tk.BooleanVar(value=False)
        self.log_new_device = tk.BooleanVar(value=True)

        self.wake_mode = tk.StringVar(value="timer")
        self.wake_timer_sec = 30
        self.pre_sleep_wait = 15     # Python 负责倒计时
        self.post_wake_wait = 15

        # ----- PwrTest 检测 -----
        self._pwrtest_path = None
        self._pwrtest_status_var = tk.StringVar(value="检测中...")

        self.create_widgets()

        # 异步检测 PwrTest
        self.root.after(100, self._detect_pwrtest_async)
        self.root.after(200, self.load_default_device_list)
        self.root.after(300, self.load_state)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        if "--auto" in sys.argv:
            self.root.after(1000, self.start_test)

    # ---------- GUI 构建 ----------

    def create_widgets(self):
        main = ttk.Frame(self.root, padding=10)
        main.pack(fill=tk.BOTH, expand=True)

        # === 状态区 ===
        sf = ttk.LabelFrame(main, text="测试状态", padding=5)
        sf.pack(fill=tk.X, pady=(0, 5))
        self.status_label = ttk.Label(sf, text="未开始", font=("Arial", 14, "bold"))
        self.status_label.grid(row=0, column=0, sticky=tk.W)
        self.progress_label = ttk.Label(sf, text="0 / 0", font=("Courier New", 32, "bold"))
        self.progress_label.grid(row=1, column=0, sticky=tk.W, pady=5)
        self.countdown_label = ttk.Label(sf, text="", font=("Arial", 18), foreground="red")
        self.countdown_label.grid(row=2, column=0, sticky=tk.W)
        self.fail_count_label = ttk.Label(sf, text="失败次数: 0", font=("Arial", 12, "bold"), foreground="red")
        self.fail_count_label.grid(row=3, column=0, sticky=tk.W, pady=(5, 0))

        # === 测试模式区 ===
        mf = ttk.LabelFrame(main, text="测试模式", padding=5)
        mf.pack(fill=tk.X, pady=5)
        ttk.Radiobutton(mf, text="S3 (睡眠)", variable=self.test_type_var, value="S3").grid(
            row=0, column=0, padx=5
        )
        ttk.Radiobutton(mf, text="S4 (休眠)", variable=self.test_type_var, value="S4").grid(
            row=0, column=1, padx=5
        )
        ttk.Radiobutton(mf, text="混合", variable=self.test_type_var, value="Mixed").grid(
            row=0, column=2, padx=5
        )

        ttk.Label(mf, text="目标次数 (0=无限):").grid(row=1, column=0, sticky=tk.W, padx=5)
        self.target_entry = ttk.Entry(mf, width=8)
        self.target_entry.grid(row=1, column=1, sticky=tk.W)
        self.target_entry.insert(0, "1000")

        ttk.Label(mf, text="进入前等待(秒):").grid(row=1, column=2, sticky=tk.W, padx=5)
        self.pre_wait_entry = ttk.Entry(mf, width=6)
        self.pre_wait_entry.grid(row=1, column=3, sticky=tk.W)
        self.pre_wait_entry.insert(0, "15")

        ttk.Label(mf, text="唤醒后等待(秒):").grid(row=1, column=4, sticky=tk.W, padx=5)
        self.post_wait_entry = ttk.Entry(mf, width=6)
        self.post_wait_entry.grid(row=1, column=5, sticky=tk.W)
        self.post_wait_entry.insert(0, "15")

        ttk.Label(mf, text="唤醒方式:").grid(row=2, column=0, sticky=tk.W, padx=5)
        ttk.Radiobutton(mf, text="定时唤醒", variable=self.wake_mode, value="timer").grid(
            row=2, column=1, padx=5
        )
        ttk.Radiobutton(mf, text="手动唤醒", variable=self.wake_mode, value="manual").grid(
            row=2, column=2, padx=5
        )
        ttk.Label(mf, text="定时秒数:").grid(row=2, column=3, sticky=tk.W, padx=5)
        self.timer_entry = ttk.Entry(mf, width=6)
        self.timer_entry.grid(row=2, column=4, sticky=tk.W)
        self.timer_entry.insert(0, "30")

        # === PwrTest 引擎状态 ===
        pf = ttk.LabelFrame(main, text="PwrTest 引擎", padding=5)
        pf.pack(fill=tk.X, pady=5)
        # 状态指示器
        self.pwrtest_indicator = ttk.Label(pf, textvariable=self._pwrtest_status_var,
                                           font=("Arial", 9))
        self.pwrtest_indicator.pack(side=tk.LEFT, padx=5)
        ttk.Button(pf, text="重新检测", command=self._detect_pwrtest).pack(side=tk.RIGHT, padx=5)

        # === 设备监控区 ===
        df = ttk.LabelFrame(main, text="监控设备列表 (友好名称，每行一个)", padding=5)
        df.pack(fill=tk.BOTH, expand=True, pady=5)
        self.device_text = scrolledtext.ScrolledText(df, height=5)
        self.device_text.pack(fill=tk.BOTH, expand=True)
        dbtn = ttk.Frame(df)
        dbtn.pack(fill=tk.X, pady=5)
        self.import_btn = ttk.Button(dbtn, text="从设备管理器导入",
                                     command=self.import_devices)
        self.import_btn.pack(side=tk.LEFT, padx=5)
        self.save_btn = ttk.Button(dbtn, text="保存列表", command=self.save_devices)
        self.save_btn.pack(side=tk.LEFT, padx=5)
        self.load_btn = ttk.Button(dbtn, text="加载列表", command=self.load_devices)
        self.load_btn.pack(side=tk.LEFT, padx=5)

        # === 高级选项 ===
        af = ttk.LabelFrame(main, text="高级选项", padding=5)
        af.pack(fill=tk.X, pady=5)
        self.adv_visible = tk.BooleanVar(value=True)
        ttk.Checkbutton(af, text="展开/收起", variable=self.adv_visible,
                        command=self.toggle_adv).pack(anchor=tk.W)
        self.adv_inner = ttk.Frame(af)
        self.adv_inner.pack(fill=tk.X, pady=2)
        ttk.Checkbutton(self.adv_inner, text="启用全设备快照对比",
                        variable=self.enable_snapshot).grid(
            row=0, column=0, sticky=tk.W, padx=10
        )
        ttk.Checkbutton(self.adv_inner, text="设备丢失判失败",
                        variable=self.loss_as_fail).grid(
            row=0, column=1, sticky=tk.W, padx=10
        )
        ttk.Checkbutton(self.adv_inner, text="忽略状态变化异常",
                        variable=self.ignore_status_change).grid(
            row=1, column=0, sticky=tk.W, padx=10
        )
        ttk.Checkbutton(self.adv_inner, text="记录新增设备",
                        variable=self.log_new_device).grid(
            row=1, column=1, sticky=tk.W, padx=10
        )

        # === 控制按钮 ===
        ctrl = ttk.Frame(main)
        ctrl.pack(fill=tk.X, pady=10)
        self.start_btn = ttk.Button(ctrl, text="开始测试", command=self.start_test)
        self.start_btn.pack(side=tk.LEFT, padx=5)
        self.stop_btn = ttk.Button(ctrl, text="停止", command=self.stop_test,
                                   state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=5)
        self.reset_btn = ttk.Button(ctrl, text="重置计数", command=self.reset_counter)
        self.reset_btn.pack(side=tk.LEFT, padx=5)
        ttk.Button(ctrl, text="打开日志目录",
                   command=lambda: os.startfile(LOG_DIR)).pack(side=tk.LEFT, padx=5)

    def toggle_adv(self):
        if self.adv_visible.get():
            self.adv_inner.pack(fill=tk.X, pady=2)
        else:
            self.adv_inner.pack_forget()

    # ---------- PwrTest 检测 ----------

    def _detect_pwrtest(self):
        """同步检测 PwrTest.exe"""
        path = find_pwrtest()
        if path:
            self._pwrtest_path = path
            try:
                rel = str(Path(path).relative_to(SCRIPT_DIR))
            except ValueError:
                rel = path
            self._pwrtest_status_var.set(f"✓ 已就绪 ({rel})")
            self.pwrtest_indicator.config(foreground="green")
        else:
            self._pwrtest_path = None
            self._pwrtest_status_var.set("✗ 未找到 — 请将 PwrTest.exe 放入 tools/ 目录")
            self.pwrtest_indicator.config(foreground="red")

    def _detect_pwrtest_async(self):
        self._detect_pwrtest()

    # ---------- 设备列表 ----------

    def load_default_device_list(self):
        default_file = SCRIPT_DIR / "device_list.txt"
        if default_file.exists():
            current = self.device_text.get(1.0, tk.END).strip()
            if not current:
                try:
                    content = default_file.read_text(encoding="utf-8").strip()
                    if content:
                        self.device_text.insert(tk.END, content)
                except Exception:
                    pass

    def import_devices(self):
        try:
            snap, _ = get_all_devices_snapshot()
            all_names = sorted(
                set(d["FriendlyName"] for d in snap.values() if d["FriendlyName"])
            )
            if not all_names:
                messagebox.showinfo("提示", "未找到任何设备")
                return

            select_win = tk.Toplevel(self.root)
            select_win.title("选择要监控的设备")
            select_win.geometry("600x500")
            select_win.transient(self.root)
            select_win.grab_set()

            search_frame = ttk.Frame(select_win)
            search_frame.pack(fill=tk.X, padx=10, pady=5)
            ttk.Label(search_frame, text="搜索关键词:").pack(side=tk.LEFT)
            search_var = tk.StringVar()
            search_entry = ttk.Entry(search_frame, textvariable=search_var)
            search_entry.pack(side=tk.LEFT, padx=5, fill=tk.X, expand=True)

            list_frame = ttk.Frame(select_win)
            list_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

            scrollbar = ttk.Scrollbar(list_frame)
            scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

            listbox = tk.Listbox(list_frame, selectmode=tk.MULTIPLE,
                                 yscrollcommand=scrollbar.set)
            listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            scrollbar.config(command=listbox.yview)

            for name in all_names:
                listbox.insert(tk.END, name)

            def filter_list(*args):
                keyword = search_var.get().lower()
                listbox.delete(0, tk.END)
                for name in all_names:
                    if keyword in name.lower():
                        listbox.insert(tk.END, name)

            search_var.trace_add("write", filter_list)

            btn_frame = ttk.Frame(select_win)
            btn_frame.pack(pady=10)

            def on_confirm():
                selected_indices = listbox.curselection()
                if not selected_indices:
                    messagebox.showwarning("警告", "未选择任何设备", parent=select_win)
                    return
                selected_names = [listbox.get(i) for i in selected_indices]
                current_text = self.device_text.get(1.0, tk.END).strip()
                existing = set(line.strip() for line in current_text.splitlines()
                               if line.strip())
                to_add = [name for name in selected_names if name not in existing]
                if to_add:
                    if current_text:
                        self.device_text.insert(tk.END, "\n" + "\n".join(to_add))
                    else:
                        self.device_text.insert(tk.END, "\n".join(to_add))
                else:
                    messagebox.showinfo("提示", "所选设备已全部在列表中",
                                        parent=select_win)
                select_win.destroy()

            ttk.Button(btn_frame, text="确定", command=on_confirm).pack(
                side=tk.LEFT, padx=10
            )
            ttk.Button(btn_frame, text="取消", command=select_win.destroy).pack(
                side=tk.LEFT, padx=10
            )

        except Exception as e:
            messagebox.showerror("错误", f"导入失败: {e}")

    def save_devices(self):
        try:
            content = self.device_text.get(1.0, tk.END).strip()
            path = SCRIPT_DIR / "device_list.txt"
            path.write_text(content, encoding="utf-8")
            messagebox.showinfo("成功", f"已保存到 {path.absolute()}")
        except Exception as e:
            messagebox.showerror("错误", f"保存失败: {e}")

    def load_devices(self):
        path = filedialog.askopenfilename(filetypes=[("Text", "*.txt")])
        if path:
            self.device_text.delete(1.0, tk.END)
            self.device_text.insert(tk.END, Path(path).read_text(encoding="utf-8"))

    # ---------- 状态持久化 ----------

    def load_state(self):
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
                self.current_cycle = data.get("current_cycle", 0)
                self.target_cycles = data.get("target_cycles", 1000)
                self.all_ok_so_far = data.get("all_ok_so_far", True)
                self.test_type_var.set(data.get("test_type", "S3"))
                self.device_map = data.get("device_map", {})
                self.progress_label.config(
                    text=f"{self.current_cycle} / {self.target_cycles}"
                )
            except Exception:
                pass

    def save_state(self):
        state = {
            "current_cycle": self.current_cycle,
            "target_cycles": self.target_cycles,
            "all_ok_so_far": self.all_ok_so_far,
            "test_type": getattr(self, "_test_type", self.test_type_var.get()),
            "device_map": self.device_map,
            "log_file": str(self.log_file) if self.log_file else "",
            "last_update": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        _atomic_write(self.state_file, json.dumps(state, indent=2))

    def reset_counter(self):
        if messagebox.askyesno("确认", "确定重置进度？"):
            self.current_cycle = 0
            self.all_ok_so_far = True
            self.fail_count = 0
            self.device_map = {}
            self.state_file.unlink(missing_ok=True)
            self.progress_label.config(text="0 / 0")
            self.fail_count_label.config(text="失败次数: 0")

    def safe_after(self, func):
        """安全调用 root.after，避免窗口销毁后出错"""
        try:
            if self.root.winfo_exists():
                self.root.after(0, func)
        except tk.TclError:
            pass

    # ---------- 测试生命周期 ----------

    def start_test(self):
        if self.test_running:
            return

        # 检查 PwrTest 是否可用
        if not self._pwrtest_path:
            messagebox.showerror(
                "PwrTest 未就绪",
                "未找到 PwrTest.exe。\n\n"
                "请将 PwrTest.exe 放置在以下目录:\n"
                f"  {SCRIPT_DIR / 'tools'}\n\n"
                "PwrTest.exe 可从 Windows Driver Kit (WDK) 获取:\n"
                "  https://learn.microsoft.com/en-us/windows-hardware/drivers/download-the-wdk"
            )
            return

        # 检查系统睡眠能力
        s3_ok, s4_ok, pwr_detail = check_system_sleep_capability()
        test_type = self.test_type_var.get()
        if test_type == "S3" and not s3_ok:
            msg = (
                f"当前系统不支持或未启用 S3 睡眠状态。\n\n"
                f"powercfg /a 输出:\n{pwr_detail}\n\n"
                f"可能的原因:\n"
                f"  • 系统使用 Modern Standby (S0ix) 而非传统 S3\n"
                f"  • BIOS/UEFI 中禁用了 S3\n"
                f"  • 电源选项设置了不允许睡眠\n\n"
                f"建议运行: powercfg /a 查看支持的睡眠状态"
            )
            messagebox.showerror("系统不支持 S3", msg)
            return
        if test_type == "S4" and not s4_ok:
            messagebox.showerror(
                "系统不支持 S4",
                f"当前系统不支持或未启用 S4 休眠状态。\n\npowercfg /a 输出:\n{pwr_detail}"
            )
            return
        if test_type == "Mixed":
            if not s3_ok and not s4_ok:
                messagebox.showerror("系统不支持任何睡眠状态", f"S3 和 S4 都不支持。\n\npowercfg /a 输出:\n{pwr_detail}")
                return
            if not s3_ok:
                messagebox.showerror("系统不支持 S3", f"混合模式需要 S3 支持，但当前系统不可用。\n\npowercfg /a 输出:\n{pwr_detail}")
                return
            if not s4_ok:
                messagebox.showerror("系统不支持 S4", f"混合模式需要 S4 支持，但当前系统不可用。\n\npowercfg /a 输出:\n{pwr_detail}")
                return

        try:
            self.target_cycles = int(self.target_entry.get())
            self.pre_sleep_wait = int(self.pre_wait_entry.get())
            self.post_wake_wait = int(self.post_wait_entry.get())
            self.wake_timer_sec = int(self.timer_entry.get())
        except ValueError:
            messagebox.showerror("输入错误", "请填写有效数字")
            return

        # 点击开始，从头计数
        self.current_cycle = 0
        self.all_ok_so_far = True
        self.fail_count = 0
        self.device_map = {}  # 强制清空旧映射，避免过时 InstanceId 导致问题
        self.safe_after(lambda: self.fail_count_label.config(text="失败次数: 0"))

        # 拷贝所有 tkinter 变量（子线程只读）
        self._test_type = self.test_type_var.get()
        self._wake_mode = self.wake_mode.get()
        self._wake_timer_sec = self.wake_timer_sec
        self._enable_snapshot = self.enable_snapshot.get()
        self._loss_as_fail = self.loss_as_fail.get()
        self._ignore_status_change = self.ignore_status_change.get()
        self._log_new_device = self.log_new_device.get()
        self._device_list = [
            l.strip()
            for l in self.device_text.get(1.0, tk.END).splitlines()
            if l.strip()
        ]
        self._device_map = dict(self.device_map)  # 线程安全副本
        self._pre_sleep_wait = self.pre_sleep_wait
        self._post_wake_wait = self.post_wake_wait
        self._target_cycles = self.target_cycles

        self.logger, self.log_file = setup_logging()
        self.failed_cycles = []
        self._finish_called = False

        # PwrTest 日志目录
        self._pwrtest_log_dir = LOG_DIR / "PwrTestLogs"
        self._pwrtest_log_dir.mkdir(exist_ok=True)
        self._pwrtest_session_log = (
            self._pwrtest_log_dir
            / f"pwrtest_output_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        )
        # 写入 PwrTest 会话头
        self._pwrtest_session_log.write_text(
            f"PwrTest 输出记录 - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"引擎: {self._pwrtest_path}\n"
            f"{'=' * 60}\n",
            encoding="utf-8",
        )

        self.logger.info("==================================================")
        self.logger.info(
            f"S3/S4 PwrTest 循环测试开始 - "
            f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        self.logger.info(
            f"类型: {self._test_type}  "
            f"目标: {self._target_cycles if self._target_cycles else '无限'}  "
            f"PwrTest: {self._pwrtest_path}"
        )
        # 记录电源状态能力
        try:
            s3_ok, s4_ok, pwr_detail = check_system_sleep_capability()
            self.logger.info(f"系统电源能力:\n{pwr_detail}")
            self.logger.info(f"S3 支持: {'是' if s3_ok else '否'}  S4 支持: {'是' if s4_ok else '否'}")
        except Exception:
            pass
        self.save_state()

        # 禁用界面控件
        self.start_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)
        self.reset_btn.config(state=tk.DISABLED)
        self.import_btn.config(state=tk.DISABLED)
        self.save_btn.config(state=tk.DISABLED)
        self.load_btn.config(state=tk.DISABLED)
        self.device_text.config(state=tk.DISABLED)

        self.test_running = True
        self.stop_requested = False
        self.test_thread = threading.Thread(target=self.run_loop, daemon=True)
        self.test_thread.start()

    def stop_test(self):
        self.stop_requested = True

    def on_close(self):
        if self.test_running:
            if not messagebox.askyesno("退出", "测试运行中，确定退出？"):
                return
            self.stop_test()
            if self.test_thread and self.test_thread.is_alive():
                self.test_thread.join(timeout=5.0)
        self.root.destroy()

    # ---------- 核心测试循环 ----------

    def run_loop(self):
        pwrtest_path = self._pwrtest_path

        try:
            while not self.stop_requested:
                if self._target_cycles > 0 and self.current_cycle >= self._target_cycles:
                    break

                cycle = self.current_cycle + 1
                self.safe_after(
                    lambda: self.status_label.config(text=f"周期 {cycle} 准备中...")
                )
                mode = (
                    self._test_type
                    if self._test_type != "Mixed"
                    else ("S3" if cycle % 2 else "S4")
                )
                cycle_fail = False

                # ---- 入睡前快照 ----
                try:
                    before_snap, _ = get_all_devices_snapshot()
                except Exception as e:
                    self.logger.error(f"获取进入前快照失败: {e}")
                    self.all_ok_so_far = False
                    cycle_fail = True
                    self.failed_cycles.append(cycle)
                    self.current_cycle = cycle
                    self.save_state()
                    continue

                _before_map = {}
                before_ok, before_details = check_specified_devices(
                    self._device_list, before_snap,
                    device_map=self._device_map, friendly_map_out=_before_map
                )
                if _before_map:
                    self._device_map.update(_before_map)
                if not before_ok:
                    self.all_ok_so_far = False

                # ---- 进入前倒计时（逐秒检测停止请求） ----
                # 注意: PwrTest 的 /d:n 在 /c:1 模式下无效（每次都当第一周期处理），
                # 所以倒计时由 Python 在调用前自行处理
                for i in range(self._pre_sleep_wait, 0, -1):
                    if self.stop_requested:
                        break
                    self.safe_after(
                        lambda v=i: self.countdown_label.config(
                            text=f"进入 {mode} 倒计时: {v} 秒"
                        )
                    )
                    time.sleep(1)
                self.safe_after(lambda: self.countdown_label.config(text=""))
                if self.stop_requested:
                    break

                # ---- 调用 PwrTest 执行睡眠/休眠 ----
                entry_time = datetime.now()
                self.safe_after(
                    lambda: self.status_label.config(text=f"PwrTest 进入 {mode} ...")
                )
                wake_sec = self._wake_timer_sec if self._wake_mode == "timer" else None

                try:
                    returncode, pwrtest_stdout, pwrtest_stderr = run_pwrtest_cycle(
                        pwrtest_path, mode, wake_seconds=wake_sec
                    )
                except subprocess.TimeoutExpired:
                    self.logger.error(f"PwrTest {mode} 超时 — 系统可能未正常唤醒")
                    self.all_ok_so_far = False
                    cycle_fail = True
                    self.failed_cycles.append(cycle)
                    self.current_cycle = cycle
                    self.save_state()
                    continue
                except FileNotFoundError:
                    self.logger.error(f"PwrTest.exe 不存在: {pwrtest_path}")
                    self.all_ok_so_far = False
                    cycle_fail = True
                    self.failed_cycles.append(cycle)
                    self.current_cycle = cycle
                    self.save_state()
                    continue
                except Exception as e:
                    self.logger.error(f"PwrTest {mode} 执行异常: {e}")
                    self.all_ok_so_far = False
                    cycle_fail = True
                    self.failed_cycles.append(cycle)
                    self.current_cycle = cycle
                    self.save_state()
                    continue

                wake_time = datetime.now()

                # ---- 解析 PwrTest 输出 ----
                pwt_info = parse_pwrtest_output(pwrtest_stdout)
                pwrtest_ok = returncode == 0
                if not pwrtest_ok:
                    self.logger.error(
                        f"PwrTest 返回非零退出码: {lookup_pwrtest_error(returncode)}"
                    )
                    self.logger.error(f"PwrTest stdout:\n{pwrtest_stdout}")
                    self.logger.error(f"PwrTest stderr:\n{pwrtest_stderr}")
                    self.all_ok_so_far = False
                    cycle_fail = True

                sleep_sec = round(
                    (wake_time - entry_time).total_seconds(), 1
                )
                # 用 PwrTest 报告的秒数补充（如果有）
                pwt_sleep_sec = pwt_info.get("sleep_seconds")
                sleep_str = (
                    f"{sleep_sec}s (PwrTest报告: {pwt_sleep_sec}s)"
                    if pwt_sleep_sec
                    else f"{sleep_sec}s"
                )

                # ---- 保存 PwrTest 原始输出 ----
                try:
                    with open(self._pwrtest_session_log, "a", encoding="utf-8") as f:
                        f.write(
                            f"\n----- 第 {cycle} 次 {mode} -----\n"
                            f"Return Code: {returncode}\n"
                            f"--- stdout ---\n{pwrtest_stdout}\n"
                            f"--- stderr ---\n{pwrtest_stderr}\n"
                        )
                except Exception:
                    pass

                # ---- 唤醒后等待（逐秒检测停止请求） ----
                self.safe_after(
                    lambda: self.status_label.config(text="系统已唤醒，等待恢复...")
                )
                for i in range(self._post_wake_wait, 0, -1):
                    if self.stop_requested:
                        break
                    self.safe_after(
                        lambda v=i: self.countdown_label.config(
                            text=f"等待设备恢复: {v} 秒"
                        )
                    )
                    time.sleep(1)
                self.safe_after(lambda: self.countdown_label.config(text=""))
                if self.stop_requested:
                    break

                # ---- 唤醒后快照 ----
                try:
                    after_snap, _ = get_all_devices_snapshot()
                except Exception as e:
                    self.logger.error(f"获取唤醒后快照失败: {e}")
                    self.all_ok_so_far = False
                    cycle_fail = True
                    self.failed_cycles.append(cycle)
                    self.current_cycle = cycle
                    self.save_state()
                    continue

                _after_map = {}
                after_ok, after_details = check_specified_devices(
                    self._device_list, after_snap,
                    device_map=self._device_map, friendly_map_out=_after_map
                )
                if _after_map:
                    self._device_map.update(_after_map)
                if not after_ok:
                    self.all_ok_so_far = False

                lost, new, changes = [], [], []
                if self._enable_snapshot:
                    lost, new, changes = compare_snapshots(
                        before_snap, after_snap, self._ignore_status_change
                    )

                # ---- 综合判定 ----
                if lost and self._loss_as_fail:
                    cycle_fail = True
                    self.all_ok_so_far = False
                if changes and not self._ignore_status_change:
                    cycle_fail = True
                    self.all_ok_so_far = False
                if not after_ok:
                    cycle_fail = True
                if not pwrtest_ok:
                    cycle_fail = True

                if cycle_fail:
                    self.failed_cycles.append(cycle)
                    self.fail_count = len(self.failed_cycles)
                    self.safe_after(
                        lambda c=self.fail_count: self.fail_count_label.config(
                            text=f"失败次数: {c}"
                        )
                    )

                # ---- 构建日志 ----
                block = []
                block.append("")
                block.append(f"========== 第 {cycle} 次 {mode} 唤醒 ==========")
                block.append(
                    f"进入 {mode} 时间: {entry_time.strftime('%Y-%m-%d %H:%M:%S')}"
                )
                block.append(
                    f"唤醒时间: {wake_time.strftime('%Y-%m-%d %H:%M:%S')} "
                    f"(睡眠约 {sleep_str})"
                )

                # PwrTest 时序（如果解析到）
                if pwt_info["enter_time_str"]:
                    block.append(f"PwrTest 记录入睡: {pwt_info['enter_time_str']}")
                if pwt_info["wake_time_str"]:
                    block.append(f"PwrTest 记录唤醒: {pwt_info['wake_time_str']}")

                block.append(f"PwrTest 退出码: {returncode}")
                block.append(f"本次检查是否有异常: {'是' if cycle_fail else '否'}")

                block.append("入睡前指定设备状态:")
                for name, status_str, _ in before_details:
                    block.append(f"  - {name}: {status_str}")

                block.append("唤醒后指定设备状态:")
                for name, status_str, _ in after_details:
                    block.append(f"  - {name}: {status_str}")

                if self._enable_snapshot:
                    block.append("全设备快照对比结果:")
                    if lost:
                        block.append(f" 丢失设备 ({len(lost)}个):")
                        for d in lost:
                            block.append(
                                f"  - {d['FriendlyName']} ({d['InstanceId']})"
                            )
                    else:
                        block.append(" 丢失设备: 无")
                    if new and self._log_new_device:
                        block.append(f" 新增设备 ({len(new)}个):")
                        for d in new:
                            block.append(
                                f"  + {d['FriendlyName']} ({d['InstanceId']})"
                            )
                    else:
                        block.append(" 新增设备: 无")
                    if changes:
                        block.append(f" 状态变化 ({len(changes)}个):")
                        for ch in changes:
                            block.append(
                                f"  * {ch['FriendlyName']} ({ch['InstanceId']}): "
                                f"Status {ch['BeforeStatus']}→{ch['AfterStatus']}, "
                                f"Problem {ch['BeforeProblem']}→{ch['AfterProblem']}"
                            )
                    else:
                        block.append(" 状态变化: 无")

                block.append("=================================\n")
                self.logger.info("\n".join(block))

                self.current_cycle = cycle
                self.safe_after(
                    lambda: self.progress_label.config(
                        text=f"{self.current_cycle} / "
                             f"{self._target_cycles if self._target_cycles else '∞'}"
                    )
                )
                # 将线程内的 device_map 同步回主线程（save_state 会持久化到 state.json）
                self.device_map.update(self._device_map)
                self.save_state()

            self.finish_test()
        except Exception:
            self.logger.exception("测试线程异常退出")
            self.all_ok_so_far = False
            # 异常退出前同步 device_map，避免映射丢失
            self.device_map.update(getattr(self, '_device_map', {}))
            self.finish_test()

    # ---------- 测试结束 ----------

    def finish_test(self):
        if getattr(self, "_finish_called", False):
            return
        self._finish_called = True

        self.test_running = False
        result = "PASS" if self.all_ok_so_far else "FAIL"

        # PwrTest 会话日志尾
        try:
            if hasattr(self, "_pwrtest_session_log") and self._pwrtest_session_log.exists():
                with open(self._pwrtest_session_log, "a", encoding="utf-8") as f:
                    f.write(
                        f"\n{'=' * 60}\n"
                        f"测试结束: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                        f"结果: {result}\n"
                    )
        except Exception:
            pass

        # 写入主日志
        self.logger.info("\n==================================================")
        self.logger.info("========== 测试终止 ==========")
        self.logger.info(
            f"结束时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        self.logger.info(f"总共完成唤醒次数: {self.current_cycle}")
        if self._target_cycles > 0:
            self.logger.info(f"目标次数: {self._target_cycles}")
        self.logger.info(
            f"最终结果: {'通过（所有检查均正常）' if result == 'PASS' else '失败（存在异常周期，详见日志）'}"
        )
        self.logger.info("=================================\n")
        self.save_state()

        # 在日志最顶部插入失败汇总
        if self.log_file and self.log_file.exists():
            try:
                for handler in self.logger.handlers[:]:
                    handler.flush()
                    handler.close()
                    self.logger.removeHandler(handler)

                content = self.log_file.read_text(encoding="utf-8")
                failed = getattr(self, "failed_cycles", [])
                if failed:
                    cycles_str = ", ".join(str(c) for c in failed)
                    summary = (
                        f"***** 失败汇总 *****\n"
                        f"失败次数: {len(failed)} / {self.current_cycle}\n"
                        f"失败的周期: [{cycles_str}]\n"
                        f"********************\n"
                    )
                else:
                    summary = (
                        f"***** 失败汇总 *****\n"
                        f"失败次数: 0 / {self.current_cycle}\n"
                        f"********************\n"
                    )
                self.log_file.write_text(summary + content, encoding="utf-8")
            except Exception:
                pass

        self.safe_after(lambda: self._on_test_finished(result))

    def _on_test_finished(self, result):
        self.start_btn.config(state=tk.NORMAL)
        self.stop_btn.config(state=tk.DISABLED)
        self.reset_btn.config(state=tk.NORMAL)
        self.import_btn.config(state=tk.NORMAL)
        self.save_btn.config(state=tk.NORMAL)
        self.load_btn.config(state=tk.NORMAL)
        self.device_text.config(state=tk.NORMAL)

        if result == "PASS":
            self.status_label.config(text="PASS", foreground="green")
            title, msg = "测试通过", "所有周期均无异常。"
        else:
            self.status_label.config(text="FAIL", foreground="red")
            title, msg = "测试失败", "存在异常周期，详见日志。"

        # 添加 PwrTest 日志提示
        pwrtest_log = getattr(self, "_pwrtest_session_log", None)
        extra = ""
        if pwrtest_log and pwrtest_log.exists():
            extra = f"\n\nPwrTest 原始输出已保存至:\n{pwrtest_log}"

        if messagebox.askyesno(title, f"{msg}{extra}\n是否打开日志文件？"):
            if self.log_file and self.log_file.exists():
                os.startfile(self.log_file)


# ============================================================
#  入口
# ============================================================

if __name__ == "__main__":
    root = tk.Tk()
    app = S3S4PwrTestApp(root)
    root.mainloop()
