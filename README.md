# s3-s4-reboot-stress-tool

Windows 下用来反复跑 S3（睡眠）、S4（休眠）和 Reboot（重启）的压测小工具，带界面，专门查唤醒或重启后设备掉盘、黄感（驱动异常）和状态变化。

## 能跑哪些模式

- **仅 S3 / 仅 S4**：调微软 `PwrTest.exe` 循环睡眠/休眠并定时唤醒（注意 PwrTest 硬性要求定时唤醒至少 **30 秒**，再短它自己会报错不睡）。
- **仅 Reboot**：调 `shutdown /r` 真重启，靠 Windows 计划任务（`schtasks`）登录后自动拉起接着跑。
- **完整循环**：按 `S3 -> S4 -> Reboot` 顺序串行跑完。
- 单跑某一种模式时，目标次数填 `0` 就是无限循环，手动点停止才停；完整循环里填 `0` 表示跳过那个阶段。

## 为什么界面里要自己导入设备

如果机器里接了几块同型号的硬盘（比如 8 块一样的东芝盘），设备管理器里名字全一样，直接手写名称程序分不出来哪块掉了。点界面上的 **导入设备**，程序会把同名设备按 `InstanceId` 和硬盘序列号（SN）拆开列出来，跑完会在日志顶部统计每块盘具体掉了几次、是不是同一块在掉。

## 运行与打包

仓库里**不放 `pwrtest.exe` 和打好的 `.exe`**（微软 WDK 的工具不便直接分发）：

1. 跑 S3 / S4 前，先从装了 **Windows Driver Kit (WDK)** 的电脑里把 `PwrTest.exe` 拷到 `tools/pwrtest.exe`（或者本机装了 WDK 也行，程序会自己找）。
2. 直接跑源码（需要管理员权限）：

```cmd
python s3_s4_reboot.py
```

3. 自己打成单文件 `.exe`：

```cmd
pip install pyinstaller
pyinstaller --noconfirm s3_s4_reboot.spec
```

日志和断点状态会直接生成在程序同级的 `Logs/` 和 `s3_s4_reboot_state.json` 里。
