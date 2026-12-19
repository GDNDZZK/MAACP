# `maa-infra.schema.json` 基建排班 Schema 编写参考

本文档对照 `src/maacp/vendor/maa-infra.schema.json`（Draft-07）与 `infra_validate` 语义规则，供 `maacp-infrast-scheduling` 生成与修复排班 JSON 时查阅。也可通过 `ref_read(uri="maa://schema/infra")` 查看完整 Schema。

## 1. 顶层结构

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `title` | `string` | 否 | 排班方案标题 |
| `description` | `string` | 否 | 方案说明 |
| `plans` | `Plan[]` | **是** | 班次数组（`infra_validate` 要求非空） |

## 2. 单个班次 `plans[i]`

| 字段 | 类型 | 必填 | 约束与说明 |
|---|---|---|---|
| `name` | `string` | 否 | 班次名称（如 `"一班"`、`"早班"`） |
| `description` | `string` | 否 | 班次说明 |
| `period` | `[HH:MM, HH:MM][]` | 否 | 生效时间段数组；每个元素为 2 元组，正则 `^([0-1]?[0-9]\|2[0-3]):[0-5][0-9]$`。**不同班次的时间段不可重叠** |
| `duration` | `number` | 否 | 预留字段（持续时长） |
| `Fiammetta` | `object` | 否 | 若提供，**必须同时包含** `enable: bool`、`target: string`（干员名）、`order: "pre" \| "post"` |
| `drones` | `object` | 否 | `enable: bool`、`room: "trading" \| "manufacture"`、`index: 0..9`、`rule: string`（如 `"all"`）、`order: "pre" \| "post"` |
| `rooms` | `object` | **是** | 各设施配置对象 |

## 3. `rooms` 设施键与房间数上限

| 设施键名 | 对应 `Infrast.facility` | `maxItems` | 房间配置类型 |
|---|---|---|---|
| `control` | `"Control"` | `1` | `roomConfig` |
| `meeting` | `"Reception"` | `1` | `roomConfig` |
| `hire` | `"Office"` | `1` | `roomConfig` |
| `training` | `"Training"` | `1` | `abRoomConfig`（`operatorsA` 协助位 / `operatorsB` 受训位 / `skip`） |
| `recycle` | `"Recycle"` | `1` | `roomConfig`（2 格无差别槽位，`product` 无效） |
| `manufacture` | `"Mfg"` | `9` | `roomConfig` |
| `trading` | `"Trade"` | `9` | `roomConfig` |
| `power` | `"Power"` | `9` | `roomConfig` |
| `dormitory` | `"Dorm"` | `4` | `roomConfig` |

### 3.1 缺省键、空数组与 `skip` 的重要语义区别

1. **省略某个设施键**（如 `rooms` 中不写 `dormitory`）：该设施回退使用 MAA **默认算法**换班。
2. **显式写为空数组 `[]`**（如 `"meeting": []`）：**整个设施保持不变、不换班**（与省略键完全不同！）；但设施级动作（会客室线索交流、训练室继续专精）仍会正常执行。
3. **设施数组长度少于实际房间数**：从第一个未配置的房间起停止该设施后续房间的换班，并触发一次设施级未配置提示。
4. **单房间 `skip: true`**：跳过该房间的干员更换与产物切换；无人机加速和设施级动作不受影响。
5. **单房间既无 `operators`/`candidates` 也无 `autofill`/`use_operator_groups`**：该房间保持原状不换班。

## 4. `roomConfig` 字段详解

| 字段 | 类型 | 约束与说明 |
|---|---|---|
| `operators` | `string[]` | 干员名单，`maxItems: 5`；必须使用与客户端语言一致的准确干员名 |
| `candidates` | `string[]` | 备选干员池：跳过已在其他设施工作的干员；生产设施跳过心情低于阈值的干员；**宿舍仅跳过满心情干员**（未满心情包括已在当前宿舍休息的干员均可保留） |
| `use_operator_groups` | `boolean` | 为 `true` 时将 `operators` 解释为干员分组名 |
| `sort` | `boolean` | 按 `operators` 所列顺序依次排序进驻 |
| `skip` | `boolean` | 跳过本房间换人与产物切换 |
| `autofill` | `boolean` | 用默认算法自动补齐本房间空位 |
| `product` | `string` | 制造站/贸易站产物枚举（区分大小写！）：<br>• `"Battle Record"`（作战记录）<br>• `"Pure Gold"`（赤金）<br>• `"Dualchip"`（双芯片）<br>• `"Originium Shard"`（源石碎片）<br>• `"LMD"`（龙门币）<br>• `"Orundum"`（合成玉） |

## 5. `abRoomConfig`（训练室 `training` 专用）

继承 `roomConfig`，但仅 `skip`、`operatorsA`、`operatorsB` 生效：
- `operatorsA`：协助位（教官）候选列表，排除正在其他设施工作或心情低于阈值的干员。
- `operatorsB`：受训位候选列表，取游戏选择列表中首个符合条件（精二且存在未专三技能）的干员；正在专精期间受训位锁定，仅更换协助位。排班仅负责进驻，不自动开始新的专精训练。
