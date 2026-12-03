#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
s3_s4_reboot v1.1.2 — S3/S4/Reboot 循环压力测试工具（合并版）
=============================================================
合并自:
  - RebootTestTool_v6.14_cn.py  (循环重启测试)
  - s3s4_pwrtest_v1.3_cn.py     (PwrTest S3/S4 睡眠测试)

功能:
  - 四种模式: 仅S3 / 仅S4 / 仅Reboot / 完整循环(S3→S4→Reboot 串行)
  - S3/S4 阶段: 调 PwrTest.exe /sleep /c:1 做睡眠/休眠唤醒, 进程常驻
  - Reboot 阶段: 调 shutdown /r 真重启, 靠开机自启动(schtasks onlogon)跨重启续跑
  - 三阶段都做: 指定设备 InstanceId 三轮精准匹配 + 黄感(系统其他异常设备)检测
  - 日志顶部实时汇总块(BEGIN/END-LIVE-SUMMARY), 测到一半或测完点开都能看到最新结果
  - pass/fail/已中止 三态结果

Changelog:
  v1.1.2 (2026-11-19)
    - [新增] 低于 1000×700 时自动切换单栏滚动紧凑 UI
    - [改进] 800×600 无显卡驱动测试机固定显示底部操作栏，所有配置可滚动访问

  v1.1.1 (2026-11-19)
    - [改进] 重新设计现代化卡片式 UI，设备列表与运行日志左右分栏
    - [改进] 放大状态信息、主要按钮和默认窗口，统一 Win10/Win11 字体与配色

  v1.1.0 (2026-11-19)
    - [修复] Reboot 改为重启前准备/重启后验证两段式状态机，次数以真实重启并验证为准
    - [修复] 停止与重启命令串行化，旧线程退出前禁止开始新测试
    - [修复] PwrTest 支持取消，设备枚举失败不再误判 PASS
    - [修复] 状态保存失败禁止重启，自启动不可用时禁止进入 Reboot
    - [修复] 汇总只统计已选阶段，兼容中英文 powercfg 输出和 WDK 路径搜索

  v1.0.1 (2026-07-28)
    - [修复] 添加 _state_lock 锁保护状态字典并发访问
    - [修复] _record_cycle_result() 方法添加锁保护
    - [修复] _advance_to_next_phase() 方法添加锁保护
    - [修复] _do_s3_s4_cycle() 中状态修改添加锁保护
    - [修复] _finish_test() 拆分，所有 UI 操作通过 safe_after 调度到主线程
    - [修复] _advance_to_next_phase() 中 UI 操作通过 safe_after 调度
    - [修复] on_stop() 变量语义修正，停止时根据异常状态显示正确弹窗
    - [修复] _advance_to_next_phase() 添加 try-except 处理索引越界
    - [新增] show_result_dialog() 添加居中计算逻辑
    - [改进] __init__ 中显式初始化 _in_reboot_countdown 属性

打包方式:
  pyinstaller --onefile --uac-admin --noconsole ^
    --add-data "tools\\pwrtest.exe;tools" ^
    s3_s4_reboot.py

注意:
  Windows 专用 (PowerShell / shutdown / pwrtest.exe / schtasks)。
  PwrTest 的 /d:n 在 /c:1 模式下无效, 进入前倒计时由 Python 自行处理。
"""

import os
import sys
import re
import json
import time
import ctypes
import subprocess
import threading
import datetime
import traceback
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, filedialog

# ============================================================
# 路径处理 (支持 PyInstaller 打包)
# ============================================================
def get_base_dir():
    """程序所在目录: 打包后用 exe 所在目录, 否则用脚本所在目录"""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    else:
        return os.path.dirname(os.path.abspath(__file__))

SCRIPT_DIR = Path(get_base_dir())
# PyInstaller 解压临时目录 (打包内置 tools/pwrtest.exe 在这里)
BUNDLE_DIR = Path(sys._MEIPASS) if getattr(sys, 'frozen', False) else SCRIPT_DIR

APP_NAME = os.environ.get("STRESS_APP_NAME", "s3_s4_reboot")  # schtasks 自启动任务名
APP_TITLE = os.environ.get("STRESS_APP_TITLE", APP_NAME)
PERSISTENT_DIR = Path(os.environ.get("STRESS_HOME_DIR", str(SCRIPT_DIR)))
LOG_DIR = PERSISTENT_DIR / "Logs"
STATE_FILE = PERSISTENT_DIR / os.environ.get("STRESS_STATE_FILE", "s3_s4_reboot_state.json")
DEVICE_LIST_FILE = PERSISTENT_DIR / os.environ.get("STRESS_DEVICE_LIST_FILE", "device_list.txt")

AUTO_START_FLAG = "--auto" in sys.argv
VERSION = os.environ.get("STRESS_APP_VERSION", "v1.1.2")

# PwrTest 搜索路径
PWRTEST_FILENAME = "pwrtest.exe"
PWRTEST_FILENAME_ALT = "PwrTest.exe"
PWRTEST_SEARCH_PATHS = [
    BUNDLE_DIR / "tools" / PWRTEST_FILENAME,
    BUNDLE_DIR / "tools" / PWRTEST_FILENAME_ALT,
    SCRIPT_DIR / "tools" / PWRTEST_FILENAME,
    SCRIPT_DIR / "tools" / PWRTEST_FILENAME_ALT,
    PERSISTENT_DIR / "tools" / PWRTEST_FILENAME,
    PERSISTENT_DIR / "tools" / PWRTEST_FILENAME_ALT,
    Path("C:/Program Files (x86)/Windows Kits/10/Tools"),
    Path("C:/Program Files (x86)/Windows Kits/11/Tools"),
    Path("C:/Program Files/Windows Kits/10/Tools"),
    Path("C:/Program Files/Windows Kits/11/Tools"),
]

# 旧版 PwrTest 会拒绝过短的定时唤醒（实测 /p:15 输出 Error 且仍返回 0）
MIN_PWRTEST_SLEEP_SECONDS = 30

# 阶段名常量
PHASE_S3 = "S3"
PHASE_S4 = "S4"
PHASE_REBOOT = "Reboot"
ALL_PHASES = [PHASE_S3, PHASE_S4, PHASE_REBOOT]

# ============================================================
# 管理员提权
# ============================================================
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
        if not AUTO_START_FLAG:
            messagebox.showerror("权限不足", f"需要管理员权限才能运行。\n错误: {e}")
        sys.exit(1)

# ============================================================
# 自启动 (schtasks onlogon)
# ============================================================
def is_in_startup():
    try:
        res = subprocess.run(["schtasks", "/query", "/tn", APP_NAME],
                             capture_output=True, text=True, timeout=10,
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
                       capture_output=True, timeout=15,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        res = subprocess.run([
            "schtasks", "/create", "/tn", APP_NAME, "/tr", cmd,
            "/sc", "onlogon", "/rl", "highest", "/f"
        ], capture_output=True, text=True, timeout=15,
           creationflags=subprocess.CREATE_NO_WINDOW)
        return res.returncode == 0
    except Exception as e:
        print(f"[ERROR] 添加启动项失败: {e}")
        return False

def remove_from_startup():
    """移除计划任务；任务已不存在也视为达到目标状态。"""
    try:
        res = subprocess.run(["schtasks", "/delete", "/tn", APP_NAME, "/f"],
                             capture_output=True, text=True, timeout=15,
                             creationflags=subprocess.CREATE_NO_WINDOW)
        if res.returncode == 0:
            return True
        return not is_in_startup()
    except Exception as e:
        print(f"[ERROR] 移除启动项失败: {e}")
        return False

def cancel_pending_reboot():
    """取消本工具已设置但尚未执行的延迟重启。"""
    try:
        res = subprocess.run(
            ["shutdown", "/a"], capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return res.returncode == 0
    except Exception as e:
        print(f"[ERROR] 取消重启失败: {e}")
        return False

# ============================================================
# PwrTest 引擎
# ============================================================
def find_pwrtest():
    """查找 PwrTest.exe；文件候选与 WDK 目录候选分开处理。"""
    for candidate in PWRTEST_SEARCH_PATHS:
        if candidate.is_file():
            return str(candidate.resolve())

    path_dirs = os.environ.get("PATH", "").split(os.pathsep)
    for p in path_dirs:
        p = p.strip()
        if not p:
            continue
        for fname in (PWRTEST_FILENAME, PWRTEST_FILENAME_ALT):
            candidate = Path(p) / fname
            if candidate.is_file():
                return str(candidate.resolve())

    arch = os.environ.get("PROCESSOR_ARCHITECTURE", "").lower()
    preferred_arch = "arm64" if "arm64" in arch else ("x64" if "64" in arch else "x86")
    matches = []
    for base in PWRTEST_SEARCH_PATHS:
        if not base.is_dir():
            continue
        for root, _dirs, files in os.walk(str(base)):
            for fname in files:
                if fname.lower() == PWRTEST_FILENAME:
                    matches.append(Path(root) / fname)
    if not matches:
        return None
    matches.sort(key=lambda p: (
        preferred_arch not in str(p).lower(),
        "x64" not in str(p).lower() if preferred_arch == "x64" else False,
        len(str(p)),
    ))
    return str(matches[0].resolve())

def run_pwrtest_cycle(pwrtest_path, mode, wake_seconds=None, xml_path=None, cancel_event=None):
    """执行一次 PwrTest 周期；支持停止请求和超时后输出保留。"""
    state_num = mode.upper().replace("S", "")
    cmd = [pwrtest_path, "/sleep", f"/s:{state_num}", "/c:1"]
    if wake_seconds is not None:
        cmd.append(f"/p:{wake_seconds}")
    if xml_path:
        cmd.append(f"/l:{xml_path}")
    proc_timeout = (wake_seconds * 2 + 120) if wake_seconds is not None else 43200
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding='utf-8', errors='replace',
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    deadline = time.monotonic() + proc_timeout
    try:
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
                stdout, stderr = proc.communicate(timeout=5)
                return -15, stdout or "", stderr or "用户停止，PwrTest 已取消"
            if time.monotonic() >= deadline:
                proc.kill()
                stdout, stderr = proc.communicate(timeout=5)
                raise subprocess.TimeoutExpired(
                    cmd, proc_timeout, output=stdout or "", stderr=stderr or ""
                )
            if cancel_event:
                cancel_event.wait(0.2)
            else:
                time.sleep(0.2)
        stdout, stderr = proc.communicate(timeout=5)
        return proc.returncode, stdout or "", stderr or ""
    except Exception:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        raise

def parse_pwrtest_output(stdout):
    """从 PwrTest 输出提取时序信息"""
    result = {"enter_time_str": None, "wake_time_str": None, "sleep_seconds": None}
    for line in stdout.splitlines():
        m = re.search(r'Entering\s+Sleep\s+\(S[34]\)\s+at\s+(.+)', line)
        if m:
            result["enter_time_str"] = m.group(1).strip()
        m = re.search(r'Wake\s+from\s+Sleep\s+\(S[34]\)\s+at\s+(.+)', line)
        if m:
            result["wake_time_str"] = m.group(1).strip()
        m = re.search(r'Sleep\s+time\s*=\s*(\d+)\s*seconds?', line)
        if m:
            result["sleep_seconds"] = int(m.group(1))
    return result

PWRTEST_ERROR_TABLE = {
    1:    "ERROR_INVALID_FUNCTION — PwrTest 功能调用无效",
    5:    "ERROR_ACCESS_DENIED — 权限不足（请以管理员身份运行）",
    87:   "ERROR_INVALID_PARAMETER — 参数格式错误",
    1285: "ERROR_PLATFORM_NOT_MATCH — 可执行文件架构不匹配或文件损坏",
    1639: "ERROR_INVALID_COMMAND_LINE — 命令行语法错误",
}

def lookup_pwrtest_error(exit_code):
    desc = PWRTEST_ERROR_TABLE.get(exit_code)
    if desc:
        return f"0x{exit_code:X} / {exit_code} — {desc}"
    return f"0x{exit_code:X} / {exit_code} — 未知（请检查 PwrTest 原始输出日志）"

def detect_pwrtest_error(returncode, stdout, stderr):
    """旧版 PwrTest 出错时仍可能返回 0，必须同时检查控制台输出。"""
    for line in f"{stdout or ''}\n{stderr or ''}".splitlines():
        stripped = line.strip()
        if stripped.startswith(("Error:", "ERROR:")):
            return stripped[:200]
    if returncode != 0:
        return lookup_pwrtest_error(returncode)
    return None

def check_system_sleep_capability():
    """检查系统支持的 ACPI 睡眠状态, 返回 (支持S3, 支持S4, 详情文本)"""
    try:
        result = subprocess.run(
            ["powercfg.exe", "/a"], capture_output=True, timeout=15,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        if result.returncode != 0:
            raise RuntimeError(f"powercfg /a 返回码 {result.returncode}")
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

        s3_ok = False
        s4_ok = False
        in_available = True
        for line in output.splitlines():
            stripped = line.strip()
            lower = stripped.lower()
            if ("没有以下睡眠状态" in stripped or
                    "following sleep states are not available" in lower):
                in_available = False
                continue
            if ("上的以下睡眠状态" in stripped or
                    ("following sleep states are available" in lower and "not available" not in lower)):
                in_available = True
                continue
            if not in_available:
                continue
            if re.search(r'待机\s*\(S3\)', stripped) or 'S3' in stripped.upper():
                if '不' not in stripped and 'unavail' not in stripped.lower():
                    s3_ok = True
            if re.search(r'(休眠|Hibernate)', stripped) or '休眠' in stripped:
                if '不' not in stripped and 'unavail' not in stripped.lower():
                    s4_ok = True
        return s3_ok, s4_ok, output.strip()
    except Exception as e:
        return False, False, f"无法检查电源能力: {e}"

# ============================================================
# 设备快照与检查 (合并版: s3s4 三轮匹配 + 重启工具黄感)
# ============================================================
def execute_powershell(command, timeout=30):
    prefix = (
        "$OutputEncoding = [System.Text.Encoding]::UTF8; "
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    )
    full_cmd = prefix + command
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", full_cmd],
        capture_output=True, text=True, timeout=timeout,
        encoding='utf-8', errors='replace',
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "PowerShell 执行失败")
    return proc.stdout.strip()

def get_all_devices_snapshot():
    """获取全设备快照 {InstanceId: {FriendlyName, Class, Status, Problem, SerialNumber}}, 返回 (snapshot, skipped)"""
    cmd = (
        "@{ "
        "pnp = @(Get-PnpDevice -PresentOnly | Select-Object FriendlyName, InstanceId, Class, Status, Problem); "
        "disks = @(Get-CimInstance Win32_DiskDrive -ErrorAction SilentlyContinue | Select-Object PNPDeviceID, SerialNumber) "
        "} | ConvertTo-Json -Depth 3"
    )
    data = execute_powershell(cmd, timeout=30)
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise RuntimeError("设备查询返回格式无效")
    devices = payload.get("pnp")
    if devices is None:
        raise RuntimeError("设备查询返回 null，无法形成有效快照")
    if isinstance(devices, dict):
        devices = [devices]
    if not isinstance(devices, list):
        raise RuntimeError("设备查询返回格式无效")

    serial_map = {}
    disks = payload.get("disks") or []
    if isinstance(disks, dict):
        disks = [disks]
    for d in disks:
        if isinstance(d, dict):
            pnp_id = (d.get("PNPDeviceID") or "").strip()
            sn = (d.get("SerialNumber") or "").strip()
            if pnp_id and sn:
                serial_map[pnp_id.upper()] = sn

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
            "SerialNumber": serial_map.get(iid.upper(), ""),
        }
    if not snapshot:
        raise RuntimeError("设备快照为空，无法验证设备状态")
    return snapshot, skipped

def get_last_boot_time():
    """返回稳定的 UTC 启动时间，用于确认 Reboot 后确实换过一次系统启动。"""
    cmd = (
        "(Get-CimInstance -ClassName Win32_OperatingSystem)."
        "LastBootUpTime.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ss.fffffffZ')"
    )
    boot_time = execute_powershell(cmd, timeout=15)
    if not boot_time:
        raise RuntimeError("未读取到系统启动时间")
    return boot_time

_ENTRY_TAG_RE = re.compile(
    r'^(.+?)\s*\[ID:\.\.\.([^\|\]]+?)(?:\s*\|\s*SN:[^\]]+)?\]\s*$'
)

def _format_device_entry(iid, dev, duplicate=False):
    """格式化设备列表条目；同名设备附带 InstanceId 后缀与磁盘序列号。"""
    fn = dev.get("FriendlyName") or ""
    if not duplicate:
        return fn
    iid_tail = iid[-16:] if len(iid) > 16 else iid
    sn = (dev.get("SerialNumber") or "").strip()
    if sn:
        return f"{fn} [ID:...{iid_tail} | SN:{sn}]"
    return f"{fn} [ID:...{iid_tail}]"

def _parse_device_entry(entry):
    """解析带 [ID:... | SN:...] 后缀的设备条目，返回 (base_name, id_suffix_or_None)。"""
    m = _ENTRY_TAG_RE.match(entry.strip())
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return entry.strip(), None

def get_all_device_names():
    """获取所有设备名称列表 (同名多设备按 InstanceId 展开并附带序列号)"""
    try:
        snap, _ = get_all_devices_snapshot()
        name_counts = {}
        for dev in snap.values():
            fn = dev.get("FriendlyName") or ""
            if fn:
                key = fn.lower()
                name_counts[key] = name_counts.get(key, 0) + 1
        entries = []
        for iid, dev in snap.items():
            fn = dev.get("FriendlyName") or ""
            if not fn:
                continue
            dup = name_counts.get(fn.lower(), 0) > 1
            entries.append(_format_device_entry(iid, dev, duplicate=dup))
        return sorted(set(entries))
    except Exception:
        return []

def _strip_tag(name):
    """去掉设备名末尾 ' #数字' 或 '[ID:...]' 后缀"""
    base, _ = _parse_device_entry(name)
    return re.sub(r'\s*#\d+\s*$', '', base).strip()

def _device_is_error(dev):
    """设备是否处于异常状态"""
    return dev.get("Status", "Unknown") != "OK" or dev.get("Problem", 0) != 0

def check_devices_unified(device_names, snapshot, device_map=None, friendly_map_out=None,
                          ignore_yellow=False):
    """合并设备检查: 三轮 InstanceId 匹配 + 黄感扫描

    参数:
        device_names      : list[str]  指定设备名列表
        snapshot          : dict       get_all_devices_snapshot() 的快照 (S3/S4阶段传快照; Reboot阶段传None则内部现取)
        device_map        : dict       历史映射 FriendlyName -> InstanceId
        friendly_map_out  : dict       传出参数, 更新后的映射写回
        ignore_yellow     : bool       忽略黄感不计入异常

    返回:
        (user_results, extra_yellows, new_map)
        user_results  : dict[str,str]   设备名 -> 状态描述 (如 "✅ 存在且正常 (InstanceId: ...XXX)")
        extra_yellows : list[str]       系统中其他异常设备名 (黄感)
        new_map       : dict            更新后的 FriendlyName -> InstanceId 映射
    """
    if friendly_map_out is None:
        friendly_map_out = {}
    if device_map is None:
        device_map = {}
    for k, v in device_map.items():
        friendly_map_out.setdefault(k, v)

    # 如果没传快照 (Reboot 阶段), 现场取一次
    if snapshot is None:
        try:
            snapshot, _ = get_all_devices_snapshot()
        except Exception as e:
            user_results = {name: f"❌ 检查失败({str(e)[:50]})" for name in device_names}
            return user_results, [], dict(friendly_map_out)

    user_results = {}
    extra_yellows = []
    matched_instance_ids = set()

    # 索引: lowercase FriendlyName -> [(iid, dev)], base -> [(iid, dev)]
    fn_index = {}
    base_index = {}
    for iid, dev in snapshot.items():
        fn = dev.get("FriendlyName", "")
        fn_lower = fn.lower()
        if fn_lower:
            fn_index.setdefault(fn_lower, []).append((iid, dev))
        base = _strip_tag(fn).lower()
        if base:
            base_index.setdefault(base, []).append((iid, dev))

    # ---- 三轮匹配 (+ [ID:...] 精准后缀匹配) ----
    for name in device_names:
        matched = None
        match_round = 0
        base_entry, id_suffix = _parse_device_entry(name)

        # Round 1: 已有映射 InstanceId 精准匹配；一个 IID 不能同时满足多个名单项
        known_iid = friendly_map_out.get(name)
        if known_iid and known_iid in snapshot and known_iid not in matched_instance_ids:
            matched = (known_iid, snapshot[known_iid])
            match_round = 1

        # Round 1.5: 名单自带 [ID:...后缀] 时按 InstanceId 后缀精确匹配
        if matched is None and id_suffix:
            suffix_lower = id_suffix.lower()
            candidates = [
                (iid, dev) for iid, dev in snapshot.items()
                if iid not in matched_instance_ids and iid.lower().endswith(suffix_lower)
            ]
            if len(candidates) == 1:
                matched = candidates[0]
                match_round = 2
            elif len(candidates) > 1:
                # 若极少数情况后缀仍碰撞，再叠加 FriendlyName 过滤
                fn_candidates = [
                    item for item in candidates
                    if (item[1].get("FriendlyName") or "").lower() == base_entry.lower()
                ]
                if len(fn_candidates) == 1:
                    matched = fn_candidates[0]
                    match_round = 2
                else:
                    user_results[name] = "❌ 匹配不唯一（存在多个相同 ID 后缀的设备）"
                    continue

        # Round 2: FriendlyName 精确匹配 (仅无 [ID:...] 后缀时)
        if matched is None and not id_suffix:
            candidates = [item for item in fn_index.get(name.lower(), [])
                          if item[0] not in matched_instance_ids]
            if len(candidates) > 1:
                user_results[name] = "❌ 匹配不唯一（存在多个同名设备，请使用导入功能选择带 ID 的设备）"
                continue
            if candidates:
                matched = candidates[0]
                match_round = 2

        # Round 3: 去 #数字 后缀模糊匹配 (仅无 [ID:...] 后缀时)
        if matched is None and not id_suffix:
            name_base = _strip_tag(name).lower()
            if name_base:
                candidates = [item for item in base_index.get(name_base, [])
                              if item[0] not in matched_instance_ids]
                if len(candidates) > 1:
                    user_results[name] = "❌ 匹配不唯一（多个设备名称仅编号不同）"
                    continue
                if candidates:
                    matched = candidates[0]
                    match_round = 3

        if matched is None:
            user_results[name] = "❌ 缺失（未找到对应设备）"
        else:
            iid, dev = matched
            if match_round > 1:
                friendly_map_out[name] = iid
            matched_instance_ids.add(iid)
            iid_short = iid[-20:] if len(iid) > 20 else iid
            sn = (dev.get("SerialNumber") or "").strip()
            sn_tag = f", SN: {sn}" if sn else ""
            if _device_is_error(dev):
                user_results[name] = (
                    f"❌ 存在但驱动异常 (Status={dev['Status']}, Problem={dev['Problem']}) "
                    f"(InstanceId: ...{iid_short}{sn_tag})"
                )
            else:
                user_results[name] = f"✅ 存在且正常 (InstanceId: ...{iid_short}{sn_tag})"

    # ---- 黄感: 系统中其他异常设备 (排除已匹配的) ----
    for iid, dev in snapshot.items():
        fn = dev.get("FriendlyName", "")
        if not fn or iid in matched_instance_ids:
            continue
        if _device_is_error(dev):
            extra_yellows.append(fn)
    extra_yellows = sorted(set(extra_yellows))

    return user_results, extra_yellows, dict(friendly_map_out)

def check_specified_ok(user_results, device_names=None):
    """判断指定设备是否全部正常；非空名单必须逐项有结果，禁止空结果误判通过。"""
    if device_names:
        expected = set(device_names)
        if set(user_results) != expected:
            return False
    for status in user_results.values():
        if "存在且正常" not in status:
            return False
    return True

def compare_snapshots(before, after, ignore_status_change=False):
    """对比快照, 返回 (lost, new, changes)"""
    lost = [{**before[i], "InstanceId": i} for i in (set(before) - set(after))]
    new = [{**after[i], "InstanceId": i} for i in (set(after) - set(before))]
    changes = []
    if not ignore_status_change:
        for i in set(before) & set(after):
            b, a = before[i], after[i]
            if b["Status"] != a["Status"] or b["Problem"] != a["Problem"]:
                if a["Status"] != "OK" or a["Problem"] != 0:
                    changes.append({
                        **a, "InstanceId": i,
                        "BeforeStatus": b["Status"], "BeforeProblem": b["Problem"],
                        "AfterStatus": a["Status"], "AfterProblem": a["Problem"],
                    })
    return lost, new, changes

# ============================================================
# 日志
# ============================================================
SUMMARY_BEGIN = "---BEGIN-LIVE-SUMMARY---"
SUMMARY_END   = "---END-LIVE-SUMMARY---"
_LOG_LOCK = threading.RLock()

def _atomic_write(path, content):
    """原子写: 先写临时文件再 replace, 失败重试"""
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

def _atomic_append(path, text):
    """追加写 (带 fsync)"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, 'a', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        return True
    except Exception as e:
        print(f"[ERROR] 追加写失败 {path}: {e}")
        return False

