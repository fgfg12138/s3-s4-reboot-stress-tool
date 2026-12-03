# s3-s4-reboot-stress-tool

Windows 系统 **S3 睡眠 / S4 休眠 / Reboot 重启** 三合一循环压力测试工具（Python + Tkinter）。

## 主要功能

- **四种测试模式**：仅 S3 / 仅 S4 / 仅 Reboot / 完整循环（S3 → S4 → Reboot 串行），支持单阶段 `0 = 无限循环`。
- **S3 / S4 阶段**：基于微软 WDK `PwrTest.exe` 执行睡眠/休眠唤醒测试，支持进入前等待、唤醒后恢复、定时唤醒（≥ 30 秒）。
- **Reboot 阶段**：通过 `shutdown /r` 执行真实重启，配合 `schtasks` 计划任务跨重启自动续跑，支持重启倒计时、开机后等待（默认 15 秒）与两段式状态校验。
- **设备监控与同名多设备追踪**：
  - 全设备快照对比（检测丢失、新增、状态变化与异常黄感设备）。
  - 同名多设备按 `InstanceId`（附带硬盘 `SerialNumber`）展开绑定，汇总区按唯一标识累计统计异常次数。

## 准备依赖（PwrTest.exe）

因微软版权限制，本仓库**不包含 `pwrtest.exe` 和预编译 `.exe`**。

运行 S3 / S4 测试前，请从微软官方 **Windows Driver Kit (WDK)** 获取 `PwrTest.exe` 并放到 `tools/pwrtest.exe`（或直接在本机安装 WDK，程序会自动搜索标准 WDK 路径）。

## 源码运行

```cmd
python s3_s4_reboot.py
```

## 自行打包为单文件 .exe

```cmd
pip install pyinstaller
pyinstaller --noconfirm s3_s4_reboot.spec
```
