---
name: maacp-reclamation-stronghold
description: 明日方舟生息演算（Reclamation）与卫戍协议（StrongholdProtocol）的参数配置、长任务运行监控、动态调参及异常排查指南。当用户要求"刷生息演算"、"挂沙中之火/沙洲遗闻/重返锚点"或"打卫戍协议拿分/刷徽章"时触发。
---

# 生息演算与卫戍协议运行指南

生息演算（`Reclamation`）与卫戍协议（`StrongholdProtocol`）均属于中长耗时循环任务，推荐在常驻 daemon 模式下运行（见 `maacp-daemon-ops`）。启动前先调用 `instance_status` 确认实例为 `Idle`，并用 `maa_task_schema` 核对当前 Core 版本支持的参数。

---

## 1. 生息演算（`Reclamation`）

### 1.1 参数说明（全部字段均为运行中可变 `[M]`）

| 参数 | 类型与默认 | 说明 |
|---|---|---|
| `theme` | `"Fire" \| "Tales" \| "RelaunchAnchor" = "Tales"` | 主题：沙中之火（`Fire`）、沙洲遗闻（`Tales`）、重返锚点（`RelaunchAnchor`） |
| `mode` | `0 \| 1 \| 16 \| 32 \| 48 = 0` | `Tales` 常用 `0`（无脑刷分）/ `1`（刷道具与建设）；`RelaunchAnchor` 使用 `16` / `32` / `48` |
| `tools_to_craft` | `string[] = []` | 需要自动制作的道具名称列表（如支援道具） |
| `clear_store` | `bool = false` | 是否在结算阶段自动清空商店/仓库余量 |
| `increment_mode` | `0 \| 1 = 0` | 增量操作模式（`0` 常规 / `1` 增量点击） |
| `num_craft_batches` | `int = 16` | 制作批次上限 |

> 启动前请先向用户确认当前游戏内生息演算存档是否允许被刷分流程推进，避免破坏手动规划中的高天数进度。

### 1.2 启动与监控示例

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "Reclamation",
    "params": {
      "theme": "Tales",
      "mode": 0,
      "tools_to_craft": [],
      "clear_store": false,
      "increment_mode": 0,
      "num_craft_batches": 16
    },
    "wait_s": 25
  }
}
```

- 若返回 `done: false`，循环使用 `run_wait(run_id=..., timeout_s=45, since_seq=next_seq)` 跟踪进度。
- 运行中可用 `run_update_params` 动态调整 `num_craft_batches` 或 `clear_store`：

```json
{
  "tool": "run_update_params",
  "arguments": {
    "run_id": "run_01JEXAMPLE00000000000000",
    "patch": {
      "clear_store": true,
      "num_craft_batches": 8
    }
  }
}
```

- 结束后核对 `summary.Reclamation`：`theme`、`mode`、`loops`（循环次数）、`crafted`（制作次数）。

---

## 2. 卫戍协议（`StrongholdProtocol`）

### 2.1 参数说明

| 参数 | 类型与默认 | 可变性 | 说明 |
|---|---|---|---|
| `mode` | `"score" \| "badge" = "badge"` | `[I]` | `score` 刷积分 / `badge` 刷徽章 |
| `theme` | `"Regulation" \| "Alliance" = "Regulation"` | `[I]` | 主题（仅 `mode = "badge"` 时生效） |
| `target` | `3 \| 6 = 3` | `[I]` | 目标档位 `3` 或 `6`（仅 `mode = "badge"` 时生效） |
| `runs` | `int >= 1 = 60` | `[I]` | 最大运行局数（仅 `mode = "badge"` 时生效） |
| `attempts` | `int >= 0 = 0` | `[I]` | 单目标最大尝试次数，`0` 为不限（仅 `mode = "badge"` 时生效） |

> 默认情况下 `StrongholdProtocol` 参数按不可变 `[I]` 处理，运行前可用 `maa_task_schema(type="StrongholdProtocol")` 查看 `runtime_mutable_fields`。如需改参，先 `run_stop` 再重开。

### 2.2 启动示例

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "StrongholdProtocol",
    "params": {
      "mode": "badge",
      "theme": "Regulation",
      "target": 3,
      "runs": 20,
      "attempts": 0
    },
    "wait_s": 25
  }
}
```

- 监控同上，用 `run_wait` 轮询或用只读 `device_control(commands="screenshot")` 观察局内状态。
- 结束后核对 `summary.StrongholdProtocol`：`mode`、`theme`、`wins`、`attempts`。

---

## 3. 失败与异常处理

1. **游戏内活动未开放**：`StrongholdProtocol` 属于限时玩法，若当前版本未开放，任务会找不到入口并触发 `exceeded_limits` 或 `subtask.error`。请先通过只读截图或活动日历向用户确认玩法是否开放。
2. **`KEY_TASK_MISSING` 告警**：若 Core 资源升级导致个别关键任务名变化，`summary` 中对应的计数字段（如 `loops`、`wins`）会返回 `null` 而非 `0`，这不代表任务失败，以 `summary.common.status` 与语义事件为准，同时可检查 `maa_update(component="resource", check_only=true)`。
3. **`PARAM_NOT_MUTABLE`**：尝试对 `StrongholdProtocol` 调用 `run_update_params` 修改不可变字段时会触发，改为 `run_stop` 后重新 `maa_run`。
4. **界面卡死在结算或活动引导弹窗**：先 `run_stop`，按 `maacp-device-fallback` 截图清理弹窗并 `back_to_home`，再重新启动。

---

## 4. 合规提醒

- 严禁在森空岛或鹰角官号评论区宣传 MAA；如后续衔接刷图或自定义任务，严格遵守 `maacp-policy`。
