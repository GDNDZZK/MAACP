---
name: maacp-recruit
description: 明日方舟公开招募（Recruit）参数配置、Tag 组合策略、招聘许可保留、加急控制以及结合干员 Box 快照解读 NEW/MAX 潜能叠加结果的指南。当用户要求"做公招"、"刷公招词条"、"只自动招 3-4 星，高星提醒我"时触发。
---

# 公开招募（Recruit）策略与操作指南

本 Skill 帮助 Agent 安全编排 `Recruit` 任务，既能自动化低星招募、避免浪费高星词条，又能利用 MAACP 内置的 Box 潜能叠加自动标注 `NEW`（未拥有）与 `MAX`（满潜）。详细 Tag 规则与组合策略见 `references/tag-strategy.md`。

---

## 1. 标准执行流程

### 步骤 1：检查或更新 Box 快照（用于 NEW/MAX 叠加）

`Recruit` 支持 MAACP 扩展参数 `box_ref: "latest"`（默认也会尝试使用该设备最新 Box）。若用户从未识别过干员 Box 或刚抽完卡，可先确认已有快照：

```json
{
  "tool": "box_query",
  "arguments": {
    "box_ref": "latest",
    "owned": true,
    "limit": 10
  }
}
```

若返回 `REF_NOT_FOUND` 且用户希望叠加未拥有/满潜标记，可先跑一次 `maa_run(type="OperBox", params={})`。

### 步骤 2：核对任务参数并执行 `Recruit`

保守默认策略（强烈推荐）：
- `refresh: true`：仅 3 星组合时自动刷新词条；
- `select: [4]`：自动勾选 4 星词条组合（3 星不强制点 Tag，避免误点）；
- `confirm: [3, 4]`：仅自动确认 3 星与 4 星，**不把 `5`、`6` 放入 `confirm`**，遇到资深/高资/5星必出组合时跳过并回报给用户手动决定；
- `expedite: false`：除非用户明确要求消耗加急许可，否则不开加急。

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
      "level3_recruitment_permit_reserve": 0,
      "first_tags": [],
      "extra_tags_mode": 0,
      "times": 4,
      "set_time": true,
      "expedite": false,
      "preserve_tags": ["高级资深干员", "资深干员", "支援机械"],
      "box_ref": "latest",
      "server": "CN"
    },
    "wait_s": 55
  }
}
```

> 如需动态调整参数：`Recruit` 的全部 Core 参数均为运行中可变 `[M]`，仅扩展字段 `box_ref` 为不可变 `[X]`。运行中可用 `run_update_params` 调整 `times` 或 `expedite`。

### 步骤 3：解读 `summary.Recruit` 与 Box 叠加结果

任务完成后，逐槽位检查 `summary.Recruit.slots[]`：

- `index`：招募槽位编号；
- `tags[]`：识别到的 5 个词条；
- `level`：最高可锁定星级；
- `combos[]`：命中的词条组合列表，其中 `opers[].box` 包含 MAACP 自动叠加的干员持有信息：
  - `mark: "NEW"` → `owned == false`（尚未拥有的新干员，优先提醒用户！）
  - `mark: "MAX"` → `potential == 6`（已满潜，黄票/绿票价值清晰）
  - `mark: null` → 已拥有但未满潜（含 `elite` 与 `potential` 数值）
- `special_tags[]`：命中特殊词条（如 `高级资深干员`、`资深干员`、`支援机械`）——**必须在回复中重点置顶告知用户！**
- `preserved_tag`：触发 `preserve_tags` 被保留的词条；
- `refreshed`：该槽位刷新次数；
- `confirmed` / `expedited` / `skipped_reason`：是否已确认招募、是否加急、跳过原因；
- `permits_left`：剩余招聘许可提示。

---

## 2. 常见用户需求参数速查

| 用户需求 | 推荐关键参数配置 |
|---|---|
| 日常保底自动招（最安全） | `refresh: true, select: [4], confirm: [3, 4], times: 4, expedite: false` |
| 保留至少 10 张招聘许可给高星/周常 | `level3_recruitment_permit_reserve: 10`（招聘许可 ≤ 10 时不再自动确认 3 星） |
| 只识别不点击（纯算 Tag + 看 NEW/MAX） | `refresh: false, select: [], confirm: [], times: 4` |
| 狂刷加急清公招票（须先确认用户授权） | `expedite: true, expedite_times: 10, times: 10, confirm: [3, 4]` |
| 想保住小车（支援机械）自己手动点 3h50m | `preserve_tags: ["高级资深干员", "资深干员", "支援机械"]` |

---

## 3. 失败与异常处理

1. **招聘许可不足（`RecruitNoPermit`）或触发保留阈值（`RecruitPermitReserved`）**：属于正常提前结束，向用户汇报剩余许可数与已完成槽位数即可。
2. **OCR 识别异常（`RecruitError`）**：查看 `summary.common.errors` 与错误截图；常见原因是模拟器分辨率过低或游戏字体/滤镜影响，必要时参考 `maacp-troubleshooting`。
3. **高星词条被跳过**：这是预期保护行为！向用户清晰列出槽位编号、识别到的 5 个词条、可组合出的干员列表及 `NEW/MAX` 标记，由用户决定下一步操作。
4. **`REPORT_NOT_SUPPORTED` 告警**：不要启用 `report_to_penguin` / `report_to_yituliu`，保持默认值 `false`。

---

## 4. 合规提醒

- 公招属于游戏内普通招募，不消耗源石或寻访凭证；但若用户后续涉及抽卡/寻访需求，务必严格遵守 `maacp-policy`。
- 严禁在森空岛或鹰角官号评论区宣传 MAA。
