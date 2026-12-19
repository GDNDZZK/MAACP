---
name: maacp-device-fallback
description: 使用 device_control 多行 DSL 对模拟器或真机执行兜底截图、点击、滑动、按键、输入与回主界面操作的指南。当标准 MAA 任务遇到未识别公告/活动弹窗、断线重连、非标 UI 需要 Agent 看图人工接管，或在任务 Running 期间查看画面时触发。
---

# `device_control` 设备兜底操作指南

【强制约束】除非用户明确要求，否则严禁使用源石碎石（Fight.stone > 0）或执行抽卡操作（GachaOnce / GachaTenTimes）。同样严禁通过点击手动执行碎石或寻访。

`device_control` 是 MAACP 的低层兜底交互工具：单次调用支持多行命令（≤ 50 行），`click` / `back_to_home` / `screenshot` 走 MaaCore 原生接口，`swipe` / `key` / `type` 复用实例已连接的 ADB 通道。常见游戏弹窗处理套路见 `references/popups.md`。

---

## 1. 黄金工作流：先截图，再观察，最后操作

**严禁盲点坐标！** 任何写操作前必须先截图确认当前界面与按钮位置：

### 步骤 1：获取当前画面

```json
{
  "tool": "device_control",
  "arguments": {
    "instance_id": "mumu-16384",
    "commands": "screenshot 1280",
    "image_format": "jpeg"
  }
}
```

返回值包含：
- `TextContent #1`：逐行执行日志（`✓` / `✗`）
- `TextContent #2`：结构化 JSON（含 `frames[].{w, h, core_w, core_h, device_w, device_h, cached, resource_uri}`）
- `ImageContent`（单次调用最多 4 张图）

### 步骤 2：在 `screenshot` 坐标系下批量操作并末尾自动截图验证

`coord_space` 默认为 `"screenshot"`，即你刚刚收到的截图的像素坐标（MAACP 自动用 `CoordMapper` 分别映射到 Core 坐标给 `click`、设备坐标给 `swipe`）。加上 `screenshot_after: true` 即可在末尾自动拍一张验证截图：

```json
{
  "tool": "device_control",
  "arguments": {
    "instance_id": "mumu-16384",
    "commands": "# 关闭公告弹窗并等待动画结束\nclick 1190 78\nwait 1000\nback_to_home",
    "coord_space": "screenshot",
    "screenshot_after": true,
    "max_side": 1280,
    "image_format": "jpeg"
  }
}
```

---

## 2. DSL 命令语法速查

逐行解析，`#` 开头为注释，空行忽略，单次调用最多 50 行、整批超时上限 55s：

| 命令 | 语法 | 参数范围与说明 | 写操作 |
|---|---|---|---|
| `click` | `click <x> <y>` | 整数坐标，走 `AsstAsyncClick` | 是 |
| `swipe` | `swipe <x1> <y1> <x2> <y2> [duration_ms]` | `duration_ms` 范围 `50..10000`，默认 `300` | 是 |
| `key` | `key <name\|keycode>` | 支持 `BACK` `HOME` `ENTER` `ESC` `APP_SWITCH` `MENU` `DEL` `TAB` `SPACE` `POWER` `VOLUME_UP` `VOLUME_DOWN`、`KEYCODE_*` 或 `0..400` | 是 |
| `type` | `type "<text>"` | 双引号包裹，支持 `\"` `\\` `\n`，≤ 500 字符；非 ASCII 需设备已装并启用 ADBKeyBoard | 是 |
| `wait` | `wait <ms>` | `0..30000` 毫秒 | 否 |
| `back_to_home` | `back_to_home` | 调用 `AsstBackToHome` 返回明日方舟主界面 | 是 |
| `screenshot` | `screenshot [max_side]` | 每次调用最多 4 张，`max_side` 范围 `320..2560` | 否 |

---

## 3. 坐标系与 `Running` 状态规则

### 3.1 三种 `coord_space`

1. **`screenshot`（默认推荐）**：对应最近一次本工具返回截图的 `{w, h}`；若该实例尚未通过 `device_control` 截过图，等同于 `core`。
2. **`core`**：MaaCore 基准帧坐标（通常 `1280×720`）。
3. **`device`**：设备真实分辨率（如 `1920×1080`）。

### 3.2 实例 `Running` 时的只读模式

- 当实例正在运行 `maa_run` 任务时：**只允许包含 `screenshot` 与 `wait` 的纯只读批次**，此时返回 MaaCore 缓存帧（`cached: true`），不与正在运行的任务抢占截图通道。
- 若批次中包含任意写命令（`click` / `swipe` / `key` / `type` / `back_to_home`），**整批命令会被原子拒绝并返回 `BUSY{run_id}`**，一行都不会执行。
- 确实需要接管画面时：先调用 `run_stop(run_id=...)` 等实例回到 `Idle`，再执行写命令，处理完毕后重新发起 `maa_run`。

### 3.3 何时使用 `back_to_home`

- 清理完公告/签到/断线弹窗后，准备把控制权交回标准 MAA 任务（`Fight` / `Infrast` / `Recruit` 等）前，执行一次 `back_to_home` 并核对截图已处于罗德岛主界面，能显著提高后续任务成功率。
- 切勿在肉鸽或战斗界面中随手调用 `back_to_home`（可能退出当前界面或触发额外确认弹窗）。

---

## 4. 失败与异常处理

| 错误码 | 含义 | 处理方法 |
|---|---|---|
| `SCHEMA_INVALID` | DSL 某行语法错误（`details.line`、`details.reason`），整批未执行 | 修正语法（如双引号闭合、整数坐标、`wait <= 30000`）后重试 |
| `BUSY` | 实例 `Running` 且批次含写命令 | 仅观察画面则删去写命令只留 `screenshot`；需接管则先 `run_stop` |
| `NOT_CONNECTED` | 实例尚未连接或已断线 | 先 `instance_status` / `instance_connect` |
| `UNSUPPORTED_TEXT` | `type` 包含中文/非 ASCII 字符但设备未启用 ADBKeyBoard | MAACP 不会私自切换用户设备输入法；告知用户安装并启用 ADBKeyBoard，或改用虚拟键盘点击/避免输入中文 |
| `ADB_ERROR` / `TIMEOUT` | ADB 通道异常或整批超 55s | 拆分长批次减少 `wait`，检查 `TextContent #1` 确认前 N 行已执行情况再决定续跑 |

部分失败时 `isError: true`，但已执行成功的行与已拍截图照常返回，**请先看 `executed` 与 `failed_at.line` 再决定下一步，切勿整批盲目重放**。

---

## 5. 合规与防误触红线

- 截图中出现**"理智不足 → 使用至纯源石恢复"**弹窗时，除非用户明确要求碎石，**只能点击取消/关闭，严禁点击确认**。
- 截图中处于**干员寻访界面**时，**严禁点击单抽/十连按钮**，直接 `back_to_home` 离开。
- 严禁在森空岛或鹰角官号评论区宣传 MAA。
