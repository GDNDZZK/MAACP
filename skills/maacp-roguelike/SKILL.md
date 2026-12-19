---
name: maacp-roguelike
description: 明日方舟集成战略（Roguelike / 肉鸽）全六个主题与合法模式参数配置、条件约束检查、数小时长任务轮询监控（run_wait / return_on_event）与运行中动态调参（run_update_params）指南。当用户要求"挂肉鸽"、"刷水月/萨米/萨卡兹/界园/黑流肉鸽"、"刷投资/刷分/刷月度小队"时触发。
---

# 集成战略（Roguelike）长任务操作与监控指南

集成战略属于典型长时间运行任务（单次可达数十分钟至数小时）。**强烈建议在常驻 daemon 模式（`maacp serve` 默认 `auto` 模式）下执行**，避免 MCP 客户端会话断开导致任务中断（daemon 运维见 `maacp-daemon-ops`）。全部 6 个主题与模式对照及条件约束详见 `references/themes-and-modes.md`。

---

## 1. 启动前检查与参数准备

### 步骤 1：核对最新 Schema 与条件约束

集成战略参数较多且存在主题-模式 `if/then` 强约束，启动前可调用 `maa_task_schema(type="Roguelike")` 核对最新字段，并务必遵守：
- `mode` 仅允许 `0 | 1 | 4 | 5 | 6 | 7 | 10001 | 20001 | 30001 | 30003`（`2`、`3` 会被 Schema 直接拒收）。
- 确认 `theme` 与 `mode` 的绑定关系：
  - `mode = 5` ⇒ `theme = "Sami"`
  - `mode = 10001` ⇒ `theme = "Sarkaz"`
  - `mode = 20001` ⇒ `theme = "JieGarden"` 且必填 `find_playTime_target`（`1 | 2 | 3`）
  - `mode = 30001` ⇒ `theme = "BlackFlow"`
  - `mode = 30003` ⇒ `theme = "BlackFlow"` 且必填 `blackflow_start_animals`（≤2 项）与 `blackflow_start_rewards`（`0..4095`）
  - `blackflow_start_utopia = true` ⇒ 必填非空 `blackflow_start_reward_priority`
- 启动前向用户确认**不会意外覆盖用户手打到一半的肉鸽存档**。

### 步骤 2：启动 `Roguelike` 任务

示例 A：萨卡兹肉鸽常规刷分 + 投资（满投资或达目标局数自动停）：

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "Roguelike",
    "params": {
      "theme": "Sarkaz",
      "mode": 0,
      "squad": "指挥分队",
      "roles": "取长补短",
      "core_char": "维什戴尔",
      "use_support": false,
      "starts_count": 5,
      "difficulty": -1,
      "stop_at_final_boss": false,
      "stop_at_max_level": true,
      "investment_enabled": true,
      "investments_count": 100,
      "stop_when_investment_full": false
    },
    "wait_s": 20
  }
}
```

示例 B：界园肉鸽指定模式（`mode = 20001`）：

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "Roguelike",
    "params": {
      "theme": "JieGarden",
      "mode": 20001,
      "find_playTime_target": 1,
      "starts_count": 10
    },
    "wait_s": 20
  }
}
```

---

## 2. 长时间运行监控范式

`maa_run` 通常在 `wait_s` 到期后返回 `done: false` 与 `run_id`。后续按需使用 `run_wait` 监控：

### 方式 1：常规分段轮询（推荐）

```json
{
  "tool": "run_wait",
  "arguments": {
    "run_id": "run_01JEXAMPLE00000000000000",
    "timeout_s": 45,
    "since_seq": 15,
    "max_events": 50,
    "return_on_event": false
  }
}
```

- 每次将返回的 `next_seq` 作为下一次的 `since_seq`，避免重复读取旧事件。
- 若只需快速汇报当前进度而不阻塞，传 `timeout_s: 0` 立即读取快照 `progress`（或调用 `instance_status`）。

### 方式 2：事件驱动监控（`return_on_event: true`）

当用户希望"一旦遇到特殊节点、坍缩范式、报错或满投资立刻告诉我"时，设 `return_on_event: true`，收到任一新语义事件即刻返回，便于 Agent 及时介入或调参。

### 方式 3：运行中查看游戏画面

在 `Running` 状态下，调用只读 `device_control` 截图可获取任务缓存帧（`cached: true`），不会触发 `BUSY` 也不会打断肉鸽运行：

```json
{
  "tool": "device_control",
  "arguments": {
    "instance_id": "mumu-16384",
    "commands": "screenshot 1280"
  }
}
```

---

## 3. 运行中动态调参（`run_update_params`）

`Roguelike` 的**全部参数均为运行中可变 `[M]`**！用户在中途要求"打完这一把就停"、"停在关底 Boss 前让我手打"、"关闭投资"或"改到投资满就停"时，无需重启任务，直接调用 `run_update_params`：

```json
{
  "tool": "run_update_params",
  "arguments": {
    "run_id": "run_01JEXAMPLE00000000000000",
    "patch": {
      "stop_at_final_boss": true,
      "stop_when_investment_full": true
    }
  }
}
```

若用户要求立刻终止，调用 `run_stop(run_id=..., timeout_s=15)`，并回报已落盘的部分 `summary.Roguelike`。

---

## 4. 解读 `summary.Roguelike`

任务结束或中断后，整理以下核心指标汇报给用户：
- `theme` / `mode`：执行的主题与模式；
- `explorations`：累计开局探索次数；
- `battles_won` / `battles_lost`：战斗胜/负场次；
- `abandoned`：主动放弃重开次数；
- `invest_times` / `invest_full`：源石锭投资次数与是否已投满；
- `nodes`：经过的节点统计（`trader`、`safehouse`、`encounter`、`combat`、`emergency`、`dreadful_foe`）；
- `collapsal_paradigms`（萨米）：触发/检测到的坍缩范式列表；
- `routing_restarts`：路线识别异常触发的重启次数；
- `blackflow`（黑流）：`status` 与 `rewards[]`。

---

## 5. 失败与异常处理

| 异常 | 原因与处理 |
|---|---|
| `SCHEMA_INVALID` | 常见原因：使用了非法 `mode`（如 `2`/`3`）或未满足 `if/then` 必填项。核对 `references/themes-and-modes.md` 修正后重试 |
| `routing_restarts` 频繁上升或长期无战斗进展 | 用只读 `device_control(commands="screenshot")` 看画面，若卡在未识别弹窗/活动提示，先 `run_stop`，清理弹窗并 `back_to_home` 后重开 |
| `CORE_CRASHED` | `auto_reconnect` 会自动重建 worker 并恢复 `Idle`，但 run 不会自动续跑；告知用户已跑进度后询问是否重新发起 `maa_run` |
| `SET_PARAMS_FAILED` | `AsstSetTaskParams` 拒绝修改；先 `run_wait(timeout_s=0)` 确认 run 是否已刚结束（`RUN_NOT_ACTIVE`），必要时 `run_stop` 后重开 |

---

## 6. 合规提醒

- 肉鸽不消耗理智与源石；但若后续衔接刷图/自定义任务，严格遵守 `maacp-policy`；严禁在森空岛或鹰角官号评论区宣传 MAA。
