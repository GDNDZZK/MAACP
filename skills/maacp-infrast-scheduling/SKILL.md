---
name: maacp-infrast-scheduling
description: 明日方舟基建换班（Infrast）与自定义排班生成、校验纠错与执行闭环指南：涵盖自然语言需求转排班 JSON、infra_validate 纠错循环、Infrast mode=0/10000/20000 执行以及 CustomInfrast 结果复核。当用户要求"写一套 243/153 基建排班"、"按排班表换班"、"配菲亚梅塔/无人机/训练室"时触发。
---

# 基建排班生成、校验与执行指南

本 Skill 覆盖从自然语言基建需求到合法排班 JSON、经 `infra_validate` 纠错后通过 `maa_run(type="Infrast")` 执行并复核结果的完整闭环。Schema 字段速查见 `references/infra-schema-guide.md`，可直接参考 `examples/` 下三份通过 `maa-infra.schema.json` 校验的模板。

---

## 1. 模式选择（`Infrast.mode`）

| `mode` | 含义 | 适用场景 |
|---|---|---|
| `0`（默认） | MAA 内置单设施最优算法 | 日常省心换班，无需维护排班 JSON |
| `10000` | 自定义排班模式（需 `infra_ref` / `infra_json` / `filename` + `plan_index`） | 243/153 精确轮班、控制中枢彩虹/岁家/深海体系、菲亚梅塔与无人机定时加速 |
| `20000` | 自定义排班（部分高级轮换扩展） | 用户显式要求时使用，先用 `maa_task_schema(type="Infrast")` 确认参数 |

> 注意：`facility`、`filename`、`plan_index`、`infra_ref`、`infra_json` 均为运行中不可变字段 `[I]`/`[X]`；`mode`、`drones`、`threshold`、`replenish`、`fiammetta_targets` 等可在运行中用 `run_update_params` 调整。

---

## 2. 自定义排班四步闭环流程

### 步骤 1：核对用户干员 Box（避免写出未拥有的干员）

先调用 `box_query` 检查用户拥有的关键基建干员（如巫恋、但书、龙舌兰、菲亚梅塔、红云、清流、温蒂、森蚺、令、夕等）：

```json
{
  "tool": "box_query",
  "arguments": {
    "box_ref": "latest",
    "names": ["菲亚梅塔", "巫恋", "但书", "龙舌兰", "能天使", "德克萨斯", "拉普兰德"],
    "owned": true
  }
}
```

同时向用户确认基建布局（243 / 153 / 333）、制造站产物（作战记录 / 赤金 / 源石碎片）、是否使用菲亚梅塔与无人机目标设施。

### 步骤 2：生成排班 JSON 并跑 `infra_validate` 纠错循环

按 `references/infra-schema-guide.md` 编写排班 JSON（也可从 `examples/243-three-shift.json`、`examples/153-gold-exp.json` 或 `examples/fiammetta-drones-training.json` 改造），立即调用 `infra_validate` 校验：

```json
{
  "tool": "infra_validate",
  "arguments": {
    "json": {
      "title": "示例243排班",
      "description": "白班与夜班双班轮换",
      "plans": [
        {
          "name": "白班",
          "period": [["08:00", "20:00"]],
          "drones": {
            "enable": true,
            "room": "trading",
            "index": 1,
            "rule": "all",
            "order": "pre"
          },
          "rooms": {
            "control": [{"operators": ["阿米娅", "凯尔希", "陈", "星熊", "诗怀雅"]}],
            "trading": [
              {"operators": ["但书", "龙舌兰", "巫恋"], "product": "LMD"},
              {"operators": ["能天使", "德克萨斯", "拉普兰德"], "product": "LMD"}
            ],
            "manufacture": [
              {"operators": ["红云", "稀音", "帕拉斯"], "product": "Battle Record"},
              {"operators": ["清流", "森蚺", "温蒂"], "product": "Pure Gold"},
              {"operators": ["砾", "夜烟", "斑点"], "product": "Pure Gold"},
              {"operators": ["白面鸮", "赫默", "梅尔"], "product": "Battle Record"}
            ],
            "power": [
              {"operators": ["澄闪"]},
              {"operators": ["雷蛇"]},
              {"operators": ["格雷伊"]}
            ],
            "meeting": [{"autofill": true}],
            "hire": [{"autofill": true}],
            "dormitory": [
              {"autofill": true},
              {"autofill": true},
              {"autofill": true},
              {"autofill": true}
            ]
          }
        }
      ]
    }
  }
}
```

