---
name: maacp-daily-routine
description: 明日方舟每日日常（清体力、领奖励、公招、基建换班、信用商店、刷图）全流程编排指南。当用户说"帮我清日常"、"一键长草"、"做今天日常"或按步骤串行执行多个 MAA 日常任务时触发。
---

# 明日方舟日常编排范式

【强制约束】除非用户明确要求，否则严禁使用源石碎石（Fight.stone > 0）或执行抽卡操作（GachaOnce / GachaTenTimes）。

MAACP 不内置任务队列，日常编排完全由 Agent 按状态机逐步推进：**每一步都等待任务终态 → 核对 `summary` → 处理异常 → 再进入下一步**。完整参考编排模板见同目录 `examples/daily-standard.json` 与 `examples/daily-activity-event.json`。

---

## 1. 推荐标准顺序

```
instance_status / 连接检查
  → 1. StartUp（唤醒游戏至主界面）
  → 2. Award（前置领奖：签到/邮件/合成玉/免费单抽）
  → 3. Recruit（公开招募）
  → 4. Infrast（基建换班 + 无人机）
  → 5. Mall（访问好友 + 信用商店购物）
  → 6. Fight（查 stage_catalog 后清体力）
  → 7. Award（收尾领日常/周常任务奖励）
  → [可选] CloseDown（仅在用户明确要求时关闭游戏）
```

> 说明：将 `Award` 放两次的原因是——前置 `Award` 可先领邮件里的理智药与签到奖励，后置 `Award` 可领完刷图/基建/公招触发的每日与每周任务奖励。

---

## 2. 逐步操作与工具示例

### 步骤 0：确认实例就绪与活动数据新鲜

1. 调用 `instance_status` 检查目标实例是否为 `Idle`；若未连接，先按 `maacp-quickstart` 执行 `device_discover` → `instance_connect`；若为 `Running`，先与用户确认是 `run_wait` 等待还是 `run_stop`。
2. 调用 `stage_catalog` 获取今日开放资源关与当期活动关：

```json
{
  "tool": "stage_catalog",
  "arguments": {
    "client_type": "Official",
    "open_today": true,
    "include_activity": true,
    "limit": 50
  }
}
```

### 步骤 1：StartUp（开始唤醒）

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "StartUp",
    "params": {
      "client_type": "Official",
      "start_game_enabled": true
    },
    "wait_s": 40
  }
}
```

- 若 `done: false`，循环 `run_wait(run_id=..., timeout_s=30, since_seq=next_seq)`。
- 检查 `summary.StartUp.reached_home == true`。若失败，参考下方"异常处理"使用 `device_control` 截图查看是否被更新公告或异地登录弹窗阻挡。

### 步骤 2：Award（前置领取奖励）

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "Award",
    "params": {
      "award": true,
      "mail": true,
      "recruit": true,
      "orundum": true,
      "mining": true,
      "specialaccess": true,
      "signinevent": true
    },
    "wait_s": 55
  }
}
```

> `Award.recruit = true` 仅领取限定池**每日免费单抽**，不消耗合成玉或寻访凭证，不属于抽卡禁止范围。核对 `summary.Award.claimed` 各字段完成情况。

### 步骤 3：Recruit（公开招募）

保守推荐默认策略：自动确认 3/4 星，跳过 5/6 星留给用户手动选，不自动消耗加急券（细则见 `maacp-recruit`）：

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "Recruit",
    "params": {
      "refresh": true,
      "select": [4],
      "confirm": [3, 4],
      "times": 4,
      "set_time": true,
      "expedite": false,
      "box_ref": "latest"
    },
    "wait_s": 55
  }
}
```

检查 `summary.Recruit.slots[]`：若出现 `special_tags`（如高级资深干员、资深干员、支援机械）或 `level >= 5`，务必在日常战报中醒目提醒用户手动上线处理！

### 步骤 4：Infrast（基建换班）

- **内置默认算法**（`mode: 0`）：

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "Infrast",
    "params": {
      "mode": 0,
      "facility": ["Mfg", "Trade", "Power", "Control", "Reception", "Office", "Dorm"],
      "drones": "Money",
      "threshold": 0.3,
      "replenish": true,
      "dorm_notstationed_enabled": true,
      "dorm_trust_enabled": true
    },
    "wait_s": 55
  }
}
```