def write_log_header(log_path, start_time):
    """写日志文件头 + 空的实时汇总块占位"""
    content = (
        f"{APP_TITLE} {VERSION} 日志\n"
        f"启动时间: {start_time}\n"
        f"============================================================\n"
        f"\n"
        f"{SUMMARY_BEGIN}\n"
        f"（测试尚未开始或汇总正在生成）\n"
        f"{SUMMARY_END}\n"
    )
    with _LOG_LOCK:
        return _atomic_write(log_path, content)

def append_detail_log(log_path, block_text):
    """追加一段明细日志，返回是否写入成功。"""
    if not log_path:
        return False
    with _LOG_LOCK:
        return _atomic_append(log_path, block_text + "\n")

def rewrite_live_summary(log_path, summary_text):
    """在与明细追加相同的锁内重写顶部汇总，避免读改写竞态。"""
    if not log_path:
        return False
    with _LOG_LOCK:
        path = Path(log_path)
        if not path.exists():
            return False
        try:
            content = path.read_text(encoding='utf-8')
        except Exception as e:
            print(f"[ERROR] 读日志失败: {e}")
            return False

        pattern = re.compile(
            re.escape(SUMMARY_BEGIN) + r'.*?' + re.escape(SUMMARY_END),
            re.DOTALL
        )
        new_block = f"{SUMMARY_BEGIN}\n{summary_text}\n{SUMMARY_END}"
        if pattern.search(content):
            new_content = pattern.sub(new_block, content, count=1)
        else:
            new_content = content.replace(
                "============================================================\n",
                "============================================================\n\n" + new_block + "\n",
                1
            )
        return _atomic_write(log_path, new_content)

# ============================================================
# 状态持久化
# ============================================================
def default_state():
    return {
        "state_version": 2,
        "test_active": False,
        "mode": "full",              # s3 / s4 / reboot / full
        "phases": [PHASE_S3, PHASE_S4, PHASE_REBOOT],  # 待跑阶段队列
        "current_phase": None,       # S3 / S4 / Reboot
        "phase_counts": {            # 各阶段已完成次数
            PHASE_S3: 0, PHASE_S4: 0, PHASE_REBOOT: 0
        },
        "phase_targets": {           # 各阶段目标次数
            PHASE_S3: 0, PHASE_S4: 0, PHASE_REBOOT: 0
        },
        "phase_failed": {            # 各阶段失败次数
            PHASE_S3: 0, PHASE_S4: 0, PHASE_REBOOT: 0
        },
        "fail_details": {            # 各阶段失败详情 [ {cycle, desc}, ... ]
            PHASE_S3: [], PHASE_S4: [], PHASE_REBOOT: []
        },
        "device_fail_stats": {},     # 按设备唯一标识统计异常次数 {key: {label, count, cycles}}
        "all_ok_so_far": True,
        "log_file": None,
        "device_map": {},            # FriendlyName -> InstanceId
        "device_list": [],           # 本次测试冻结的监控名单，跨重启不再读取 UI/外部文件
        "reboot_before_snapshot": None,  # Reboot 重启前快照 (JSON), 重启后对比用
        "reboot_pending": False,     # True=存在重启准备/已发令状态，恢复时按 command_sent 分流
        "reboot_pending_cycle": 0,
        "reboot_previous_boot": None,
        "reboot_command_sent": False, # shutdown 已成功返回且该事实已落盘
        "paused_by_user": False,
        "stop_reason": None,         # 完成/中止时的原因
        # 测试参数 (启动时拷贝, --auto 续跑时复用)
        "params": {
            "pre_sleep_wait": 15,
            "post_wake_wait": 15,
            "wake_mode": "timer",
            "wake_timer_sec": 30,
            "reboot_countdown": 15,
            "post_boot_wait": 15,
            "enable_snapshot": True,
            "loss_as_fail": True,
            "ignore_status_change": False,
            "log_new_device": True,
            "ignore_yellow": False,
        },
        "last_update": None,
    }

def load_state():
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding='utf-8'))
            if data.get("state_version", 1) < 2 and data.get("test_active", False):
                # v1.0 的 Reboot 计数和 pending 语义不兼容，禁止自动续跑旧进度。
                data["test_active"] = False
                data["stop_reason"] = "legacy_state"
                data["reboot_pending"] = False
                data["reboot_pending_cycle"] = 0
                data["reboot_previous_boot"] = None
                data["reboot_command_sent"] = False
                data["reboot_before_snapshot"] = None
            base = default_state()
            base.update(data)
            # 补齐嵌套默认值
            for k in ("phase_counts", "phase_targets", "phase_failed", "fail_details", "device_fail_stats", "params"):
                if k in data and isinstance(data[k], dict):
                    base[k] = {**default_state()[k], **data[k]}
            return base
        except Exception:
            pass
    return default_state()

_STATE_LOCK = threading.Lock()

def save_state(state):
    """原子写状态文件并返回结果；Reboot 发命令前必须检查该返回值。"""
    state["last_update"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _STATE_LOCK:
        tmp = str(STATE_FILE) + ".tmp"
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, str(STATE_FILE))
            return True
        except Exception as e:
            print(f"[ERROR] 保存状态失败: {e}")
            return False

def reset_state(state):
    """重置计数相关字段 (保留参数和设备列表)"""
    base = default_state()
    state["test_active"] = False
    state["current_phase"] = None
    state["phase_counts"] = base["phase_counts"]
    state["phase_failed"] = base["phase_failed"]
    state["fail_details"] = base["fail_details"]
    state["device_fail_stats"] = {}
    state["all_ok_so_far"] = True
    state["log_file"] = None
    state["device_map"] = {}
    state["device_list"] = []
    state["reboot_before_snapshot"] = None
    state["reboot_pending"] = False
    state["reboot_pending_cycle"] = 0
    state["reboot_previous_boot"] = None
    state["reboot_command_sent"] = False
    state["paused_by_user"] = False
    state["stop_reason"] = None
    return save_state(state)

# ============================================================
# 设备列表文件
# ============================================================
def load_device_list():
    if DEVICE_LIST_FILE.exists():
        try:
            return [line.strip() for line in DEVICE_LIST_FILE.read_text(encoding='utf-8').splitlines() if line.strip()]
        except Exception:
            pass
    return []

def save_device_list(devices):
    try:
        DEVICE_LIST_FILE.write_text('\n'.join(devices) + '\n', encoding='utf-8')
        return True
    except Exception as e:
        print(f"[ERROR] 保存设备列表失败: {e}")
        return False


# ============================================================
# pass/fail/中止 结果弹窗 (沿用重启工具的绿/红弹窗)
# ============================================================
def show_result_dialog(parent=None, passed=True, aborted=False, timeout=15000):
    win = tk.Toplevel(parent)
    win.title("测试完成")
    win.geometry("320x170")
    win.resizable(False, False)
    if parent:
        win.transient(parent)
        # 计算居中位置
        parent.update_idletasks()
        parent_x = parent.winfo_x()
        parent_y = parent.winfo_y()
        parent_w = parent.winfo_width()
        parent_h = parent.winfo_height()
        win_w = 320
        win_h = 170
        x = parent_x + (parent_w - win_w) // 2
        y = parent_y + (parent_h - win_h) // 2
        win.geometry(f"+{x}+{y}")
    else:
        # 没有父窗口时居中到屏幕
        win.update_idletasks()
        screen_w = win.winfo_screenwidth()
        screen_h = win.winfo_screenheight()
        x = (screen_w - 320) // 2
        y = (screen_h - 170) // 2
        win.geometry(f"+{x}+{y}")

    if aborted and not passed:
        bg, fg, title, msg = "#ffd4d4", "#cc0000", "✗ FAIL（已中止）", "测试中止前已出现异常，请查看日志。"
    elif aborted:
        bg, fg, title, msg = "#fff4cc", "#cc9900", "⊘ 已中止", "测试被用户中途停止，未跑完全部阶段。"
    elif passed:
        bg, fg, title, msg = "#d4ffd4", "green", "✓ PASS", "所有检查均正常，测试通过！"
    else:
        bg, fg, title, msg = "#ffd4d4", "red", "✗ FAIL", "测试过程中出现过异常，请查看日志。"

    win.configure(bg=bg)
    frame = tk.Frame(win, bg=bg)
    frame.pack(expand=True, fill=tk.BOTH)
    tk.Label(frame, text=title, font=("Microsoft YaHei", 24, "bold"), fg=fg, bg=bg).pack(pady=15)
    tk.Label(frame, text=msg, font=("Microsoft YaHei", 10), bg=bg).pack()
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


