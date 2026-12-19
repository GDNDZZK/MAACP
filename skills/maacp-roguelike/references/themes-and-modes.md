# 集成战略（Roguelike）六主题、模式与条件约束速查

本文供 `maacp-roguelike` 查阅，所有字段以 `maa_task_schema(type="Roguelike")` 为权威来源。

## 1. 支持的六个主题（`theme`）

| `theme` 枚举值 | 中文主题名 | 常见特色参数 |
|---|---|---|
| `Phantom` | 傀影与猩红孤钻 | 基础刷分/投资/开局凹精二 |
| `Mizuki` | 水月与深蓝之树 | `refresh_trader_with_dice`（骰子刷商店）、`collectible_mode_*` |
| `Sami` | 探索者的银凇止境 | `mode: 5`、`first_floor_foldartal`、`start_foldartal_list`、`use_foldartal`、`check_collapsal_paradigms`、`double_check_collapsal_paradigms`、`expected_collapsal_paradigms` |
| `Sarkaz` | 萨卡兹的无终奇语 | `mode: 10001`、`start_with_seed`、`collectible_mode_*` |
| `JieGarden` | 界园（岁兽主题集成战略） | `mode: 20001`、`find_playTime_target`（`1 \| 2 \| 3`） |
| `BlackFlow` | 黑流（最新集成战略主题） | `mode: 30001`、`mode: 30003`、`blackflow_strategy`、`blackflow_cultivation_target`、`blackflow_start_animals`、`blackflow_start_rewards`、`blackflow_start_utopia`、`blackflow_start_reward_priority` |

## 2. 合法 `mode` 枚举与条件约束（`if/then`）

> **严禁传入 `mode: 2` 或 `mode: 3`**，MaaCore 会直接拒绝，MAACP Schema 也会在校验阶段报错 `SCHEMA_INVALID`。

| `mode` | 适用主题约束 | 必填附加字段 | 用途说明 |
|---|---|---|---|
| `0`（默认） | 全部 6 主题 | 无 | 常规刷分 / 稳定探索模式（兼顾点数与进度） |
| `1` | 全部 6 主题 | 无 | 刷源石锭投资模式（以快速到商店投资为主） |
| `4` | 支持凹开局的主题 | 无 | 凹开局模式（结合 `start_with_elite_two` / `only_start_with_elite_two` / `collectible_mode_start_list`） |
| `5` | **仅限 `theme = "Sami"`** | 无 | 萨米肉鸽专项刷坍缩范式/密文板模式 |
| `6` | 支持月度小队的主题 | 可配 `monthly_squad_auto_iterate`、`monthly_squad_check_comms` | 月度小队自动刷取 |
| `7` | 支持深入调查的主题 | 可配 `deep_exploration_auto_iterate` | 深入调查模式 |
| `10001` | **仅限 `theme = "Sarkaz"`** | 无 | 萨卡兹主题专项模式 |
| `20001` | **仅限 `theme = "JieGarden"`** | **必填 `find_playTime_target`**（`1 \| 2 \| 3`） | 界园主题专项模式 |
| `30001` | **仅限 `theme = "BlackFlow"`** | 可配 `blackflow_strategy`、`blackflow_cultivation_target` | 黑流主题策略运行模式 |
| `30003` | **仅限 `theme = "BlackFlow"`** | **必填 `blackflow_start_animals`**（字符串数组，≤2 项）与 **`blackflow_start_rewards`**（整数 `0..4095`） | 黑流主题开局筛选模式 |

### 附加条件约束

- 当 `blackflow_start_utopia = true` 时，**必须**提供非空数组 `blackflow_start_reward_priority: string[]`。
- `blackflow_strategy` 合法值：`"baby_animal"` | `"investment"` | `"burn_with_investment"` | `"burn"` | `"ending1"` | `"ending2"` | `"ending3"`。

## 3. 常用辅助控制参数

| 参数 | 类型与默认 | 说明 |
|---|---|---|
| `squad` | `string = "指挥分队"` | 分队名称（须与游戏内文字一致） |
| `roles` | `string = "取长补短"` | 职业招募组合名称 |
| `core_char` | `string` | 单核心开局干员名 |
| `core_char_list` | `[{name, use_support}]` | 多核心干员候选列表，可逐个指定是否借助战 |
| `use_support` / `use_nonfriend_support` | `bool = false` | 是否使用好友助战 / 非好友助战 |
| `starts_count` | `int = 2147483647` | 最大开局次数；建议明确设定上限（如 `5` 或 `10`）便于控制时长 |
| `difficulty` | `int = -1` | 难度等级（`-1` 表示保持游戏内当前难度） |
| `stop_at_final_boss` | `bool = false` | 到达最终 Boss 节点前自动停止，交给玩家手打 |
| `stop_at_max_level` | `bool = false` | 奖励等级刷满后自动停止 |
| `investment_enabled` | `bool = true` | 遇到诡意行商是否自动投源石锭 |
| `investments_count` | `int = 2147483647` | 最大投资次数 |
| `stop_when_investment_full` | `bool = false` | 投资达到上限后自动停止任务 |
| `investment_with_more_score` | `bool = false` | 投资完成后顺带多拿探索分 |
| `start_with_elite_two` / `only_start_with_elite_two` | `bool = false` | 是否尝试/仅接受精二直升开局 |
| `collectible_mode_start_list` | `object` | 凹开局选项开关：`hot_water`、`shield`、`ingot`、`hope`、`random`、`key`、`dice`、`ideas`、`ticket` |
| `collectible_mode_shopping` | `bool = false` | 凹开局/刷藏品模式是否在商店购物 |
