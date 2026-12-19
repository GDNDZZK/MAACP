---
name: maacp-troubleshooting
description: MAACP 跨平台排障手册：覆盖各平台模拟器/真机连接配置（MuMu12、雷电、BlueStacks、Waydroid、Redroid、PlayCover、真机分辨率）、31 个错误码与 10 个告警码对照、Core 动态库加载诊断及 daemon/worker/Core 日志定位。当遇到 CONNECT_FAILED、CORE_LOAD_FAILED、ADB_NOT_FOUND、CORE_CRASHED 或任务反复识别失败时触发。
---

# MAACP 故障排查与诊断指南

遇到连接失败、Core 加载报错、截图异常或任务卡死时，按以下 4 步由浅入深定位。各平台模拟器详细配置见 `references/emulators.md`，完整错误码/告警码/退出码对照见 `references/error-codes.md`。

---

## 1. 四步标准排障流程

### 步骤 1：检查全局 Core 与实例状态

```json
{
  "tool": "instance_status",
  "arguments": {}
}
```

重点检查：
- `core.installed`、`core.version`、`core.update_in_progress`
- `instances[].state` 与 `disconnected_reason`（`CONNECT_FAILED` / `DEVICE_DISCONNECTED` / `RESOLUTION_CHANGED` / `CORE_CRASHED` / `USER`）
- `instances[].worker.stale`（Core 或资源更新后仍运行旧版 worker 时为 `true`）与 `worker.restarts`
- `instances[].last_frame`（确认 Core 帧是否为标准 16:9 如 `1280×720`）

### 步骤 2：核查 ADB 与设备发现结果

```json
{
  "tool": "device_discover",
  "arguments": {
    "include_emulator_extras": true
  }
}
```

- 检查 `adb.path` 与 `adb.source` 是否指向预期 adb（避免多个模拟器自带不同版本 adb 相互抢占 5037 端口）。
- 检查 `devices[].state`：
  - `unauthorized`：真机屏幕上未点"允许 USB 调试"，提醒用户在手机上确认；
  - `offline`：模拟器卡死或 USB 线松动，重启模拟器或重插数据线；
  - `tcp_open`：端口已监听，可直接用于 `instance_connect`。
- 若 Redroid 或自定义模拟器用了非常规端口，传入 `extra_ports: [5556, 16416]` 重新探测。

### 步骤 3：读取失败 Run 的事件流、日志与自动截图

每个失败的 run 会自动保留时间窗内的日志摘录与最多 5 张错误截图，可直接通过 `ref_read` 读取：

```json
{
  "tool": "ref_read",
  "arguments": {
    "uri": "maa://run/run_01JEXAMPLE00000000000000/log",
    "offset": 0,
    "limit": 100
  }
}
```

```json
{
  "tool": "ref_read",
  "arguments": {
    "uri": "maa://run/run_01JEXAMPLE00000000000000/events?raw=1",
    "offset": 0,
    "limit": 50
  }
}
```

也可以读取 `maa://run/<run_id>/screenshot/0` 或调用只读 `device_control(commands="screenshot 1280")` 观察游戏当前真实画面。

### 步骤 4：引导用户在终端执行 CLI 体检与日志查看

当问题发生在 daemon、动态库加载或底层 MaaCore 时，请用户运行以下 MAACP CLI 命令并提供输出：

```bash
# 全面环境体检（Python、Core 加载自检、VC++/glibc、macOS 签名、adb、模拟器、端口、权限）
maacp doctor

# 查看 daemon 运行状态与实例清单
maacp daemon status

# 查看 daemon 日志 / 指定实例 worker 日志 / MaaCore 原生 asst.log
maacp daemon logs --tail 200
maacp daemon logs --worker mumu-16384 --tail 200
maacp daemon logs --core mumu-16384 --tail 200
```

> MAACP 日志已内置脱敏过滤器（Bearer token、Mirror酱 CDK 均自动替换为 `***`），可直接安全分享给排查者。

---

## 2. 高频疑难快速处置

### 2.1 `CORE_LOAD_FAILED`（三平台动态库加载失败）

- **Windows**：常见 `WinError 126` 缺失 `MSVCP140.dll` / `VCRUNTIME140*.dll`。运行 `maacp doctor` 核对 VC++ 2015-2022（x64 或 arm64）运行库并安装微软官方运行库。
- **Linux**：常见 `GLIBC_2.xx not found` 或缺 `.so` 共享库。查看 `error.details.platform_diagnosis` 与 `maacp doctor` 输出的本机 glibc 版本与未解析依赖。
- **macOS**：常见 quarantine 隔离或签名校验失败。`maacp install` 会自动执行 `xattr -dr com.apple.quarantine` 与 ad-hoc `codesign`；若为用户手动拷贝目录（`MAACP_CORE_DIR`），按 `maacp doctor` 提示清理隔离属性并签名。

### 2.2 升级后异常或资源不匹配（`unknown_task` / `CORE_STALE`）

- 若某次升级后出现任务不识别（`unknown_task` 事件）或频繁崩溃，可先检查更新或回滚到上一版本：
  - 检查并同步资源：`maa_update(component="all", check_only=true)`；
  - 终端回滚 Core：`maacp update --rollback`。
- 若仅出现 `CORE_STALE` 告警，在所有实例空闲时调用 `maa_update(component="resource", check_only=false, restart_workers=true)` 或手动 `instance_disconnect` → `instance_connect` 重建 worker。

### 2.3 点击偏移或识别失灵

- 确认设备/模拟器为标准 **16:9 横屏**（推荐 `1280×720` 或 `1920×1080`，DPI 240/320），关闭模拟器侧边栏叠加与系统深色反色/滤镜。
- 检查 `instance_connect` 参数：Windows MuMu12 / 雷电建议采用 `device_discover` 给出的 `suggested.extras`；macOS PlayCover 使用 `config="CompatMac"` 与 `touch_mode="MacPlayTools"`；Linux 容器环境可尝试 `config="CompatPOSIXShell"`。

---

## 3. 合规提醒

- 向社区求助或提交 Issue 时，注意不要泄露个人账号信息，且**严禁在森空岛或鹰角官号评论区提及或宣传 MAA**。