# ============================================================
# 日志名生成
# ============================================================
def make_log_filename(mode):
    """按所跑模式生成日志文件名: s3_log / s4_log / reboot_log / s3_s4_reboot_log"""
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    if mode == "s3":
        prefix = "s3"
    elif mode == "s4":
        prefix = "s4"
    elif mode == "reboot":
        prefix = "reboot"
    else:  # full
        prefix = "s3_s4_reboot"
    return LOG_DIR / f"{prefix}_log_{ts}.txt"


# ============================================================
# 主 GUI 应用
# ============================================================
class UnifiedStressApp:
    def __init__(self, root):
        self.root = root
        self.root.title(f"统一压力测试工具 {VERSION}")
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        self._compact_ui = screen_width < 1000 or screen_height < 700
        if self._compact_ui:
            window_width = max(640, min(760, screen_width - 20))
            window_height = max(460, min(520, screen_height - 80))
            pos_x = max(0, (screen_width - window_width) // 2)
            pos_y = max(0, (screen_height - window_height - 40) // 2)
            self.root.geometry(f"{window_width}x{window_height}+{pos_x}+{pos_y}")
            self.root.minsize(640, 460)
        else:
            self.root.geometry("1120x720")
            self.root.minsize(1000, 700)
        self.root.configure(bg="#F1F5F9")

        # ----- 状态 -----
        self.state = load_state()
        self.device_names = load_device_list()
        self.test_running = False
        self.stop_requested = False
        self.paused = False
        self.test_thread = None
        self.log_file = None
        self._destroying = False
        self._importing = False
        self._finish_called = False
        self._in_reboot_countdown = False
        self._state_lock = threading.RLock()
        self._run_id = 0
        self._cancel_event = threading.Event()
        self._stopping = False
        self._close_after_stop = False
        self._reboot_command_sent = False
        self._stop_cancel_failed = False

        # PwrTest 引擎与睡眠能力
        self._pwrtest_path = None
        self._pwrtest_status_var = tk.StringVar(value="检测中...")
        self._sleep_cap_var = tk.StringVar(value="")

        # tkinter 变量
        self.mode_var = tk.StringVar(value="full")          # s3 / s4 / reboot / full
        self.enable_snapshot = tk.BooleanVar(value=True)
        self.loss_as_fail = tk.BooleanVar(value=True)
        self.ignore_status_change = tk.BooleanVar(value=False)
        self.log_new_device = tk.BooleanVar(value=True)
        self.ignore_yellow_var = tk.BooleanVar(value=False)

        self.startup_var = tk.StringVar(value="已添加" if is_in_startup() else "未添加")

        self._setup_styles()
        self._build_ui()

        # 异步检测 PwrTest / 睡眠能力 / 加载设备列表
        self.root.after(100, self._detect_pwrtest_async)
        self.root.after(150, self._detect_sleep_cap_async)
        self.root.after(200, self._load_default_device_list)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        # 自动启动: 若有未完成测试则接着跑
        if AUTO_START_FLAG:
            self.root.after(1000, self.auto_start)
        else:
            self._log_status(self._manual_start_hint())
            if self.state.get("test_active", False):
                self.root.after(500, self._offer_resume)
            elif self.state.get("stop_reason") == "legacy_state":
                self.root.after(500, lambda: messagebox.showwarning(
                    "旧版测试进度已停用",
                    "v1.0 的 Reboot 计数方式与当前版本不兼容，旧进度不会续跑。请开始新测试。"))

    # ------------------------------------------------------------------
    # UI 构建
    # ------------------------------------------------------------------
    def _setup_styles(self):
        """统一的浅色卡片主题，使用 Win10/Win11 自带字体。"""
        self.colors = {
            "bg": "#F1F5F9", "card": "#FFFFFF", "navy": "#0F172A",
            "text": "#0F172A", "muted": "#64748B", "primary": "#2563EB",
            "primary_hover": "#1D4ED8", "border": "#E2E8F0",
            "success": "#16A34A", "danger": "#DC2626", "warning": "#D97706",
        }
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        self.root.option_add("*Font", ("Microsoft YaHei UI", 10))
        style.configure(".", background=self.colors["bg"], foreground=self.colors["text"],
                        font=("Microsoft YaHei UI", 10))
        style.configure("TFrame", background=self.colors["bg"])
        style.configure("Card.TFrame", background=self.colors["card"])
        style.configure("TLabel", background=self.colors["bg"], foreground=self.colors["text"])
        style.configure("Card.TLabel", background=self.colors["card"], foreground=self.colors["text"])
        style.configure("CardTitle.TLabel", background=self.colors["card"],
                        foreground=self.colors["text"], font=("Microsoft YaHei UI", 12, "bold"))
        style.configure("CardHint.TLabel", background=self.colors["card"],
                        foreground=self.colors["muted"], font=("Microsoft YaHei UI", 9))
        style.configure("StatusCaption.TLabel", background=self.colors["card"],
                        foreground=self.colors["muted"], font=("Microsoft YaHei UI", 9))
        style.configure("StatusValue.TLabel", background=self.colors["card"],
                        foreground=self.colors["text"], font=("Microsoft YaHei UI", 16, "bold"))
        style.configure("Progress.TLabel", background=self.colors["card"],
                        foreground=self.colors["primary"], font=("Microsoft YaHei UI", 25, "bold"))
        style.configure("Countdown.TLabel", background=self.colors["card"],
                        foreground=self.colors["warning"], font=("Microsoft YaHei UI", 13, "bold"))
        style.configure("Failure.TLabel", background=self.colors["card"],
                        foreground=self.colors["danger"], font=("Microsoft YaHei UI", 15, "bold"))
        style.configure("TButton", padding=(10, 7), borderwidth=0,
                        font=("Microsoft YaHei UI", 10))
        style.configure("Primary.TButton", padding=(18, 10), background=self.colors["primary"],
                        foreground="#FFFFFF", font=("Microsoft YaHei UI", 11, "bold"))
        style.map("Primary.TButton",
                  background=[("active", self.colors["primary_hover"]),
                              ("disabled", "#93C5FD")],
                  foreground=[("disabled", "#EFF6FF")])
        style.configure("Danger.TButton", padding=(16, 10), background=self.colors["danger"],
                        foreground="#FFFFFF", font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Danger.TButton", background=[("active", "#B91C1C"), ("disabled", "#FCA5A5")])
        style.configure("Secondary.TButton", padding=(11, 7), background="#E2E8F0",
                        foreground=self.colors["text"])
        style.map("Secondary.TButton", background=[("active", "#CBD5E1"), ("disabled", "#F1F5F9")])
        style.configure("Link.TButton", padding=(7, 4), background=self.colors["card"],
                        foreground=self.colors["primary"], font=("Microsoft YaHei UI", 9))
        style.map("Link.TButton", background=[("active", self.colors["card"])],
                  foreground=[("active", self.colors["primary_hover"])])
        style.configure("TCheckbutton", background=self.colors["card"], foreground=self.colors["text"],
                        padding=(4, 4))
        style.configure("TRadiobutton", background=self.colors["card"], foreground=self.colors["text"],
                        padding=(8, 5))
        style.configure("TEntry", fieldbackground="#F8FAFC", foreground=self.colors["text"],
                        bordercolor=self.colors["border"], padding=6)
        style.configure("TPanedwindow", background=self.colors["bg"])
        style.configure("Sash", sashthickness=8)

    def _build_ui(self):
        if self._compact_ui:
            self._build_ui_compact()
            return
        main = ttk.Frame(self.root, padding=(16, 8))
        main.pack(fill=tk.BOTH, expand=True)

        # 顶部品牌栏
        header = tk.Frame(main, bg=self.colors["navy"], height=64)
        header.pack(fill=tk.X, pady=(0, 12))
        header.pack_propagate(False)
        title_box = tk.Frame(header, bg=self.colors["navy"])
        title_box.pack(side=tk.LEFT, padx=20, pady=8)
        tk.Label(title_box, text="统一压力测试控制台", bg=self.colors["navy"],
                 fg="#FFFFFF", font=("Microsoft YaHei UI", 18, "bold")).pack(anchor=tk.W)
        tk.Label(title_box, text="S3 睡眠  /  S4 休眠  /  Reboot 重启", bg=self.colors["navy"],
                 fg="#94A3B8", font=("Microsoft YaHei UI", 9)).pack(anchor=tk.W, pady=(2, 0))
        tk.Label(header, text=VERSION, bg="#1E3A8A", fg="#DBEAFE",
                 font=("Microsoft YaHei UI", 10, "bold"), padx=12, pady=5).pack(side=tk.RIGHT, padx=20)

        def card(parent, title, hint=""):
            frame = ttk.Frame(parent, style="Card.TFrame", padding=10)
            ttk.Label(frame, text=title, style="CardTitle.TLabel").pack(anchor=tk.W)
            if hint:
                ttk.Label(frame, text=hint, style="CardHint.TLabel").pack(anchor=tk.W, pady=(2, 0))
            return frame

        # 状态总览
        status_card = card(main, "运行总览")
        status_card.pack(fill=tk.X, pady=(0, 10))
        metrics = ttk.Frame(status_card, style="Card.TFrame")
        metrics.pack(fill=tk.X, pady=(4, 3))
        for col in range(4):
            metrics.columnconfigure(col, weight=1, uniform="metrics")
        status_box = ttk.Frame(metrics, style="Card.TFrame")
        status_box.grid(row=0, column=0, sticky=tk.W, padx=(0, 12))
        ttk.Label(status_box, text="当前状态", style="StatusCaption.TLabel").pack(anchor=tk.W)
        self.status_label = ttk.Label(status_box, text="未开始", style="StatusValue.TLabel")
        self.status_label.pack(anchor=tk.W, pady=(4, 0))
        progress_box = ttk.Frame(metrics, style="Card.TFrame")
        progress_box.grid(row=0, column=1, sticky=tk.W, padx=12)
        ttk.Label(progress_box, text="阶段 / 进度", style="StatusCaption.TLabel").pack(anchor=tk.W)
        self.progress_label = ttk.Label(progress_box, text="0 / 0", style="Progress.TLabel")
        self.progress_label.pack(anchor=tk.W, pady=(1, 0))
        countdown_box = ttk.Frame(metrics, style="Card.TFrame")
        countdown_box.grid(row=0, column=2, sticky=tk.W, padx=12)
        ttk.Label(countdown_box, text="倒计时", style="StatusCaption.TLabel").pack(anchor=tk.W)
        self.countdown_label = ttk.Label(countdown_box, text="—", style="Countdown.TLabel")
        self.countdown_label.pack(anchor=tk.W, pady=(7, 0))
        fail_box = ttk.Frame(metrics, style="Card.TFrame")
        fail_box.grid(row=0, column=3, sticky=tk.W, padx=12)
        ttk.Label(fail_box, text="异常计数", style="StatusCaption.TLabel").pack(anchor=tk.W)
        self.fail_count_label = ttk.Label(fail_box, text="失败: 0", style="Failure.TLabel")
        self.fail_count_label.pack(anchor=tk.W, pady=(5, 0))
        engine_row = ttk.Frame(status_card, style="Card.TFrame")
        engine_row.pack(fill=tk.X, pady=(2, 0))
        ttk.Label(engine_row, text="PwrTest 引擎", style="CardHint.TLabel").pack(side=tk.LEFT, padx=(0, 10))
        self.pwrtest_indicator = ttk.Label(engine_row, textvariable=self._pwrtest_status_var,
                                           style="CardHint.TLabel", foreground=self.colors["success"])
        self.pwrtest_indicator.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(engine_row, text="重新检测", style="Link.TButton",
                   command=self._detect_pwrtest).pack(side=tk.RIGHT)

        # 测试配置与时序参数同排，避免窗口纵向过高
        config_row = ttk.Frame(main)
        config_row.pack(fill=tk.X, pady=(0, 10))

        # 测试模式与目标
        mode_card = card(config_row, "测试配置", "单阶段模式填 0 表示无限循环；完整循环填 0 表示跳过对应阶段")
        mode_card.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 10))
        mode_row = ttk.Frame(mode_card, style="Card.TFrame")
        mode_row.pack(fill=tk.X, pady=(4, 2))
        for text, value in (("仅 S3", "s3"), ("仅 S4", "s4"),
                            ("仅 Reboot", "reboot"), ("完整循环  S3 → S4 → Reboot", "full")):
            ttk.Radiobutton(mode_row, text=text, variable=self.mode_var, value=value,
                            command=self.on_mode_change).pack(side=tk.LEFT, padx=(0, 10))
        target_row = ttk.Frame(mode_card, style="Card.TFrame")
        target_row.pack(fill=tk.X)
        for col, (label, default) in enumerate((("S3 目标", "1000"), ("S4 目标", "1000"),
                                                ("Reboot 目标", "1000"))):
            box = ttk.Frame(target_row, style="Card.TFrame")
            box.grid(row=0, column=col, sticky=tk.W, padx=(0, 24))
            ttk.Label(box, text=label, style="CardHint.TLabel").pack(anchor=tk.W)
            entry = ttk.Entry(box, width=10, justify=tk.CENTER)
            entry.insert(0, default)
            entry.pack(anchor=tk.W, pady=(3, 0))
            if col == 0:
                self.target_s3_entry = entry
            elif col == 1:
                self.target_s4_entry = entry
            else:
                self.target_reboot_entry = entry

        # 时序参数
        self.params_frame = card(config_row, "时序参数", "单位均为秒；Reboot 倒计时期间可暂停或继续")
        self.params_frame.pack(side=tk.LEFT, fill=tk.BOTH)
        param_row = ttk.Frame(self.params_frame, style="Card.TFrame")
        param_row.pack(fill=tk.X, pady=(6, 0))
        param_items = (
            ("进入前等待", "pre_wait_entry"),
            ("唤醒后恢复", "post_wait_entry"),
            ("定时唤醒", "timer_entry"),
            ("重启倒计时", "reboot_countdown_entry"),
            ("开机后等待", "post_boot_wait_entry"),
        )
        for col, (label, attr) in enumerate(param_items):
            box = ttk.Frame(param_row, style="Card.TFrame")
            box.grid(row=0, column=col, sticky=tk.W, padx=(0, 14))
            ttk.Label(box, text=label, style="CardHint.TLabel").pack(anchor=tk.W)
            entry = ttk.Entry(box, width=7, justify=tk.CENTER)
            entry.insert(0, str(MIN_PWRTEST_SLEEP_SECONDS) if attr == "timer_entry" else "15")
            entry.pack(anchor=tk.W, pady=(3, 0))
            setattr(self, attr, entry)

        # 设备与日志左右分栏
        body = ttk.PanedWindow(main, orient=tk.HORIZONTAL)
        body.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        self._device_frame = card(body, "设备监控", "每行一个友好名称，须与设备管理器保持一致")
        log_card = card(body, "运行日志", "测试进度、阶段切换与异常会实时显示在这里")
        body.add(self._device_frame, weight=3)
        body.add(log_card, weight=2)
        self.device_text = scrolledtext.ScrolledText(
            self._device_frame, height=3, wrap=tk.WORD,
            bg="#F8FAFC", fg=self.colors["text"], insertbackground=self.colors["text"],
            selectbackground="#BFDBFE", relief=tk.SOLID, borderwidth=1,
            highlightthickness=1, highlightbackground=self.colors["border"],
            font=("Consolas", 10))
        self.device_text.pack(fill=tk.BOTH, expand=True, pady=(10, 8))
        device_buttons = ttk.Frame(self._device_frame, style="Card.TFrame")
        device_buttons.pack(fill=tk.X)
        self.import_btn = ttk.Button(device_buttons, text="导入设备", style="Secondary.TButton",
                                     command=self.import_devices)
        self.import_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.save_btn = ttk.Button(device_buttons, text="保存列表", style="Secondary.TButton",
                                   command=self.on_save_devices)
        self.save_btn.pack(side=tk.LEFT, padx=6)
        self.load_btn = ttk.Button(device_buttons, text="加载列表", style="Secondary.TButton",
                                   command=self.on_load_devices)
        self.load_btn.pack(side=tk.LEFT, padx=6)
        self.txt_status = scrolledtext.ScrolledText(
            log_card, height=4, wrap=tk.WORD, state=tk.DISABLED,
            bg=self.colors["navy"], fg="#CBD5E1", insertbackground="#FFFFFF",
            selectbackground="#1D4ED8", relief=tk.FLAT, borderwidth=0,
            font=("Consolas", 10))
        self.txt_status.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
        self.txt_status.tag_configure("error", foreground="#FCA5A5")

        # 高级选项
        self.adv_frame = ttk.Frame(main, style="Card.TFrame", padding=(12, 5))
        self.adv_frame.pack(fill=tk.X, pady=(0, 10))
        self._adv_visible = False
        self._adv_head = ttk.Frame(self.adv_frame, style="Card.TFrame")
        self._adv_head.pack(fill=tk.X)
        self._adv_toggle_btn = ttk.Button(self._adv_head, text="▶ 展开", style="Link.TButton",
                                          command=self.toggle_adv, width=8)
        self._adv_toggle_btn.pack(side=tk.LEFT)
        ttk.Label(self._adv_head, text="高级选项：快照、设备丢失、状态变化与黄感处理",
                  style="CardHint.TLabel").pack(side=tk.LEFT, padx=8)
        self._adv_inner = ttk.Frame(self.adv_frame, style="Card.TFrame")
        ttk.Checkbutton(self._adv_inner, text="启用全设备快照对比",
                        variable=self.enable_snapshot).grid(row=0, column=0, sticky=tk.W, padx=6)
        ttk.Checkbutton(self._adv_inner, text="设备丢失判失败",
                        variable=self.loss_as_fail).grid(row=0, column=1, sticky=tk.W, padx=6)
        ttk.Checkbutton(self._adv_inner, text="忽略状态变化异常",
                        variable=self.ignore_status_change).grid(row=0, column=2, sticky=tk.W, padx=6)
        ttk.Checkbutton(self._adv_inner, text="记录新增设备",
                        variable=self.log_new_device).grid(row=1, column=0, sticky=tk.W, padx=6)
        ttk.Checkbutton(self._adv_inner, text="忽略黄感（其他异常设备不计失败，日志仍记录）",
                        variable=self.ignore_yellow_var).grid(row=1, column=1, columnspan=2, sticky=tk.W, padx=6)

        # 底部操作栏
        controls = ttk.Frame(main, style="Card.TFrame", padding=8)
        controls.pack(fill=tk.X)
        self.start_btn = ttk.Button(controls, text="开始测试", style="Primary.TButton", command=self.on_start)
        self.start_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.pause_btn = ttk.Button(controls, text="暂停", style="Secondary.TButton",
                                    command=self.on_pause, state=tk.DISABLED)
        self.pause_btn.pack(side=tk.LEFT, padx=8)
        self.resume_btn = ttk.Button(controls, text="继续", style="Secondary.TButton",
                                     command=self.on_resume, state=tk.DISABLED)
        self.resume_btn.pack(side=tk.LEFT, padx=8)
        self.stop_btn = ttk.Button(controls, text="停止测试", style="Danger.TButton",
                                   command=self.on_stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=8)
        ttk.Button(controls, text="打开日志目录", style="Secondary.TButton",
                   command=self.on_open_log_dir).pack(side=tk.LEFT, padx=8)
        ttk.Button(controls, text="添加自启动", style="Link.TButton",
                   command=self.on_add_startup).pack(side=tk.RIGHT, padx=4)
        ttk.Button(controls, text="移除自启动", style="Link.TButton",
                   command=self.on_remove_startup).pack(side=tk.RIGHT, padx=4)
        ttk.Label(controls, textvariable=self.startup_var, style="CardHint.TLabel").pack(side=tk.RIGHT, padx=8)

        self.on_mode_change()

    def _build_ui_compact(self):
        """800×600 等低分辨率布局：单栏滚动，底部操作固定。"""
        header = tk.Frame(self.root, bg=self.colors["navy"], height=52)
        header.pack(side=tk.TOP, fill=tk.X)
        header.pack_propagate(False)
        tk.Label(header, text="统一压力测试控制台", bg=self.colors["navy"], fg="#FFFFFF",
                 font=("Microsoft YaHei UI", 14, "bold")).pack(side=tk.LEFT, padx=14, pady=13)
        tk.Label(header, text=VERSION, bg="#1E3A8A", fg="#DBEAFE",
                 font=("Microsoft YaHei UI", 9, "bold"), padx=9, pady=4).pack(side=tk.RIGHT, padx=12)

        # 底部先布局，确保滚动区无论如何都不会遮挡操作按钮。
        controls = ttk.Frame(self.root, style="Card.TFrame", padding=8)
        controls.pack(side=tk.BOTTOM, fill=tk.X)
        control_row = ttk.Frame(controls, style="Card.TFrame")
        control_row.pack(fill=tk.X)
        self.start_btn = ttk.Button(control_row, text="开始测试", style="Primary.TButton", command=self.on_start)
        self.start_btn.pack(side=tk.LEFT, padx=(0, 5))
        self.pause_btn = ttk.Button(control_row, text="暂停", style="Secondary.TButton",
                                    command=self.on_pause, state=tk.DISABLED)
        self.pause_btn.pack(side=tk.LEFT, padx=5)
        self.resume_btn = ttk.Button(control_row, text="继续", style="Secondary.TButton",
                                     command=self.on_resume, state=tk.DISABLED)
        self.resume_btn.pack(side=tk.LEFT, padx=5)
        self.stop_btn = ttk.Button(control_row, text="停止测试", style="Danger.TButton",
                                   command=self.on_stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=5)
        ttk.Button(control_row, text="日志目录", style="Secondary.TButton",
                   command=self.on_open_log_dir).pack(side=tk.RIGHT, padx=5)
        startup_row = ttk.Frame(controls, style="Card.TFrame")
        startup_row.pack(fill=tk.X, pady=(5, 0))
        ttk.Label(startup_row, text="自启动:", style="CardHint.TLabel").pack(side=tk.LEFT)
        ttk.Label(startup_row, textvariable=self.startup_var, style="CardHint.TLabel").pack(side=tk.LEFT, padx=5)
        ttk.Button(startup_row, text="添加", style="Link.TButton",
                   command=self.on_add_startup).pack(side=tk.RIGHT, padx=3)
        ttk.Button(startup_row, text="移除", style="Link.TButton",
                   command=self.on_remove_startup).pack(side=tk.RIGHT, padx=3)

        scroll_host = ttk.Frame(self.root)
        scroll_host.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self._compact_canvas = tk.Canvas(scroll_host, bg=self.colors["bg"], highlightthickness=0)
        scrollbar = ttk.Scrollbar(scroll_host, orient=tk.VERTICAL, command=self._compact_canvas.yview)
        self._compact_canvas.configure(yscrollcommand=scrollbar.set)
        self._compact_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        content = ttk.Frame(self._compact_canvas, padding=(8, 8))
        self._compact_content = content
        self._compact_window = self._compact_canvas.create_window(
            (0, 0), window=content, anchor=tk.NW)
        content.bind("<Configure>", self._on_compact_content_configure)
        self._compact_canvas.bind("<Configure>", self._on_compact_canvas_configure)
        self.root.bind_all("<MouseWheel>", self._on_compact_mousewheel)

        def card(parent, title, hint=""):
            frame = ttk.Frame(parent, style="Card.TFrame", padding=10)
            ttk.Label(frame, text=title, style="CardTitle.TLabel").pack(anchor=tk.W)
            if hint:
                ttk.Label(frame, text=hint, style="CardHint.TLabel").pack(anchor=tk.W, pady=(2, 0))
            return frame

        # 状态总览（2×2，避免横向超出）
        status_card = card(content, "运行总览")
        status_card.pack(fill=tk.X, pady=(0, 8))
        metrics = ttk.Frame(status_card, style="Card.TFrame")
        metrics.pack(fill=tk.X, pady=(5, 3))
        metrics.columnconfigure(0, weight=1, uniform="compact_metrics")
        metrics.columnconfigure(1, weight=1, uniform="compact_metrics")
        status_box = ttk.Frame(metrics, style="Card.TFrame")
        status_box.grid(row=0, column=0, sticky=tk.W, padx=4, pady=3)
        ttk.Label(status_box, text="当前状态", style="StatusCaption.TLabel").pack(anchor=tk.W)
        self.status_label = ttk.Label(status_box, text="未开始", style="StatusValue.TLabel")
        self.status_label.pack(anchor=tk.W)
        progress_box = ttk.Frame(metrics, style="Card.TFrame")
        progress_box.grid(row=0, column=1, sticky=tk.W, padx=4, pady=3)
        ttk.Label(progress_box, text="阶段 / 进度", style="StatusCaption.TLabel").pack(anchor=tk.W)
        self.progress_label = ttk.Label(progress_box, text="0 / 0", style="Progress.TLabel")
        self.progress_label.pack(anchor=tk.W)
        countdown_box = ttk.Frame(metrics, style="Card.TFrame")
        countdown_box.grid(row=1, column=0, sticky=tk.W, padx=4, pady=3)
        ttk.Label(countdown_box, text="倒计时", style="StatusCaption.TLabel").pack(anchor=tk.W)
        self.countdown_label = ttk.Label(countdown_box, text="—", style="Countdown.TLabel")
        self.countdown_label.pack(anchor=tk.W)
        fail_box = ttk.Frame(metrics, style="Card.TFrame")
        fail_box.grid(row=1, column=1, sticky=tk.W, padx=4, pady=3)
        ttk.Label(fail_box, text="异常计数", style="StatusCaption.TLabel").pack(anchor=tk.W)
        self.fail_count_label = ttk.Label(fail_box, text="失败: 0", style="Failure.TLabel")
        self.fail_count_label.pack(anchor=tk.W)
        engine_row = ttk.Frame(status_card, style="Card.TFrame")
        engine_row.pack(fill=tk.X, pady=(2, 0))
        ttk.Label(engine_row, text="PwrTest", style="CardHint.TLabel").pack(side=tk.LEFT, padx=(0, 8))
        self.pwrtest_indicator = ttk.Label(engine_row, textvariable=self._pwrtest_status_var,
                                           style="CardHint.TLabel", foreground=self.colors["success"])
        self.pwrtest_indicator.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(engine_row, text="重新检测", style="Link.TButton",
                   command=self._detect_pwrtest).pack(side=tk.RIGHT)

        # 测试配置
        mode_card = card(content, "测试配置", "选择模式并设置次数，0 表示跳过")
        mode_card.pack(fill=tk.X, pady=(0, 8))
        mode_grid = ttk.Frame(mode_card, style="Card.TFrame")
        mode_grid.pack(fill=tk.X, pady=(6, 4))
        for index, (text, value) in enumerate((("仅 S3", "s3"), ("仅 S4", "s4"),
                                               ("仅 Reboot", "reboot"), ("完整循环", "full"))):
            ttk.Radiobutton(mode_grid, text=text, variable=self.mode_var, value=value,
                            command=self.on_mode_change).grid(
                row=index // 2, column=index % 2, sticky=tk.W, padx=4)
        target_row = ttk.Frame(mode_card, style="Card.TFrame")
        target_row.pack(fill=tk.X)
        for col, (label, default) in enumerate((("S3 目标", "1000"), ("S4 目标", "1000"),
                                                ("Reboot 目标", "1000"))):
            box = ttk.Frame(target_row, style="Card.TFrame")
            box.grid(row=0, column=col, sticky=tk.W, padx=(0, 14))
            ttk.Label(box, text=label, style="CardHint.TLabel").pack(anchor=tk.W)
            entry = ttk.Entry(box, width=9, justify=tk.CENTER)
            entry.insert(0, default)
            entry.pack(anchor=tk.W, pady=(2, 0))
            if col == 0:
                self.target_s3_entry = entry
            elif col == 1:
                self.target_s4_entry = entry
            else:
                self.target_reboot_entry = entry

        # 时序参数（2×2）
        self.params_frame = card(content, "时序参数", "单位均为秒")
        self.params_frame.pack(fill=tk.X, pady=(0, 8))
        param_grid = ttk.Frame(self.params_frame, style="Card.TFrame")
        param_grid.pack(fill=tk.X, pady=(5, 0))
        for index, (label, attr) in enumerate((("进入前等待", "pre_wait_entry"),
                                               ("唤醒后恢复", "post_wait_entry"),
                                               ("定时唤醒", "timer_entry"),
                                               ("重启倒计时", "reboot_countdown_entry"),
                                               ("开机后等待", "post_boot_wait_entry"))):
            box = ttk.Frame(param_grid, style="Card.TFrame")
            box.grid(row=index // 2, column=index % 2, sticky=tk.W, padx=4, pady=2)
            ttk.Label(box, text=label, style="CardHint.TLabel").pack(side=tk.LEFT, padx=(0, 5))
            entry = ttk.Entry(box, width=7, justify=tk.CENTER)
            entry.insert(0, str(MIN_PWRTEST_SLEEP_SECONDS) if attr == "timer_entry" else "15")
            entry.pack(side=tk.LEFT)
            setattr(self, attr, entry)

        # 设备、日志、高级选项全部纵向排列，可滚动访问。
        self._device_frame = card(content, "设备监控", "每行一个设备友好名称")
        self._device_frame.pack(fill=tk.X, pady=(0, 8))
        self.device_text = scrolledtext.ScrolledText(
            self._device_frame, height=6, wrap=tk.WORD,
            bg="#F8FAFC", fg=self.colors["text"], insertbackground=self.colors["text"],
            selectbackground="#BFDBFE", relief=tk.SOLID, borderwidth=1,
            highlightthickness=1, highlightbackground=self.colors["border"],
            font=("Consolas", 10))
        self.device_text.pack(fill=tk.X, pady=(7, 6))
        device_buttons = ttk.Frame(self._device_frame, style="Card.TFrame")
        device_buttons.pack(fill=tk.X)
        self.import_btn = ttk.Button(device_buttons, text="导入设备", style="Secondary.TButton",
                                     command=self.import_devices)
        self.import_btn.pack(side=tk.LEFT, padx=(0, 5))
        self.save_btn = ttk.Button(device_buttons, text="保存列表", style="Secondary.TButton",
                                   command=self.on_save_devices)
        self.save_btn.pack(side=tk.LEFT, padx=5)
        self.load_btn = ttk.Button(device_buttons, text="加载列表", style="Secondary.TButton",
                                   command=self.on_load_devices)
        self.load_btn.pack(side=tk.LEFT, padx=5)

        log_card = card(content, "运行日志", "实时显示测试进度与异常")
        log_card.pack(fill=tk.X, pady=(0, 8))
        self.txt_status = scrolledtext.ScrolledText(
            log_card, height=6, wrap=tk.WORD, state=tk.DISABLED,
            bg=self.colors["navy"], fg="#CBD5E1", insertbackground="#FFFFFF",
            selectbackground="#1D4ED8", relief=tk.FLAT, borderwidth=0,
            font=("Consolas", 10))
        self.txt_status.pack(fill=tk.X, pady=(7, 0))
        self.txt_status.tag_configure("error", foreground="#FCA5A5")

        self.adv_frame = ttk.Frame(content, style="Card.TFrame", padding=8)
        self.adv_frame.pack(fill=tk.X, pady=(0, 8))
        self._adv_visible = False
        self._adv_head = ttk.Frame(self.adv_frame, style="Card.TFrame")
        self._adv_head.pack(fill=tk.X)
        self._adv_toggle_btn = ttk.Button(self._adv_head, text="▶ 展开", style="Link.TButton",
                                          command=self.toggle_adv, width=8)
        self._adv_toggle_btn.pack(side=tk.LEFT)
        ttk.Label(self._adv_head, text="高级选项", style="CardHint.TLabel").pack(side=tk.LEFT, padx=6)
        self._adv_inner = ttk.Frame(self.adv_frame, style="Card.TFrame")
        ttk.Checkbutton(self._adv_inner, text="启用全设备快照对比",
                        variable=self.enable_snapshot).grid(row=0, column=0, sticky=tk.W, padx=4)
        ttk.Checkbutton(self._adv_inner, text="设备丢失判失败",
                        variable=self.loss_as_fail).grid(row=0, column=1, sticky=tk.W, padx=4)
        ttk.Checkbutton(self._adv_inner, text="忽略状态变化异常",
                        variable=self.ignore_status_change).grid(row=1, column=0, sticky=tk.W, padx=4)
        ttk.Checkbutton(self._adv_inner, text="记录新增设备",
                        variable=self.log_new_device).grid(row=1, column=1, sticky=tk.W, padx=4)
        ttk.Checkbutton(self._adv_inner, text="忽略黄感（日志仍记录）",
                        variable=self.ignore_yellow_var).grid(row=2, column=0, columnspan=2, sticky=tk.W, padx=4)
        self.on_mode_change()
        self.root.after_idle(self._on_compact_content_configure)

    def _on_compact_content_configure(self, event=None):
        if getattr(self, "_compact_canvas", None):
            self._compact_canvas.configure(scrollregion=self._compact_canvas.bbox("all"))

    def _on_compact_canvas_configure(self, event):
        self._compact_canvas.itemconfigure(self._compact_window, width=event.width)

    def _on_compact_mousewheel(self, event):
        if not self._compact_ui or self._destroying:
            return
        self._compact_canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def toggle_adv(self):
        """折叠/展开高级选项，并优先保留底部操作栏的可见空间。"""
        self._adv_visible = not self._adv_visible
        if self._adv_visible:
            if not self._compact_ui:
                self.device_text.configure(height=1)
                self.txt_status.configure(height=2)
            self._adv_inner.pack(fill=tk.X, pady=(3, 0))
            self._adv_toggle_btn.config(text="▼ 折叠")
        else:
            self._adv_inner.pack_forget()
            if not self._compact_ui:
                self.device_text.configure(height=3)
                self.txt_status.configure(height=4)
            self._adv_toggle_btn.config(text="▶ 展开")
        if self._compact_ui:
            self.root.after_idle(self._on_compact_content_configure)
        else:
            self.root.after_idle(self._fit_window_after_toggle)

    def _fit_window_after_toggle(self):
        if self._destroying:
            return
        self.root.update_idletasks()
        required = self.root.winfo_reqheight()
        current = self.root.winfo_height()
        if required > current:
            max_height = max(700, self.root.winfo_screenheight() - 60)
            target = min(required, max_height)
            if target > current:
                self.root.geometry(f"{self.root.winfo_width()}x{target}")

    def on_mode_change(self):
        """根据模式启用/禁用对应参数输入框与目标输入框。"""
        mode = self.mode_var.get()
        has_s3s4 = mode in ("s3", "s4", "s3s4", "full")
        has_reboot = mode in ("reboot", "full")

        # S3/S4 参数输入框
        s3s4_state = tk.NORMAL if has_s3s4 else tk.DISABLED
        self.pre_wait_entry.config(state=s3s4_state)
        self.post_wait_entry.config(state=s3s4_state)
        self.timer_entry.config(state=s3s4_state)
        # Reboot 参数输入框
        reboot_state = tk.NORMAL if has_reboot else tk.DISABLED
        self.reboot_countdown_entry.config(state=reboot_state)
        self.post_boot_wait_entry.config(state=reboot_state)

        # 目标输入框可用性
        self.target_s3_entry.config(state=tk.NORMAL if mode in ("s3", "s3s4", "full") else tk.DISABLED)
        self.target_s4_entry.config(state=tk.NORMAL if mode in ("s4", "s3s4", "full") else tk.DISABLED)
        self.target_reboot_entry.config(state=tk.NORMAL if mode in ("reboot", "full") else tk.DISABLED)

    def _manual_start_hint(self):
        return "程序手动启动，请选择模式并点击「开始测试」。"

    def _visible_phases(self):
        return ALL_PHASES

    def _detect_sleep_cap_async(self):
        def _worker():
            s3_ok, s4_ok, _ = check_system_sleep_capability()
            text = f"S3: {'支持' if s3_ok else '不支持'}  |  S4: {'支持' if s4_ok else '未启用/不支持'}"
            self.safe_after(lambda: self._sleep_cap_var.set(text))
        threading.Thread(target=_worker, daemon=True).start()

    # ------------------------------------------------------------------
    # 辅助: 日志/状态输出
    # ------------------------------------------------------------------
    def _log_status(self, msg, error=False):
        def _update():
            if self._destroying:
                return
            now = datetime.datetime.now().strftime("%H:%M:%S")
            line = f"[{now}] {msg}"
            self.txt_status.config(state=tk.NORMAL)
            self.txt_status.insert(tk.END, line + "\n")
            if error:
                try:
                    # end-1l linestart = 刚插入那行的行首; end-1c = 末尾换行前(该行行尾)
                    self.txt_status.tag_add("error", "end-1l linestart", "end-1c")
                except tk.TclError:
                    pass
            self.txt_status.see(tk.END)
            self.txt_status.config(state=tk.DISABLED)
        try:
            self.root.after(0, _update)
        except tk.TclError:
            pass

    def safe_after(self, func):
        try:
            if self.root.winfo_exists():
                self.root.after(0, func)
        except tk.TclError:
            pass

    def _detect_pwrtest(self):
        path = find_pwrtest()
        if path:
            self._pwrtest_path = path
            self._pwrtest_status_var.set("✓ 已就绪")
            self.pwrtest_indicator.config(foreground="green")
        else:
            self._pwrtest_path = None
            self._pwrtest_status_var.set("✗ 未找到 — 请将 pwrtest.exe 放入 tools/ 目录")
            self.pwrtest_indicator.config(foreground="red")

    def _detect_pwrtest_async(self):
        self._detect_pwrtest()

    # ------------------------------------------------------------------
    # 设备列表
    # ------------------------------------------------------------------
    def _load_default_device_list(self):
        if DEVICE_LIST_FILE.exists():
            current = self.device_text.get(1.0, tk.END).strip()
            if not current:
                try:
                    content = DEVICE_LIST_FILE.read_text(encoding='utf-8').strip()
                    if content:
                        self.device_text.insert(tk.END, content)
                except Exception:
                    pass

    def _get_device_list(self):
        text = self.device_text.get("1.0", tk.END)
        return [line.strip() for line in text.splitlines() if line.strip()]

    def on_save_devices(self):
        devices = self._get_device_list()
        if save_device_list(devices):
            self._log_status(f"设备列表已保存，共 {len(devices)} 个。")
        else:
            self._log_status("设备列表保存失败，请检查目录权限。", error=True)

    def on_load_devices(self):
        path = filedialog.askopenfilename(filetypes=[("Text", "*.txt")])
        if path:
            try:
                self.device_text.delete(1.0, tk.END)
                self.device_text.insert(tk.END, Path(path).read_text(encoding='utf-8'))
                self._log_status(f"已加载设备列表: {path}")
            except Exception as e:
                self._log_status(f"加载设备列表失败: {e}", error=True)

    def import_devices(self):
        if self._importing:
            self._log_status("正在获取设备列表，请勿重复点击")
            return
        self._importing = True
        self._log_status("正在获取设备列表，请稍候...")

        def _fetch():
            try:
                names = get_all_device_names()
                self.safe_after(lambda: self._show_device_selector(names))
            except Exception as e:
                self.safe_after(lambda: self._log_status(f"获取设备列表失败: {e}", error=True))
                self.safe_after(self._import_done)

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
        listbox = tk.Listbox(list_frame, selectmode=tk.MULTIPLE, yscrollcommand=scrollbar.set)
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

        btn_frame = ttk.Frame(select_win)
        btn_frame.pack(pady=10)

        def on_confirm():
            for i in listbox.curselection():
                selected_names.add(listbox.get(i))
            if not selected_names:
                messagebox.showwarning("警告", "未选择任何设备", parent=select_win)
                return
            current_text = self.device_text.get(1.0, tk.END).strip()
            existing = {line.strip().lower() for line in current_text.splitlines() if line.strip()}
            to_add = [n for n in selected_names if n.lower() not in existing]
            if to_add:
                if current_text:
                    self.device_text.insert(tk.END, "\n" + "\n".join(to_add))
                else:
                    self.device_text.insert(tk.END, "\n".join(to_add))
                self.on_save_devices()
                self._log_status(f"已添加 {len(to_add)} 个设备并保存")
            else:
                messagebox.showinfo("提示", "所选设备已全部在列表中", parent=select_win)
            self._import_done()
            select_win.destroy()

        def on_cancel():
            self._import_done()
            select_win.destroy()

        ttk.Button(btn_frame, text="确定", command=on_confirm).pack(side=tk.LEFT, padx=10)
        ttk.Button(btn_frame, text="取消", command=on_cancel).pack(side=tk.LEFT, padx=10)
        select_win.protocol("WM_DELETE_WINDOW", on_cancel)

    # ------------------------------------------------------------------
    # 汇总块生成
    # ------------------------------------------------------------------
    def _build_summary_text(self, finished=False, aborted=False):
        """生成实时汇总块文本。finished=True 表示测试真正跑完"""
        st = self.state
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        active_phases = st.get("phases", [])
        total_done = sum(st["phase_counts"].get(p, 0) for p in active_phases)
        total_target = sum(st["phase_targets"].get(p, 0) for p in active_phases)
        total_fail = sum(st["phase_failed"].get(p, 0) for p in active_phases)

        if finished:
            if st.get("all_ok_so_far", True):
                result_line = "最终结果: ✅ 通过（所有检查均正常）"
            else:
                result_line = "最终结果: ❌ 失败（出现过设备异常）"
            status_word = "测试完成"
        elif aborted:
            if st.get("all_ok_so_far", True):
                result_line = "最终结果: ⊘ 已中止（用户中途停止，未出异常但未跑完）"
            else:
                result_line = "最终结果: ❌ 失败（用户停止前已出现过设备异常）"
            status_word = "测试中止"
        else:
            if st.get("all_ok_so_far", True):
                result_line = "最终结果: ⏳ 进行中（暂无异常）"
            else:
                result_line = "最终结果: ❌ 已出现异常（测试仍在进行）"
            status_word = "测试进行中"

        lines = []
        lines.append("============================================================")
        lines.append("========== 测试结果 ==========")
        lines.append(result_line)
        if finished or aborted:
            lines.append(f"结束时间: {now}")
        else:
            lines.append(f"更新时间: {now}（测试进行中）")
        lines.append(f"总共完成次数: {total_done}" + (f" / {total_target}" if total_target > 0 else " / ∞"))
        lines.append(f"异常次数: {total_fail} / {total_done}")
        if total_done > 0:
            lines.append(f"异常率: {total_fail / total_done * 100:.1f}%")
        else:
            lines.append("异常率: N/A")
        lines.append(f"状态: {status_word}")
        lines.append("各阶段完成情况:")
        visible_phases = self._visible_phases()
        for ph in visible_phases:
            if ph not in active_phases:
                lines.append(f"  - {ph}: 未选择（跳过）")
                continue
            done = st["phase_counts"].get(ph, 0)
            tgt = st["phase_targets"].get(ph, 0)
            fail = st["phase_failed"].get(ph, 0)
            tgt_str = str(tgt) if tgt > 0 else "∞"
            cur = st.get("current_phase")
            phase_status = " 进行中" if (not finished and not aborted and cur == ph) else ""
            lines.append(f"  - {ph}: {done}/{tgt_str} 完成 (异常 {fail} 次){phase_status}")
        # 异常详情
        any_detail = False
        for ph in visible_phases:
            details = st["fail_details"].get(ph, [])
            for d in details:
                lines.append(f"  - {ph}: 第{d.get('cycle')}次 - {d.get('desc')}")
                any_detail = True
        if not any_detail:
            lines.append("  （无异常记录）")
        dev_stats = st.get("device_fail_stats") or {}
        if dev_stats:
            lines.append("异常设备累计统计（按唯一标识）:")
            for item in sorted(dev_stats.values(), key=lambda x: (-x.get("count", 0), x.get("label", ""))):
                cyc_list = item.get("cycles") or []
                cyc_preview = ", ".join(cyc_list[:15]) + (f" ...等共{len(cyc_list)}次" if len(cyc_list) > 15 else "")
                lines.append(f"  - {item.get('label', '未知设备')}: 异常 {item.get('count', 0)} 次 ({cyc_preview})")
        lines.append("============================================================")
        return "\n".join(lines)

    def _update_live_summary(self, finished=False, aborted=False):
        """更新日志顶部实时汇总块并返回是否成功。"""
        if not self.log_file:
            return False
        try:
            summary = self._build_summary_text(finished=finished, aborted=aborted)
            return rewrite_live_summary(self.log_file, summary)
        except Exception as e:
            print(f"[ERROR] 更新汇总失败: {e}")
            return False

    # ------------------------------------------------------------------
    # 阶段顺序与目标解析
    # ------------------------------------------------------------------
    def _resolve_phases_and_targets(self, mode):
        """解析阶段与目标；单阶段模式填 0 表示无限循环，混合模式填 0 表示跳过。"""
        try:
            t_s3 = int(self.target_s3_entry.get().strip()) if mode in ("s3", "s3s4", "full") else 0
            t_s4 = int(self.target_s4_entry.get().strip()) if mode in ("s4", "s3s4", "full") else 0
            t_rb = int(self.target_reboot_entry.get().strip()) if mode in ("reboot", "full") else 0
        except ValueError:
            return None, None
        if min(t_s3, t_s4, t_rb) < 0:
            return None, None

        targets = {PHASE_S3: t_s3, PHASE_S4: t_s4, PHASE_REBOOT: t_rb}
        if mode == "s3":
            return [PHASE_S3], targets
        if mode == "s4":
            return [PHASE_S4], targets
        if mode == "reboot":
            return [PHASE_REBOOT], targets
        if mode == "s3s4":
            phases = [PHASE_S3, PHASE_S4]
            return [p for p in phases if targets[p] > 0], targets
        phases = [PHASE_S3, PHASE_S4, PHASE_REBOOT]
        return [p for p in phases if targets[p] > 0], targets

    def _collect_params(self, phases):
        """只校验当前阶段使用的参数，避免禁用输入框阻止启动。"""
        has_s3s4 = any(p in (PHASE_S3, PHASE_S4) for p in phases)
        has_reboot = PHASE_REBOOT in phases
        try:
            pre_wait = int(self.pre_wait_entry.get().strip()) if has_s3s4 else 15
            post_wait = int(self.post_wait_entry.get().strip()) if has_s3s4 else 15
            timer_sec = int(self.timer_entry.get().strip()) if has_s3s4 else 30
            rb_cd = int(self.reboot_countdown_entry.get().strip()) if has_reboot else 15
            post_boot_wait = int(self.post_boot_wait_entry.get().strip()) if has_reboot else 15
        except ValueError:
            return None
        used_values = []
        if has_s3s4:
            used_values.extend([pre_wait, post_wait, timer_sec])
        if has_reboot:
            used_values.append(rb_cd)
        if any(v <= 0 for v in used_values) or (has_reboot and post_boot_wait < 0):
            return None
        return {
            "pre_sleep_wait": pre_wait,
            "post_wake_wait": post_wait,
            "wake_mode": "timer",
            "wake_timer_sec": timer_sec,
            "reboot_countdown": rb_cd,
            "post_boot_wait": post_boot_wait,
            "enable_snapshot": self.enable_snapshot.get(),
            "loss_as_fail": self.loss_as_fail.get(),
            "ignore_status_change": self.ignore_status_change.get(),
            "log_new_device": self.log_new_device.get(),
            "ignore_yellow": self.ignore_yellow_var.get(),
        }

    # ------------------------------------------------------------------
    # 自动启动 (--auto)
    # ------------------------------------------------------------------
    def auto_start(self):
        st = self.state
        if not st.get("test_active", False):
            if remove_from_startup():
                self.startup_var.set("未添加")
            if st.get("stop_reason") == "reboot_cancel_failed":
                self._log_status("上次延迟重启取消失败，请核对系统是否已重启及日志。", error=True)
                messagebox.showwarning(
                    "上次重启取消失败",
                    "上次测试未能取消已发出的重启。请确认当前系统状态，开始新测试前还需再次确认。")
            elif st.get("stop_reason") == "legacy_state":
                self._log_status("旧版未完成进度不能安全续跑，请开始新测试。", error=True)
                messagebox.showwarning(
                    "旧版测试进度已停用",
                    "v1.0 的 Reboot 计数方式与当前版本不兼容，旧进度不会自动续跑。请开始新测试。")
            else:
                self._log_status("无未完成测试，已清理残留自启动，等待手动开始。")
            return
        if st.get("paused_by_user", False):
            self._log_status("上次测试处于暂停状态，等待用户确认恢复。")
            self._offer_resume()
            return
        self.log_file = st.get("log_file")
        self._log_status(f"开机自启动模式，自动恢复测试（当前阶段: {st.get('current_phase')}）...")
        self._resume_from_state()

    def _offer_resume(self):
        if not self.state.get("test_active", False) or self.test_running:
            return
        if messagebox.askyesno("恢复未完成测试", "检测到未完成的测试，是否从上次进度继续？\n选择“否”可保留界面配置，之后开始新测试会清除旧进度。"):
            self._resume_from_state()
        else:
            self._log_status("未恢复旧测试；开始新测试前会再次确认是否清除旧进度。")

    def _begin_run_context(self):
        self._run_id += 1
        self._cancel_event = threading.Event()
        self.stop_requested = False
        self.paused = False
        self._finish_called = False
        self._reboot_command_sent = False
        self._stop_cancel_failed = False
        self._stopping = False
        return self._run_id

    def _is_cancelled(self, run_id):
        return (run_id != self._run_id or self._cancel_event.is_set() or self._destroying)

    def _resume_from_state(self):
        """从持久化状态恢复；Reboot pending 状态会先完成重启后验证。"""
        st = self.state
        cur = st.get("current_phase")
        if not st.get("test_active", False) or not cur:
            return
        if cur not in st.get("phases", []):
            messagebox.showerror("状态异常", f"状态文件中的阶段无效: {cur}")
            return
        if cur in (PHASE_S3, PHASE_S4) and not self._pwrtest_path:
            messagebox.showerror("PwrTest 未就绪", "恢复 S3/S4 测试前必须先检测到 PwrTest.exe。")
            return
        run_id = self._begin_run_context()
        self.log_file = st.get("log_file")
        self.test_running = True
        self._set_controls_running(True)
        st["paused_by_user"] = False
        if not save_state(st):
            self.test_running = False
            self._set_controls_running(False)
            messagebox.showerror("状态保存失败", "无法保存恢复状态，测试未启动。")
            return
        self._log_status(f"恢复 {cur} 阶段，当前已完成 {st['phase_counts'].get(cur, 0)} 次。")
        self._update_progress_label()
        if cur == PHASE_REBOOT:
            self._start_reboot_thread(run_id)
        else:
            self.test_thread = threading.Thread(
                target=self._run_s3s4_phase, args=(cur, run_id), daemon=True)
            self.test_thread.start()

    def _start_reboot_thread(self, run_id):
        if self._destroying or self._is_cancelled(run_id):
            return
        if self.test_thread and self.test_thread.is_alive():
            self._log_status("旧测试线程仍在退出，暂不能启动 Reboot。", error=True)
            return
        self.test_thread = threading.Thread(
            target=self._do_reboot_cycle, args=(run_id,), daemon=True)
        self.test_thread.start()

    # ------------------------------------------------------------------
    # 控制按钮
    # ------------------------------------------------------------------
    def _set_controls_running(self, running):
        """测试运行中锁定/解锁界面控件"""
        if running:
            self.start_btn.config(state=tk.DISABLED)
            self.stop_btn.config(state=tk.NORMAL)
            self.import_btn.config(state=tk.DISABLED)
            self.save_btn.config(state=tk.DISABLED)
            self.load_btn.config(state=tk.DISABLED)
            self.device_text.config(state=tk.DISABLED)
        else:
            self.start_btn.config(state=tk.NORMAL)
            self.stop_btn.config(state=tk.DISABLED)
            self.pause_btn.config(state=tk.DISABLED)
            self.resume_btn.config(state=tk.DISABLED)
            self.import_btn.config(state=tk.NORMAL)
            self.save_btn.config(state=tk.NORMAL)
            self.load_btn.config(state=tk.NORMAL)
            self.device_text.config(state=tk.NORMAL)

    def _update_progress_label(self):
        st = self.state
        cur = st.get("current_phase")
        if not cur:
            self.progress_label.config(text="0 / 0")
            return
        done = st["phase_counts"].get(cur, 0)
        tgt = st["phase_targets"].get(cur, 0)
        tgt_str = str(tgt) if tgt > 0 else "∞"
        self.progress_label.config(text=f"{cur}: {done} / {tgt_str}")
        total_fail = sum(st["phase_failed"].values())
        self.fail_count_label.config(text=f"失败次数: {total_fail}")

    def on_start(self):
        if (self.test_running or self._stopping or
                (self.test_thread and self.test_thread.is_alive())):
            self._log_status("旧测试线程尚未完全退出，请稍候再开始。")
            return
        if (self._stop_cancel_failed or
                self.state.get("stop_reason") == "reboot_cancel_failed"):
            if not messagebox.askyesno(
                    "确认重启取消失败已处理",
                    "上次重启取消失败。请确认已经执行 shutdown /a，或系统已经完成重启并检查设备。\n是否清除该错误状态并允许新测试？"):
                return
            self._stop_cancel_failed = False
            self.state["reboot_pending"] = False
            self.state["reboot_pending_cycle"] = 0
            self.state["reboot_previous_boot"] = None
            self.state["reboot_command_sent"] = False
            self.state["reboot_before_snapshot"] = None
            self.state["stop_reason"] = None
            if not save_state(self.state):
                messagebox.showerror("状态保存失败", "无法清除重启取消失败状态，请检查目录权限。")
                return
        if not is_admin():
            if messagebox.askyesno("权限不足", "执行睡眠/重启需要管理员权限。\n\n是否现在提权？"):
                run_as_admin()
            return
        if self.state.get("test_active", False):
            if not messagebox.askyesno("清除旧进度", "开始新测试会清除上次未完成的进度，是否继续？"):
                return

        mode = self.mode_var.get()
        phases, targets = self._resolve_phases_and_targets(mode)
        if phases is None:
            messagebox.showwarning("输入错误", "当前模式的目標次数必须为非负整数。")
            return
        if not phases:
            messagebox.showwarning("提示", "所有阶段目标都是 0，请至少给一个阶段设置大于 0 的目标次数。")
            return

        has_s3s4 = any(p in (PHASE_S3, PHASE_S4) for p in phases)
        if has_s3s4 and not self._pwrtest_path:
            messagebox.showerror(
                "PwrTest 未就绪",
                f"未找到 pwrtest.exe。\n\n请将其放置在:\n  {SCRIPT_DIR / 'tools'}\n\n"
                "PwrTest.exe 可从 Windows Driver Kit (WDK) 获取。")
            return
        if has_s3s4:
            s3_ok, s4_ok, pwr_detail = check_system_sleep_capability()
            if PHASE_S3 in phases and not s3_ok:
                messagebox.showerror("系统不支持 S3", f"当前系统不支持或未启用 S3 睡眠。\n\n{pwr_detail}")
                return
            if PHASE_S4 in phases and not s4_ok:
                messagebox.showerror("系统不支持 S4", f"当前系统不支持或未启用 S4 休眠。\n\n{pwr_detail}")
                return

        params = self._collect_params(phases)
        if params is None:
            messagebox.showwarning("输入错误", "等待/倒计时参数必须为正整数（开机后等待可为 0 或正整数）。")
            return
        if (has_s3s4 and params["wake_mode"] == "timer" and
                params["wake_timer_sec"] < MIN_PWRTEST_SLEEP_SECONDS):
            messagebox.showwarning(
                "定时唤醒时间过短",
                f"PwrTest 不支持少于 {MIN_PWRTEST_SLEEP_SECONDS} 秒的定时唤醒，"
                "否则会立即返回且不会真正睡眠。\n请调大“定时唤醒”时间。")
            return
        devices = list(dict.fromkeys(self._get_device_list()))
        if not devices and not messagebox.askyesno(
                "空设备名单", "当前未配置监控设备，只能验证睡眠/重启动作本身，不能验证设备恢复。\n是否继续？"):
            return
        if devices:
            try:
                pre_snap, _ = get_all_devices_snapshot()
                pre_results, _, _ = check_devices_unified(devices, pre_snap)
                ambiguous = [k for k, v in pre_results.items() if "匹配不唯一" in v]
                if ambiguous:
                    messagebox.showwarning(
                        "存在同名多设备",
                        "以下设备名称在系统中有多个同名实例，无法唯一区分：\n  - "
                        + "\n  - ".join(ambiguous[:5])
                        + "\n\n请删除这些纯名称，改用「导入设备」选择带 [ID:...] 的条目。")
                    return
            except Exception:
                pass

        has_reboot = PHASE_REBOOT in phases
        if has_reboot:
            if not messagebox.askyesno(
                    "配置重启续跑", "Reboot 测试必须通过计划任务在重启后自动恢复。\n是否配置或刷新当前程序的开机自启动？"):
                return
            if not add_to_startup() or not is_in_startup():
                messagebox.showerror("自启动不可用", "无法确认计划任务已创建，已取消测试，不会执行重启。")
                return

        first_phase = phases[0]
        self.state = default_state()
        self.state.update({
            "test_active": True,
            "mode": mode,
            "phases": phases,
            "current_phase": first_phase,
            "phase_targets": targets,
            "params": params,
            "device_list": devices,
        })
        self.log_file = str(make_log_filename(mode))
        self.state["log_file"] = self.log_file
        if not write_log_header(self.log_file, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")):
            self.log_file = None
            if has_reboot:
                remove_from_startup()
            messagebox.showerror("日志创建失败", "无法创建测试日志，测试未启动。")
            return
        if not save_state(self.state):
            self.log_file = None
            if has_reboot:
                remove_from_startup()
            messagebox.showerror("状态保存失败", "无法保存初始状态，测试未启动。")
            return

        run_id = self._begin_run_context()
        self.test_running = True
        self._set_controls_running(True)
        self._log_status("=" * 50)
        self._log_status(f"开始测试，模式: {mode}，阶段: {' → '.join(phases)}")
        self._log_status(f"日志文件: {os.path.basename(self.log_file)}")
        if not devices:
            self._log_status("当前为空设备名单模式，不执行指定设备验证。")
        if has_s3s4:
            append_detail_log(self.log_file,
                f"系统电源能力:\n{pwr_detail}\nS3 支持: {'是' if s3_ok else '否'}  S4 支持: {'是' if s4_ok else '否'}\n")
        self._update_progress_label()
        self.status_label.config(text=f"阶段: {first_phase}", foreground="green")
        if first_phase == PHASE_REBOOT:
            self._start_reboot_thread(run_id)
        else:
            self.test_thread = threading.Thread(
                target=self._run_s3s4_phase, args=(first_phase, run_id), daemon=True)
            self.test_thread.start()

    def on_pause(self):
        # 暂停仅在 Reboot 倒计时阶段生效
        if not self.test_running:
            return
        st = self.state
        if st.get("current_phase") != PHASE_REBOOT:
            self._log_status("⚠ 暂停仅在 Reboot 倒计时阶段可用，当前阶段不支持暂停。")
            return
        if not getattr(self, "_in_reboot_countdown", False):
            self._log_status("⚠ 暂停仅在重启倒计时期间可用，当前不在倒计时中。")
            return
        self.paused = True
        self.pause_btn.config(state=tk.DISABLED)
        self.resume_btn.config(state=tk.NORMAL)
        self._log_status("倒计时已暂停")
        self.status_label.config(text="状态：已暂停", foreground="orange")
        st["paused_by_user"] = True
        save_state(st)

    def on_resume(self):
        self.paused = False
        self.pause_btn.config(state=tk.NORMAL)
        self.resume_btn.config(state=tk.DISABLED)
        self._log_status("倒计时继续...")
        self.status_label.config(text=f"阶段: {self.state.get('current_phase')}", foreground="green")
        self.state["paused_by_user"] = False
        save_state(self.state)

    def on_stop(self):
        self._request_stop(close_after=False)

    def _request_stop(self, close_after=False):
        """先取消并等待工作线程真正退出，再清状态/关窗，禁止旧线程污染新测试。"""
        if self._stopping:
            self._close_after_stop = self._close_after_stop or close_after
            return
        if not self.test_running and not self.state.get("test_active", False):
            if close_after:
                self._destroying = True
                self.root.destroy()
            return
        self._stopping = True
        self._close_after_stop = close_after
        self._cancel_event.set()
        with self._state_lock:
            self.stop_requested = True
            self.state["test_active"] = False
            self.state["stop_reason"] = "user_stopped"
            # 必须取锁后再次检查：工作线程可能在点击停止前后刚好确认发令。
            if self.state.get("reboot_command_sent"):
                if cancel_pending_reboot():
                    self.state["reboot_command_sent"] = False
                    self._stop_cancel_failed = False
                    self._log_status("已取消尚未执行的延迟重启。")
                else:
                    self._stop_cancel_failed = True
                    self.state["stop_reason"] = "reboot_cancel_failed"
                    self._log_status("未能取消延迟重启；它可能已经开始执行。", error=True)
            if not save_state(self.state):
                self._log_status("停止状态保存失败，请检查磁盘和目录权限。", error=True)
        if self._stop_cancel_failed:
            self.startup_var.set("重启取消失败")
            self._log_status("已保留自启动用于重启后的错误告警，请勿开始新测试。", error=True)
        elif remove_from_startup():
            self.startup_var.set("未添加")
            self._log_status("已确认移除开机自启动。")
        else:
            self.startup_var.set("移除失败")
            self._log_status("自启动移除失败，请手动检查计划任务。", error=True)
        self.start_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.DISABLED)
        self.pause_btn.config(state=tk.DISABLED)
        self.resume_btn.config(state=tk.DISABLED)
        self.status_label.config(text="正在停止，等待线程退出...", foreground="orange")
        self._log_status("停止请求已发出；线程完全退出前不会允许新测试。")
        self._wait_for_stop(self._run_id)

    def _wait_for_stop(self, run_id):
        if self.test_thread and self.test_thread.is_alive():
            self.root.after(200, lambda: self._wait_for_stop(run_id))
            return
        self._finalize_stop(run_id)

    def _finalize_stop(self, run_id):
        if run_id != self._run_id:
            return
        if self._stop_cancel_failed:
            self.state["all_ok_so_far"] = False
        all_ok_so_far = self.state.get("all_ok_so_far", True)
        self._update_live_summary(finished=False, aborted=True)
        if self._stop_cancel_failed:
            # 取消失败时保留 pending、启动时间和快照，供下次启动告警与恢复判断。
            self.state["test_active"] = False
            self.state["stop_reason"] = "reboot_cancel_failed"
            save_state(self.state)
        elif not reset_state(self.state):
            self._log_status("停止后的状态清理保存失败。", error=True)
        self.log_file = None
        self.test_thread = None
        self.test_running = False
        self.paused = False
        self._finish_called = True
        self._stopping = False
        self._set_controls_running(False)
        if self._stop_cancel_failed:
            self._update_progress_label()
        else:
            self.progress_label.config(text="0 / 0")
            self.fail_count_label.config(text="失败次数: 0")
        self.countdown_label.config(text="")
        if self._stop_cancel_failed:
            self.status_label.config(text="停止异常：重启取消失败", foreground="red")
            self._log_status("工作线程已退出，但延迟重启取消失败。请立即用管理员命令行执行 shutdown /a；若系统已开始重启，请在重启后检查计划任务和日志。", error=True)
        else:
            self.status_label.config(text="已停止", foreground="gray")
            self._log_status("工作线程已退出，计数已清零，测试已停止。")
        if self._reboot_command_sent:
            self._log_status("注意：停止请求前已有一次重启命令发出。")
        if self._close_after_stop and not self._stop_cancel_failed:
            self._destroying = True
            self.root.destroy()
        else:
            show_result_dialog(parent=self.root,
                               passed=all_ok_so_far and not self._stop_cancel_failed,
                               aborted=True)

    # ------------------------------------------------------------------
    # S3/S4 阶段循环 (后台线程)
    # ------------------------------------------------------------------
    def _run_s3s4_phase(self, phase, run_id):
        """跑完一个 S3/S4 阶段的所有循环"""
        try:
            st = self.state
            params = st["params"]
            target = st["phase_targets"][phase]
            pwrtest_path = self._pwrtest_path
            mode_str = phase  # "S3" / "S4"

            # PwrTest 会话输出文件
            pwrtest_log_dir = LOG_DIR / "PwrTestLogs"
            pwrtest_log_dir.mkdir(exist_ok=True)
            pwrtest_session_log = pwrtest_log_dir / f"pwrtest_output_{phase}_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.txt"
            try:
                pwrtest_session_log.write_text(
                    f"PwrTest 输出记录 - {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"引擎: {pwrtest_path}\n{'=' * 60}\n", encoding='utf-8'
                )
            except Exception as e:
                self._log_status(f"创建 PwrTest 日志失败: {e}", error=True)

            # 阶段头
            target_disp = str(target) if target > 0 else "无限"
            append_detail_log(self.log_file,
                f"\n========== 阶段: {phase} (目标 {target_disp} 次) ==========\n")
            self._log_status(f"进入 {phase} 阶段，目标 {target_disp} 次。")

            while not self._is_cancelled(run_id):
                done = self.state["phase_counts"][phase]
                if target > 0 and done >= target:
                    break
                cycle = done + 1
                cycle_fail = False
                fail_desc = None
                self.safe_after(lambda c=cycle, m=mode_str:
                    self.status_label.config(text=f"{m} 第 {c} 次准备中..."))
                self.safe_after(self._update_progress_label)

                # ---- 入睡前快照 + 指定设备检查 ----
                before_snap = {}
                before_results = {}
                before_yellows = []
                try:
                    before_snap, _ = get_all_devices_snapshot()
                    _bmap = {}
                    before_results, before_yellows, _bmap = check_devices_unified(
                        list(self.state.get("device_list", [])), before_snap,
                        device_map=self.state.get("device_map", {}),
                        friendly_map_out=_bmap,
                        ignore_yellow=params["ignore_yellow"],
                    )
                    if _bmap:
                        self.state["device_map"].update(_bmap)
                except Exception as e:
                    self._log_status(f"入睡前快照/设备检查失败: {e}", error=True)
                    cycle_fail = True
                    fail_desc = "入睡前快照失败"
                    with self._state_lock:
                        self.state["all_ok_so_far"] = False

                # ---- 进入前倒计时 (逐秒检测停止) ----
                self._in_reboot_countdown = False  # S3/S4 倒计时不可暂停
                for i in range(params["pre_sleep_wait"], 0, -1):
                    if self._is_cancelled(run_id):
                        break
                    self.safe_after(lambda v=i, m=mode_str:
                        self.countdown_label.config(text=f"进入 {m} 倒计时: {v} 秒"))
                    time.sleep(1)
                self.safe_after(lambda: self.countdown_label.config(text=""))
                if self._is_cancelled(run_id):
                    break

                # ---- 调 PwrTest ----
                entry_time = datetime.datetime.now()
                self.safe_after(lambda m=mode_str:
                    self.status_label.config(text=f"PwrTest 进入 {m} ..."))
                wake_sec = params["wake_timer_sec"] if params["wake_mode"] == "timer" else None
                try:
                    returncode, pwt_stdout, pwt_stderr = run_pwrtest_cycle(
                        pwrtest_path, mode_str, wake_seconds=wake_sec,
                        cancel_event=self._cancel_event
                    )
                    if self._is_cancelled(run_id):
                        return
                except subprocess.TimeoutExpired as exc:
                    self._log_status(f"PwrTest {mode_str} 超时，系统可能未正常唤醒。", error=True)
                    cycle_fail = True
                    fail_desc = "PwrTest 超时未唤醒"
                    try:
                        with open(pwrtest_session_log, "a", encoding='utf-8') as f:
                            f.write(f"\n----- 第 {cycle} 次 {mode_str} 超时 -----\n"
                                    f"--- stdout ---\n{exc.output or ''}\n"
                                    f"--- stderr ---\n{exc.stderr or ''}\n")
                    except Exception:
                        pass
                    append_detail_log(self.log_file,
                        f"\n========== 第 {cycle} 次 {mode_str} ==========\n"
                        f"错误: PwrTest 超时未唤醒\n")
                    with self._state_lock:
                        self.state["all_ok_so_far"] = False
                    if not self._record_cycle_result(phase, cycle, cycle_fail, fail_desc,
                                                     write_summary=True, run_id=run_id):
                        raise RuntimeError("异常周期结果保存失败，测试已中止")
                    continue
                except FileNotFoundError:
                    self._log_status(f"PwrTest.exe 不存在: {pwrtest_path}", error=True)
                    cycle_fail = True
                    fail_desc = "PwrTest.exe 不存在"
                    with self._state_lock:
                        self.state["all_ok_so_far"] = False
                    if not self._record_cycle_result(phase, cycle, cycle_fail, fail_desc,
                                                     write_summary=True, run_id=run_id):
                        raise RuntimeError("异常周期结果保存失败，测试已中止")
                    continue
                except Exception as e:
                    self._log_status(f"PwrTest {mode_str} 执行异常: {e}", error=True)
                    cycle_fail = True
                    fail_desc = f"PwrTest 执行异常: {str(e)[:60]}"
                    with self._state_lock:
                        self.state["all_ok_so_far"] = False
                    if not self._record_cycle_result(phase, cycle, cycle_fail, fail_desc,
                                                     write_summary=True, run_id=run_id):
                        raise RuntimeError("异常周期结果保存失败，测试已中止")
                    continue

                wake_time = datetime.datetime.now()
                pwt_info = parse_pwrtest_output(pwt_stdout)
                pwt_error = detect_pwrtest_error(returncode, pwt_stdout, pwt_stderr)
                pwrtest_ok = pwt_error is None
                if not pwrtest_ok:
                    self._log_status(f"PwrTest 执行失败: {pwt_error}", error=True)
                    cycle_fail = True
                    fail_desc = f"PwrTest 失败: {pwt_error[:80]}"

                sleep_sec = round((wake_time - entry_time).total_seconds(), 1)
                pwt_sleep_sec = pwt_info.get("sleep_seconds")
                sleep_str = f"{sleep_sec}s (PwrTest报告: {pwt_sleep_sec}s)" if pwt_sleep_sec else f"{sleep_sec}s"

                # 保存 PwrTest 原始输出
                try:
                    with open(pwrtest_session_log, "a", encoding='utf-8') as f:
                        f.write(f"\n----- 第 {cycle} 次 {mode_str} -----\n"
                                f"Return Code: {returncode}\n--- stdout ---\n{pwt_stdout}\n"
                                f"--- stderr ---\n{pwt_stderr}\n")
                except Exception:
                    pass

                # ---- 唤醒后等待 ----
                self.safe_after(lambda: self.status_label.config(text="系统已唤醒，等待恢复..."))
                for i in range(params["post_wake_wait"], 0, -1):
                    if self._is_cancelled(run_id):
                        break
                    self.safe_after(lambda v=i: self.countdown_label.config(text=f"等待设备恢复: {v} 秒"))
                    time.sleep(1)
                self.safe_after(lambda: self.countdown_label.config(text=""))
                if self._is_cancelled(run_id):
                    break

                # ---- 唤醒后快照 + 指定设备检查 + 黄感 ----
                after_results = {}
                after_yellows = []
                lost, new, changes = [], [], []
                try:
                    after_snap, _ = get_all_devices_snapshot()
                    _amap = {}
                    after_results, after_yellows, _amap = check_devices_unified(
                        list(self.state.get("device_list", [])), after_snap,
                        device_map=self.state.get("device_map", {}),
                        friendly_map_out=_amap,
                        ignore_yellow=params["ignore_yellow"],
                    )
                    if _amap:
                        self.state["device_map"].update(_amap)
                    if params["enable_snapshot"]:
                        lost, new, changes = compare_snapshots(
                            before_snap, after_snap, params["ignore_status_change"]
                        )
                except Exception as e:
                    self._log_status(f"唤醒后快照/设备检查失败: {e}", error=True)
                    cycle_fail = True
                    fail_desc = "唤醒后快照失败"
                    self.state["all_ok_so_far"] = False

                # ---- 综合判定 ----
                if not pwrtest_ok:
                    cycle_fail = True
                if not check_specified_ok(after_results, self.state.get("device_list", [])):
                    cycle_fail = True
                    fail_desc = fail_desc or "唤醒后指定设备异常"
                if params["enable_snapshot"]:
                    if lost and params["loss_as_fail"]:
                        cycle_fail = True
                        fail_desc = fail_desc or f"丢失设备 {len(lost)} 个"
                    if changes and not params["ignore_status_change"]:
                        cycle_fail = True
                        fail_desc = fail_desc or f"状态变化 {len(changes)} 个"
                # 黄感判定 (除非忽略)
                if after_yellows and not params["ignore_yellow"]:
                    cycle_fail = True
                    fail_desc = fail_desc or f"黄感设备 {len(after_yellows)} 个"

                # ---- 写明细日志 ----
                block = []
                block.append(f"\n========== 第 {cycle} 次 {mode_str} ==========")
                block.append(f"进入 {mode_str} 时间: {entry_time.strftime('%Y-%m-%d %H:%M:%S')}")
                block.append(f"唤醒时间: {wake_time.strftime('%Y-%m-%d %H:%M:%S')} (睡眠约 {sleep_str})")
                if pwt_info["enter_time_str"]:
                    block.append(f"PwrTest 记录入睡: {pwt_info['enter_time_str']}")
                if pwt_info["wake_time_str"]:
                    block.append(f"PwrTest 记录唤醒: {pwt_info['wake_time_str']}")
                block.append(f"PwrTest 退出码: {returncode}")
                block.append(f"本次检查是否有异常: {'是' if cycle_fail else '否'}")
                block.append("入睡前指定设备状态:")
                if before_results:
                    for name, s in before_results.items():
                        block.append(f"  - {name}: {s}")
                else:
                    block.append("  （空跑模式，无指定设备）")
                if before_yellows:
                    block.append("入睡前系统中其他异常设备(黄感):")
                    for d in before_yellows:
                        block.append(f"  * {d}")
                else:
                    block.append("入睡前系统中无其他异常设备。")
                block.append("唤醒后指定设备状态:")
                if after_results:
                    for name, s in after_results.items():
                        block.append(f"  - {name}: {s}")
                else:
                    block.append("  （空跑模式，无指定设备）")
                if after_yellows:
                    block.append("唤醒后系统中其他异常设备(黄感):")
                    for d in after_yellows:
                        block.append(f"  * {d}")
                else:
                    block.append("唤醒后系统中无其他异常设备。")
                if params["enable_snapshot"]:
                    block.append("全设备快照对比结果:")
                    block.append(f" 丢失设备 ({len(lost)}个):" if lost else " 丢失设备: 无")
                    for d in lost:
                        block.append(f"  - {d['FriendlyName']} ({d['InstanceId']})")
                    if new and params["log_new_device"]:
                        block.append(f" 新增设备 ({len(new)}个):")
                        for d in new:
                            block.append(f"  + {d['FriendlyName']} ({d['InstanceId']})")
                    else:
                        block.append(" 新增设备: 无")
                    if changes:
                        block.append(f" 状态变化 ({len(changes)}个):")
                        for ch in changes:
                            block.append(f"  * {ch['FriendlyName']} ({ch['InstanceId']}): "
                                         f"Status {ch['BeforeStatus']}→{ch['AfterStatus']}, "
                                         f"Problem {ch['BeforeProblem']}→{ch['AfterProblem']}")
                    else:
                        block.append(" 状态变化: 无")
                block.append("========================================\n")
                append_detail_log(self.log_file, "\n".join(block))

                # ---- 记录结果, 更新汇总 ----
                bad_devs = self._collect_bad_devices(after_results, lost, changes)
                if not self._record_cycle_result(phase, cycle, cycle_fail, fail_desc,
                                                 write_summary=True, run_id=run_id,
                                                 bad_devices=bad_devs):
                    raise RuntimeError("周期结果保存失败，测试已中止")

                self.safe_after(self._update_progress_label)

            # 因停止退出 → 不推进下一阶段 (由 on_stop 负责收尾)
            if self._is_cancelled(run_id):
                return
            # 阶段正常跑完, 在同一线程内进入下一阶段，避免线程存活竞态
            self._advance_to_next_phase(phase, run_id)
        except Exception as exc:
            error_text = traceback.format_exc()
            self._log_status(f"{phase} 阶段线程异常，详见日志。", error=True)
            append_detail_log(self.log_file, f"\n[ERROR] {phase} 阶段线程异常:\n{error_text}\n")
            next_cycle = self.state["phase_counts"].get(phase, 0) + 1
            self._fail_test(phase, next_cycle, f"{phase} 阶段执行异常: {exc}", run_id)

    # ------------------------------------------------------------------
    # Reboot 单轮 (跨重启: 每个重启周期 = 一个进程的生命周期)
    # ------------------------------------------------------------------
    def _do_reboot_cycle(self, run_id):
        """先完成上次重启的验证，再准备下一次重启；完成数只包含真实重启后的验证。"""
        phase = PHASE_REBOOT
        try:
            if self._is_cancelled(run_id):
                return
            if self.state.get("reboot_pending", False):
                if not self._validate_reboot_after_resume(run_id):
                    return
            if self._is_cancelled(run_id):
                return
            done = self.state["phase_counts"].get(phase, 0)
            target = self.state["phase_targets"][phase]
            if target > 0 and done >= target:
                self._advance_to_next_phase(phase, run_id)
                return
            self._prepare_next_reboot(run_id)
        except Exception as exc:
            if self._is_cancelled(run_id):
                return
            error_text = traceback.format_exc()
            append_detail_log(self.log_file, f"\n[ERROR] Reboot 执行异常:\n{error_text}\n")
            cycle = (self.state.get("reboot_pending_cycle") or
                     self.state["phase_counts"].get(phase, 0) + 1)
            self._fail_test(phase, cycle, f"Reboot 执行异常: {exc}", run_id)

    def _validate_reboot_after_resume(self, run_id):
        """重启回来后验证启动时间和设备状态，通过后才增加完成数。"""
        st = self.state
        phase = PHASE_REBOOT
        params = st["params"]
        cycle = st.get("reboot_pending_cycle") or st["phase_counts"].get(phase, 0) + 1
        previous_boot = st.get("reboot_previous_boot")
        current_boot = get_last_boot_time()
        command_sent = st.get("reboot_command_sent", False)
        if not command_sent or not previous_boot or current_boot == previous_boot:
            # 只准备未发令、发令后未真正重启、或状态保存窗口内恢复：不计数，安全重试。
            if command_sent and current_boot == previous_boot:
                cancel_pending_reboot()
            self._log_status("上次重启未形成可验证的新启动，本轮不计数并重新准备。")
            with self._state_lock:
                st["reboot_pending"] = False
                st["reboot_pending_cycle"] = 0
                st["reboot_previous_boot"] = None
                st["reboot_command_sent"] = False
                if not save_state(st):
                    raise RuntimeError("清理未生效重启状态失败")
            return True
        before_snap = st.get("reboot_before_snapshot")
        if not before_snap:
            raise RuntimeError("缺少重启前设备快照，本轮验证无效")

        post_boot_wait = params.get("post_boot_wait", 15)
        if post_boot_wait > 0:
            self.safe_after(lambda: self.status_label.config(text="开机恢复中，等待设备就绪..."))
            self._log_status(f"第 {cycle} 次重启已恢复，等待 {post_boot_wait} 秒后检查设备...")
            for sec in range(post_boot_wait, 0, -1):
                if self._is_cancelled(run_id):
                    return False
                self.safe_after(lambda v=sec: self.countdown_label.config(text=f"开机后等待: {v} 秒"))
                self._cancel_event.wait(1)
            self.safe_after(lambda: self.countdown_label.config(text=""))
            if self._is_cancelled(run_id):
                return False

        devices = list(st.get("device_list", []))
        user_results, extra_yellows = {}, []
        after_snap = {}
        cycle_fail = False
        fail_desc = None
        try:
            after_snap, _ = get_all_devices_snapshot()
            new_map = {}
            user_results, extra_yellows, new_map = check_devices_unified(
                devices, after_snap,
                device_map=st.get("device_map", {}),
                friendly_map_out=new_map,
                ignore_yellow=params["ignore_yellow"],
            )
            if new_map:
                st["device_map"].update(new_map)
        except Exception as exc:
            cycle_fail = True
            fail_desc = f"重启后设备检查失败: {str(exc)[:80]}"
            self._log_status(fail_desc, error=True)
        if self._is_cancelled(run_id):
            return False

        lost, new, changes = [], [], []
        if params["enable_snapshot"] and after_snap:
            try:
                lost, new, changes = compare_snapshots(
                    before_snap, after_snap, params["ignore_status_change"])
            except Exception as exc:
                cycle_fail = True
                fail_desc = fail_desc or f"重启后快照对比失败: {exc}"
        if devices and not check_specified_ok(user_results, devices):
            cycle_fail = True
            fail_desc = fail_desc or "指定设备状态异常或检查无有效结果"
        if lost and params["loss_as_fail"]:
            cycle_fail = True
            fail_desc = fail_desc or f"丢失设备 {len(lost)} 个"
        if changes and not params["ignore_status_change"]:
            cycle_fail = True
            fail_desc = fail_desc or f"状态变化 {len(changes)} 个"
        if extra_yellows and not params["ignore_yellow"]:
            cycle_fail = True
            fail_desc = fail_desc or f"黄感设备 {len(extra_yellows)} 个"

        block = [
            f"\n========== 第 {cycle} 次 Reboot 后验证 ==========",
            f"重启前启动时间(UTC): {previous_boot}",
            f"当前启动时间(UTC): {current_boot}",
            f"重启后检查时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"本次检查是否有异常: {'是' if cycle_fail else '否'}",
        ]
        if params["enable_snapshot"]:
            block.append(f"丢失设备 ({len(lost)}个):" if lost else "丢失设备: 无")
            for d in lost:
                block.append(f"  - {d['FriendlyName']} ({d['InstanceId']})")
            if new:
                block.append(f"新增设备 ({len(new)}个):" +
                             ("" if params["log_new_device"] else "（按设置不记录明细）"))
                if params["log_new_device"]:
                    for d in new:
                        block.append(f"  + {d['FriendlyName']} ({d['InstanceId']})")
            else:
                block.append("新增设备: 无")
            block.append(f"状态变化 ({len(changes)}个):" if changes else "状态变化: 无")
            for ch in changes:
                block.append(f"  * {ch['FriendlyName']} ({ch['InstanceId']}): "
                             f"Status {ch['BeforeStatus']}→{ch['AfterStatus']}, "
                             f"Problem {ch['BeforeProblem']}→{ch['AfterProblem']}")
        block.append("指定设备状态检查结果:")
        if user_results:
            for name, status in user_results.items():
                block.append(f"  - {name}: {status}")
        elif devices:
            block.append("  设备检查失败，无有效结果")
        else:
            block.append("  （空设备名单模式，无指定设备）")
        if extra_yellows:
            block.append("系统中其他异常设备(黄感):")
            for name in extra_yellows:
                block.append(f"  * {name}")
        else:
            block.append("系统中无其他异常设备。")
        block.append("========================================\n")
        if not append_detail_log(self.log_file, "\n".join(block)):
            raise RuntimeError("重启后验证日志写入失败")

        with self._state_lock:
            if self._is_cancelled(run_id):
                return False
            st["reboot_pending"] = False
            st["reboot_pending_cycle"] = 0
            st["reboot_previous_boot"] = None
            st["reboot_command_sent"] = False
            st["reboot_before_snapshot"] = None
            bad_devs = self._collect_bad_devices(user_results, lost, changes)
            if not self._record_cycle_result(
                    phase, cycle, cycle_fail, fail_desc,
                    write_summary=True, run_id=run_id, bad_devices=bad_devs):
                raise RuntimeError("重启后验证结果保存失败")
        self.safe_after(self._update_progress_label)
        target_rb = st["phase_targets"][phase]
        if target_rb > 0 and cycle >= target_rb:
            self._log_status(f"Reboot 阶段已完成 {cycle} 次真实重启及后验证。")
            self._advance_to_next_phase(phase, run_id)
            return False
        return True

    def _prepare_next_reboot(self, run_id):
        """保存重启前状态和启动时间，确认自启动可用后才发出重启。"""
        st = self.state
        phase = PHASE_REBOOT
        params = st["params"]
        cycle = st["phase_counts"].get(phase, 0) + 1

        def diag(message):
            append_detail_log(self.log_file, f"[Reboot诊断] 第{cycle}次: {message}\n")

        diag("进入重启准备")
        self.safe_after(lambda c=cycle:
            self.status_label.config(text=f"Reboot 第 {c} 次准备中..."))
        self._in_reboot_countdown = True
        self.safe_after(lambda: self.pause_btn.config(state=tk.NORMAL))
        remaining = params["reboot_countdown"]
        while remaining > 0 and not self._is_cancelled(run_id):
            while self.paused and not self._is_cancelled(run_id):
                self._cancel_event.wait(0.3)
            if self._is_cancelled(run_id):
                break
            self.safe_after(lambda r=remaining:
                self.countdown_label.config(text=f"重启倒计时: {r} 秒 (可暂停)"))
            self._cancel_event.wait(1)
            remaining -= 1
        self._in_reboot_countdown = False
        self.safe_after(lambda: self.pause_btn.config(state=tk.DISABLED))
        self.safe_after(lambda: self.countdown_label.config(text=""))
        if self._is_cancelled(run_id):
            diag("倒计时期间收到停止请求，未发出重启")
            return

        diag("倒计时结束，采集重启前设备快照")
        before_snap, _ = get_all_devices_snapshot()
        current_boot = get_last_boot_time()
        if self._is_cancelled(run_id):
            diag("快照采集后收到停止请求，未发出重启")
            return
        if not append_detail_log(
                self.log_file,
                f"\n准备第 {cycle} 次真实重启；当前启动时间(UTC): {current_boot}\n"):
            raise RuntimeError("重启准备日志写入失败")

        with self._state_lock:
            if self._is_cancelled(run_id) or not st.get("test_active", False):
                return
            st["reboot_before_snapshot"] = before_snap
            st["reboot_pending"] = True
            st["reboot_pending_cycle"] = cycle
            st["reboot_previous_boot"] = current_boot
            st["reboot_command_sent"] = False
            if not save_state(st):
                st["reboot_pending"] = False
                st["reboot_pending_cycle"] = 0
                st["reboot_previous_boot"] = None
                st["reboot_command_sent"] = False
                raise RuntimeError("重启前状态保存失败，已禁止发出重启")

        diag("重启前状态已落盘，等待 2 秒")
        self._log_status(f"第 {cycle} 次重启状态已落盘，等待 2 秒...")
        if self._cancel_event.wait(2) or self._is_cancelled(run_id):
            diag("落盘后的等待期间收到停止请求，未发出重启")
            return
        with self._state_lock:
            if self._is_cancelled(run_id) or not st.get("test_active", False):
                diag("发令前检测到测试已停止或取消，未发出重启")
                return
            startup_ok = is_in_startup()
            diag(f"计划任务检查结果: {startup_ok}")
            if not startup_ok:
                raise RuntimeError("重启前未确认计划任务存在，已禁止发出重启")
            if self._is_cancelled(run_id) or not st.get("test_active", False):
                diag("计划任务检查后收到停止请求，未发出重启")
                return
            diag("准备执行 shutdown /r /t 5 /f")
            res = subprocess.run(
                ["shutdown", "/r", "/t", "5", "/f"],
                capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            diag(f"shutdown 返回码={res.returncode}; stdout={res.stdout.strip()}; stderr={res.stderr.strip()}")
            if res.returncode != 0:
                raise RuntimeError(f"重启命令失败({res.returncode}): {res.stderr.strip()}")
            if self._is_cancelled(run_id):
                # 先持久化发令事实，停止线程取锁后还会复核并再次尝试取消。
                st["reboot_command_sent"] = True
                self._reboot_command_sent = True
                save_state(st)
                if cancel_pending_reboot():
                    st["reboot_command_sent"] = False
                else:
                    self._stop_cancel_failed = True
                save_state(st)
                return
            st["reboot_command_sent"] = True
            self._reboot_command_sent = True
            if not save_state(st):
                if cancel_pending_reboot():
                    st["reboot_command_sent"] = False
                else:
                    # 取消失败时绝不能清掉发令事实，后续收尾必须继续告警和保留恢复信息。
                    self._stop_cancel_failed = True
                save_state(st)
                raise RuntimeError("重启命令确认状态保存失败，已执行取消并记录结果")
        diag("重启命令已发出，系统将在 5 秒后重启")
        self._log_status(f"第 {cycle} 次真实重启命令已发出，系统将在 5 秒后重新启动。")

    # ------------------------------------------------------------------
    # 结果记录 / 阶段推进 / 完成
    # ------------------------------------------------------------------
    @staticmethod
    def _collect_bad_devices(user_results, lost, changes):
        """提取本轮异常设备 [(key, label), ...] 用于跨轮次累计统计。"""
        items = {}
        for name, status in (user_results or {}).items():
            if not status.startswith("✅"):
                items[name] = name
        for d in (lost or []):
            iid = d.get("InstanceId") or ""
            fn = d.get("FriendlyName") or "未知设备"
            sn = (d.get("SerialNumber") or "").strip()
            tail = iid[-16:] if len(iid) > 16 else iid
            label = f"{fn} [ID:...{tail} | SN:{sn}]" if sn else f"{fn} [ID:...{tail}]"
            key = iid or label
            items.setdefault(key, label)
        for ch in (changes or []):
            iid = ch.get("InstanceId") or ""
            fn = ch.get("FriendlyName") or "未知设备"
            tail = iid[-16:] if len(iid) > 16 else iid
            label = f"{fn} [ID:...{tail}]"
            key = iid or label
            items.setdefault(key, label)
        return list(items.items())

    def _record_cycle_result(self, phase, cycle, cycle_fail, fail_desc,
                             write_summary=False, run_id=None, bad_devices=None):
        """持久化一次已验证周期；保存失败返回 False，由调用方停止危险流程。"""
        with self._state_lock:
            if run_id is not None and self._is_cancelled(run_id):
                return False
            st = self.state
            old_count = st["phase_counts"].get(phase, 0)
            old_failed = st["phase_failed"].get(phase, 0)
            old_all_ok = st.get("all_ok_so_far", True)
            old_detail_count = len(st["fail_details"].get(phase, []))
            old_dev_stats = json.loads(json.dumps(st.get("device_fail_stats") or {}))
            st["phase_counts"][phase] = cycle
            if cycle_fail:
                st["phase_failed"][phase] = old_failed + 1
                st["fail_details"][phase].append({"cycle": cycle, "desc": fail_desc or "异常"})
                st["all_ok_so_far"] = False
                if bad_devices:
                    stats = st.setdefault("device_fail_stats", {})
                    tag = f"{phase}#{cycle}"
                    for key, label in bad_devices:
                        entry = stats.setdefault(key, {"label": label, "count": 0, "cycles": []})
                        entry["label"] = label
                        entry["count"] = entry.get("count", 0) + 1
                        entry["cycles"].append(tag)
                self.safe_after(lambda ph=phase, c=cycle, d=fail_desc:
                    self._log_status(f"⚠ {ph} 第 {c} 次出现异常: {d}", error=True))
            if not save_state(st):
                st["phase_counts"][phase] = old_count
                st["phase_failed"][phase] = old_failed
                st["all_ok_so_far"] = old_all_ok
                st["device_fail_stats"] = old_dev_stats
                del st["fail_details"][phase][old_detail_count:]
                return False
        if write_summary and not self._update_live_summary(finished=False, aborted=False):
            self._log_status("周期已保存，但实时汇总更新失败；将在下次更新时重试。", error=True)
        return True

    def _fail_test(self, phase, cycle, description, run_id):
        """统一异常终止：记录失败尝试，不增加已完成周期数。"""
        if run_id != self._run_id or self._stopping:
            return
        if (not self.state.get("test_active", False) and
                self.state.get("stop_reason") in ("error", "reboot_cancel_failed")):
            return
        if phase == PHASE_REBOOT and self.state.get("reboot_command_sent"):
            if cancel_pending_reboot():
                self.state["reboot_command_sent"] = False
            else:
                self._stop_cancel_failed = True
        with self._state_lock:
            st = self.state
            st["all_ok_so_far"] = False
            st["test_active"] = False
            st["stop_reason"] = "reboot_cancel_failed" if self._stop_cancel_failed else "error"
            if not self._stop_cancel_failed:
                st["reboot_pending"] = False
                st["reboot_pending_cycle"] = 0
                st["reboot_previous_boot"] = None
                st["reboot_command_sent"] = False
                st["reboot_before_snapshot"] = None
            if phase in ALL_PHASES:
                st["phase_failed"][phase] = st["phase_failed"].get(phase, 0) + 1
                st["fail_details"][phase].append({"cycle": cycle, "desc": description})
            if not save_state(st):
                self._log_status("异常终态保存失败，请检查状态文件目录。", error=True)
        append_detail_log(self.log_file, f"\n[测试异常终止] {description}\n")
        self._log_status(description, error=True)
        self.safe_after(lambda: self._finish_test(run_id))

    def _advance_to_next_phase(self, finished_phase, run_id):
        """在同一工作线程推进阶段，消除新旧线程启动竞态。"""
        if self._is_cancelled(run_id):
            return
        st = self.state
        phases = st.get("phases", [])
        if finished_phase not in phases:
            self._fail_test(finished_phase, st["phase_counts"].get(finished_phase, 0) + 1,
                            f"状态损坏：阶段 {finished_phase} 不在执行队列中", run_id)
            return
        next_idx = phases.index(finished_phase) + 1
        if next_idx < len(phases):
            next_phase = phases[next_idx]
            if next_phase == PHASE_REBOOT:
                if not is_in_startup() and not add_to_startup():
                    self._fail_test(next_phase, st["phase_counts"].get(next_phase, 0) + 1,
                                    "进入 Reboot 前无法创建计划任务", run_id)
                    return
                if not is_in_startup():
                    self._fail_test(next_phase, st["phase_counts"].get(next_phase, 0) + 1,
                                    "进入 Reboot 前无法确认计划任务", run_id)
                    return
            with self._state_lock:
                if self._is_cancelled(run_id):
                    return
                st["current_phase"] = next_phase
                if not save_state(st):
                    self._fail_test(next_phase, st["phase_counts"].get(next_phase, 0) + 1,
                                    "阶段切换状态保存失败", run_id)
                    return
            self.safe_after(lambda np=next_phase:
                self.status_label.config(text=f"阶段: {np}", foreground="green"))
            self.safe_after(self._update_progress_label)
            self._log_status(f"进入下一阶段: {next_phase}")
            if next_phase == PHASE_REBOOT:
                self._do_reboot_cycle(run_id)
            else:
                self._run_s3s4_phase(next_phase, run_id)
            return

        with self._state_lock:
            st["test_active"] = False
            st["stop_reason"] = "completed"
            if not save_state(st):
                self._fail_test(finished_phase, st["phase_counts"].get(finished_phase, 0),
                                "最终完成状态保存失败", run_id)
                return
        self._log_status("所有阶段均已跑完，测试结束。")
        self.safe_after(lambda: self._finish_test(run_id))

    def _finish_test(self, run_id=None):
        if run_id is not None and run_id != self._run_id:
            return
        if self._stopping or getattr(self, "_finish_called", False):
            return
        self._finish_called = True
        self.test_running = False
        self.safe_after(lambda: self._finish_ui_cleanup(run_id))

    def _finish_ui_cleanup(self, run_id=None):
        if run_id is not None and run_id != self._run_id:
            return
        if self._stop_cancel_failed:
            self.startup_var.set("重启取消失败")
        elif remove_from_startup():
            self.startup_var.set("未添加")
        else:
            self.startup_var.set("移除失败")
            self._log_status("测试结束，但计划任务移除失败，请手动检查。", error=True)
        all_done = all(
            self.state["phase_counts"].get(p, 0) >= self.state["phase_targets"].get(p, 0)
            for p in self.state.get("phases", [])
        )
        passed = all_done and self.state.get("all_ok_so_far", True)
        self._update_live_summary(finished=all_done, aborted=not all_done)
        self._set_controls_running(False)
        self._update_progress_label()
        if passed:
            self.status_label.config(text="✅ PASS", foreground="green")
            self._log_status("测试通过！所有阶段均已完成且检查正常。")
        else:
            self.status_label.config(text="❌ FAIL", foreground="red")
            self._log_status("测试失败或异常终止，请查看日志。", error=True)
        show_result_dialog(parent=self.root, passed=passed, aborted=not all_done)

    def on_add_startup(self):
        if add_to_startup():
            self.startup_var.set("已添加")
            self._log_status("已添加开机自启动。")
        else:
            messagebox.showerror("失败", "添加自启动失败，请以管理员权限运行。")

    def on_remove_startup(self):
        if remove_from_startup():
            self.startup_var.set("未添加")
            self._log_status("已移除开机自启动。")
        else:
            messagebox.showerror("失败", "移除自启动失败。")

    def on_open_log_dir(self):
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(str(LOG_DIR))
        except Exception as e:
            self._log_status(f"打开日志文件夹失败: {e}", error=True)

    def on_close(self):
        if self._destroying:
            return
        if self.test_running or self.state.get("test_active", False):
            if not messagebox.askyesno(
                    "退出", "测试尚未完成。退出会先停止工作线程并移除自启动，是否继续？"):
                return
            self._request_stop(close_after=True)
            return
        self._destroying = True
        try:
            self.root.destroy()
        except tk.TclError:
            pass


# ============================================================
# 主入口
# ============================================================
def main():
    if not is_admin():
        if AUTO_START_FLAG:
            try:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                with open(LOG_DIR / "startup_errors.log", 'a', encoding='utf-8') as f:
                    f.write(f"[{datetime.datetime.now()}] 自动模式非管理员，尝试提权\n")
            except Exception:
                pass
            run_as_admin()
            sys.exit(1)
        else:
            run_as_admin()

    root = tk.Tk()
    app = UnifiedStressApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()