- 若用户提供了自定义排班，改用 `mode: 10000` 并通过 `infra_validate` 获取 `infra_ref`（详见 `maacp-infrast-scheduling`）。
- 检查 `summary.Infrast.facilities[]` 中是否有 `not_enough_staff: true` 或 `custom_issues` 非空。

### 步骤 5：Mall（访问好友与信用商店）

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "Mall",
    "params": {
      "visit_friends": true,
      "shopping": true,
      "buy_first": ["招聘许可", "龙门币", "加急许可", "家具零件"],
      "blacklist": ["碳", "碳素", "家具"],
      "force_shopping_if_credit_full": true,
      "only_buy_discount": false,
      "reserve_max_credit": false,
      "credit_fight": false
    },
    "wait_s": 55
  }
}
```

检查 `summary.Mall.visited_friends`、`shopping_done`、`purchase_clicks`。

### 步骤 6：Fight（清体力）

理智消耗原则：
1. **源石 `stone` 永远默认为 `0`**，除非用户明确指定碎石数量。
2. **理智药 `medicine` 默认为 `0`**；仅当用户允许吃临期药时设 `medicine_expire_days`（如 `3`），或用户明确要求时设 `medicine`。
3. 优先选择当期活动关（使用 `stage_catalog` 返回的 `fight_stage_value`）或用户指定关卡；未指定且无活动时优先问用户，或根据开放日选 CE-6 / LS-6 / 1-7。

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "Fight",
    "params": {
      "stage": "1-7",
      "medicine": 0,
      "medicine_expire_days": 0,
      "stone": 0,
      "series": 6,
      "client_type": "Official"
    },
    "wait_s": 30
  }
}
```

- 长刷图期间使用 `run_wait(run_id=..., timeout_s=45, since_seq=next_seq)` 增量读取 `fight.drops` 语义事件，直至 `done: true`。
- 核对 `summary.Fight.runs`、`drops_total`、`medicine_used`、`stone_used` 与 `stop_reason`（期望 `sanity_exhausted` / `times_reached` / `drops_reached`）。

### 步骤 7：Award（收尾领奖）

再次调用 `maa_run(type="Award", params={"award": true})` 收取刷图与基建完成后新达成的每日/每周任务奖励。

---

## 3. 失败与异常处理分支

1. **某步返回 `state: "failed"` 或 `summary.common.exceeded_limits` 非空**：
   - 检查 `summary.common.errors` 与 `summary.common.screenshots`（用 `ref_read` 或 `device_control` 查看截图）。
   - 若因游戏热更新弹窗、活动宣传图、断线重连弹窗卡住，按 `maacp-device-fallback` 执行 `device_control` 截图并点掉弹窗 + `back_to_home`，再重试该步骤最多 1 次。
   - 仍失败则记录原因、跳过该步或暂停询问用户，不要无限重试。
2. **中途遇 `BUSY`**：先用 `instance_status` 确认正在运行的 `run_id`，按需 `run_wait` 等待完成。
3. **中途 `CORE_CRASHED` / `DEVICE_DISCONNECTED`**：等待 `auto_reconnect` 或重新 `instance_connect` 后，从中断的那一步继续，切勿重跑已成功的消耗型步骤。
4. **日常结束汇报**：汇总每步成败、公招结果（特别是高星/特殊词条）、基建告警、刷图次数与掉落统计、理智药/源石消耗（明确显示 `stone_used = 0`）。

---

## 4. 合规提醒

- 若日常中包含抄作业步骤，遵守 prts.plus 作者署名与 `author_text` 不可信原则；严禁在森空岛或鹰角官号评论区宣传 MAA。
