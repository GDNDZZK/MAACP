# 各平台模拟器与真机连接设置参考

本文供 `maacp-troubleshooting` 与 `maacp-quickstart` 查阅。连接前始终优先调用 `device_discover(include_emulator_extras=true)` 获取 `suggested` 配置。

## 1. Windows 模拟器

### MuMu 模拟器 12（Windows x64 推荐）
- **默认端口**：`16384 + 32 × n`（首开实例 `127.0.0.1:16384`，多开依次 `16416`、`16448`…；旧版 MuMu6 为 `7555`）。
- **推荐画面**：横屏 `1280×720` 或 `1920×1080`（16:9），关闭"后台保活"冲突选项，开启 ADB 调试。
- **Extras 加速**：`device_discover` 会通过注册表与 `MuMuManager.exe info -v all` 自动解析安装目录与实例索引，生成：
  ```json
  {
    "config": "General",
    "touch_mode": "maatouch",
    "extras": {
      "name": "MuMuEmulator12",
      "json": { "path": "D:\\MuMuPlayer-12.0", "index": 0, "display": 0 }
    }
  }
  ```
  也可按需将 `touch_mode` 设为 `"MumuExtras"` 获得更低延迟的截图与触控。

### 雷电模拟器 9（LDPlayer）
- **默认端口**：`5555 + 2 × n`（`emulator-5554` / `127.0.0.1:5555` 等）。
- **设置**：模拟器设置 → 其他设置 → 开启 ADB 调试（推荐"开启本地连接"）。
- **Extras 加速**：`device_discover` 通过 `ldconsole.exe list2` 生成 `extras: {"name": "LDPlayer", "json": {"path": "...", "index": 0, "pid": 12345}}`。

### BlueStacks 5 / Nox（夜神）/ MEmu（逍遥）
- **BlueStacks 5**：端口 `5555 / 5565 / 5575…`，需在"高级设置"中手动开启 **Android 调试桥（ADB）**。
- **Nox**：端口 `62001`、`62025+`。
- **MEmu**：端口 `21503 + 10 × n`。
- 均建议使用 `1280×720`（16:9），`config: "General"`，`touch_mode: "maatouch"`（不兼容时回退 `"minitouch"` 或 `"adb"`）。

## 2. Linux 模拟器 / 容器

### Waydroid（Linux x64 / arm64）
- **发现方式**：`device_discover` 执行 `waydroid status` 自动解析容器 IP（通常 `192.168.240.112:5555`）。
- **配置建议**：确保 Waydroid 会话已启动且明日方舟处于 16:9 横屏窗口（如 `waydroid prop set persist.waydroid.width 1280`、`persist.waydroid.height 720`）。

### Redroid（Docker，Linux x64 / arm64）
- **默认端口**：本机映射 `127.0.0.1:5555`；如映射到自定义端口（如 `15555`），调用 `device_discover(extra_ports=[15555])`。
- **Linux arm64 ADB 说明**：Google 官方 platform-tools 不提供 Linux arm64 二进制，请通过系统包管理器安装 `adb`（如 `sudo apt install adb`）。
- **连接配置**：遇 shell 兼容问题时可尝试 `config: "CompatPOSIXShell"`（具体可用名以 `device_discover` 返回的 `available_configs` 为准）。

## 3. macOS 平台

### PlayCover（macOS arm64）
- **默认地址**：`127.0.0.1:1717`。
- **必须配置**：`config: "CompatMac"`，`touch_mode: "MacPlayTools"`，并确保 PlayCover 中已开启 Maa / PlayTools 兼容支持且窗口分辨率符合 16:9 要求。

### MuMu Pro（macOS arm64）
- 与 Windows MuMu 类似，使用 `device_discover` 探测到的本地 ADB 端口，`config: "CompatMac"` 或 `"General"`。

## 4. Android 真机（USB / 无线调试）

1. 在开发者选项中开启 **USB 调试**（部分品牌如小米/OPPO 需同时开启"USB 调试（安全设置）"或"禁止权限监控"，否则点击无反应）。
2. 首次插线运行 `device_discover` 若显示 `state: "unauthorized"`，请在手机屏幕上勾选"一律允许"并点击确定。
3. **分辨率与比例**：真机屏幕多为超宽屏（如 20:9），MaaCore 按 16:9 基准适配；请保持横屏、关闭分屏/小窗、关闭护眼黄屏滤镜，并保证短边 ≥ 720px。
4. **中文文本输入**：仅在使用 `device_control` 的 `type` 命令输入非 ASCII 文本时需要安装并启用 `ADBKeyBoard`（`com.android.adbkeyboard/.AdbIME`）；普通 MAA 任务不需要。
