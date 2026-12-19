---
name: maacp-box-depot-growth
description: 明日方舟干员 Box（OperBox）与仓库（Depot）扫描、查询与多格式导出、结合 prts_recommendations 分析高泛用养成缺口以及执行干员养成（OperProgress）的完整闭环指南。当用户要求"扫一下我的干员和仓库"、"导出仓库材料"、"看看优先练谁"或"帮我精二/升技能"时触发。
---

# 干员 Box、仓库导出与智能养成规划指南

【强制约束】除非用户明确要求，否则严禁使用源石碎石（Fight.stone > 0）或执行抽卡操作（GachaOnce / GachaTenTimes）。同时，`OperProgress` 会**永久消耗龙门币、作战记录、芯片与养成材料**，执行前必须向用户逐条确认计划清单！

本 Skill 全程仅依赖 MAACP 内置工具（`maa_run`、`run_wait`、`box_query`、`depot_export`、`prts_recommendations`、`item_lookup`、`ref_read`），无需任何外部 MCP。

---

## 1. 采集干员 Box 与仓库快照

### 步骤 1：识别干员 Box（`OperBox`）

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "OperBox",
    "params": {},
    "wait_s": 55
  }
}
```

若 `done: false`，用 `run_wait` 等至终态。完成后读取 `summary.OperBox`：
- `box_ref`（如 `"box_01J..."`，每设备永久保留最近 20 份）
- `owned` / `total`、`by_rarity`、`elite2`、`max_potential`

### 步骤 2：识别仓库材料（`Depot`）

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "Depot",
    "params": {},
    "wait_s": 55
  }
}
```

完成后读取 `summary.Depot`：`depot_ref`、`item_kinds`、`top`（前 10 种材料）。

---

## 2. 查询 Box 与多格式导出仓库

### 2.1 按条件查询干员 Box（`box_query`）

支持按名称、星级、最低精英阶段、拥有状态分页查询，默认自动指向该设备最新快照：

```json
{
  "tool": "box_query",
  "arguments": {
    "box_ref": "latest",
    "rarity": [6],
    "min_elite": 0,
    "owned": true,
    "limit": 50,
    "offset": 0
  }
}
```

如需查看完整原始 JSON，可用 `ref_read(uri="maa://box/latest:mumu-16384", offset=0, limit=50)` 分页读取。

### 2.2 导出仓库库存（`depot_export`）

支持 4 种内置格式：
- `arkplanner`：`@penguin-statistics/depot` 标准 JSON，便于用户自行粘贴导入网页端刷图规划器；
- `lolicon`：`{"item_id": count}` 映射，便于用户导入明日方舟工具箱（arkntools）材料计算器；
- `json`：带 `device_uuid`、`ts`、`items` 的结构化库存；
- `csv`：`item_id,name,count` 表格。

```json
{
  "tool": "depot_export",
  "arguments": {
    "depot_ref": "latest",
    "format": "arkplanner",
    "output": "inline"
  }
}
```

> 当 `inline` 响应超过 200 KB 时，MAACP 会自动落盘至 `exports/` 并返回 `path`。需要查单个材料 ID 时配合 `item_lookup(query="...")`。

---

## 3. 结合 `prts_recommendations` 制定养成优先级

调用 `prts_recommendations` 拉取 prts.plus 作业站的高频干员出场统计，传入 `box_ref: "latest"` 自动计算你的练度缺口（`box.gap`）：

```json
{
  "tool": "prts_recommendations",
  "arguments": {
    "rarity": 6,
    "box_ref": "latest",
    "limit": 10
  }
}
```

重点向用户呈现：
- `operator.name` / `role` / `rarity` / `score`、`stage_count`、`recent_stage_count`（近期活动出场热度）；
- `box.owned`、`box.elite`、`box.level`、`box.gap`（距离主流作业要求还差几阶精英化或多少等级）；
- 若按 `stage` / `category` / `activity` 筛选时返回 `FILTER_UNSUPPORTED` 告警，说明当前上游推荐数据版本不含该关联字段，MAACP 已自动忽略该条件，应如实告知用户。

---

## 4. 执行干员养成（`OperProgress`）

### 4.1 强制二次确认

在调用 `OperProgress` 之前，**必须向用户明确列出将要执行的 `plans` 列表**（每名干员的目标精英化、技能等级、专精等级），并提醒会消耗龙门币、作战记录与养成材料，获得明确同意后再执行。

### 4.2 参数严格校验规则

- `plans` 必填且每条计划对象**不得包含 schema 之外的任何额外键**，仅允许：
  - `name`（必填，非空干员名）
  - `role`（可选，枚举 `"Caster" | "Medic" | "Pioneer" | "Sniper" | "Special" | "Support" | "Tank" | "Warrior"`；**当干员名对应多个职业如阿米娅时必须显式填写 `role`**）
  - `elite`（可选，`1 | 2`）
  - `skill_level`（可选，`2..7`）
  - `skill_mastery`（可选，长度 3 的整数数组，每项 `0..3`，分别对应 1/2/3 技能目标专精等级）
- `OperProgress` 属于运行中不可变任务 `[I]`，Core 拒绝在运行中 `run_update_params`。

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "OperProgress",
    "params": {
      "plans": [
        {
          "name": "阿米娅",
          "role": "Caster",
          "elite": 2,
          "skill_level": 7,
          "skill_mastery": [0, 0, 1]
        }
      ]
    },
    "wait_s": 55
  }
}
```

完成后核对 `summary.OperProgress.plans[]` 中每项的 `done` 与 `error`。若材料不足导致某项失败，可立即结合 `depot_export` 与 `maacp-fight-planning` 规划缺失材料的刷取方案。

---

## 5. 失败与异常处理

| 异常 | 原因与处理 |
|---|---|
| `REF_NOT_FOUND` | 尚无该设备的 Box/Depot 快照，先运行 `OperBox` / `Depot` |
| `SCHEMA_INVALID`（`OperProgress`） | 检查 `plans[]` 是否混入了未定义键、`skill_level` 是否超出 `2..7`、`role` 拼写是否属于 8 个合法枚举 |
| 养成中途失败（材料/龙门币不足） | 查看 `summary.OperProgress.plans[].error` 与错误截图，告知用户所缺材料而非盲目重试 |
| 多职业干员识别歧义 | 必须补充 `role` 字段（例如阿米娅区分 `Caster` / `Warrior` / `Medic`） |

---

## 6. 合规提醒

- 引用 prts.plus 推荐数据或作业时遵守署名与不可信文本规范；严禁在森空岛或鹰角官号评论区宣传 MAA。