**纠错循环**：
- 若返回 `valid: false`：逐条读取 `errors: [{pointer, message}]`（JSON Schema 路径与语义错误，例如 `period` 格式非 `HH:MM`、时间段重叠、`product` 枚举拼写错误、`Fiammetta` 缺少必填 `order` 等），修正后重新调用 `infra_validate` 直到 `valid: true`。
- 检查 `warnings[]`：若提示某个干员名不在 `battle_data.json` 中（通常是错别字或繁体/异格名不符），立刻核对并修正干员名。
- 校验通过后会返回 `infra_ref`（如 `"infra_01J..."`）与 `plans: [{index, name, period, facilities}]`。完整 JSON 也可通过 `ref_read(uri="maa://infra/<infra_ref>")` 回看。

### 步骤 3：使用 `infra_ref` 执行 `Infrast`（`mode: 10000`）

```json
{
  "tool": "maa_run",
  "arguments": {
    "instance_id": "mumu-16384",
    "type": "Infrast",
    "params": {
      "mode": 10000,
      "facility": ["Mfg", "Trade", "Power", "Control", "Reception", "Office", "Dorm"],
      "infra_ref": "infra_01JEXAMPLE00000000000000",
      "plan_index": 0,
      "threshold": 0.3,
      "replenish": true,
      "dorm_notstationed_enabled": true,
      "dorm_trust_enabled": true,
      "reception_message_board": true,
      "reception_clue_exchange": true,
      "reception_send_clue": true
    },
    "wait_s": 55
  }
}
```

> 若使用训练室（`training`）与自动续训，把 `"Training"` 加入 `facility` 并按需开启 `continue_training: true`；若使用加工站/宿舍信赖/回收站，加入对应设施名（`"Processing"` / `"Recycle"` / `"AssistantChange"`）。

### 步骤 4：复核 `summary.Infrast` 结果

任务完成后（必要时通过 `run_wait` 等待至终态），重点核对 `summary.Infrast`：
- `plan_index`：实际执行的班次索引；
- `facilities[]`：逐设施检查 `facility`、`index`、`product`：
  - `not_enough_staff: true`：某房间可用干员不足，建议为该房间补充 `candidates` 备选池或改开 `autofill: true`；
  - `kept_unchanged_reason`：该房间为何保持原状（例如设了 `skip: true`、空数组 `[]`、或未写任何排班意图）；
  - `custom_issues[]`：来自 `CustomInfrast*` 的自定义排班异常（如指定干员心情低于阈值或正在其他设施上班）；
- `dorm_double_confirms`：宿舍二次确认次数（通常说明存在进驻冲突或刚撤下干员）。

---

## 3. 常见失败与异常处理

| 异常 | 原因 | 解决方法 |
|---|---|---|
| `SCHEMA_INVALID` | 直接传 `infra_json` 或 `infra_validate` 失败 | 先跑 `infra_validate`，根据 `errors[].pointer` 定位具体字段修正 |
| 某房间没有换人 | 设施数组长度小于实际房间数、写成了空数组 `[]`，或房间对象既无 `operators`/`candidates` 也无 `autofill` | 核对 `references/infra-schema-guide.md` 中关于空数组 vs 缺省键的语义差异 |
| 训练室干员没换上去 | `operatorsB`（受训位）要求精二且至少有一个技能未专三，或训练进行中受训位已锁定 | 确认目标干员状态；训练进行中仅可更换协助位 `operatorsA`，启动专精仍需手动点击或按游戏状态操作 |
| 干员名未被识别 | OCR 语言与干员名不匹配或异格名写法有误 | 核对 `infra_validate` 的 `warnings`，按客户端语言填写准确干员名 |

---

## 4. 合规提醒

- 如需在换班后继续刷图，严禁未经用户明确要求设置 `Fight.stone > 0`；严禁在森空岛或鹰角官号评论区宣传 MAA。
