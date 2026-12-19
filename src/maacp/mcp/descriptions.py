# SPDX-License-Identifier: AGPL-3.0-only
"""Centralized MCP tool and resource descriptions.

Strictly aligned with MCP_SPEC.md §0.3, §2–§9.
All mandatory safety policy sentences are imported directly from `maacp.tasks.policy`
and MUST NOT be hand-copied.
"""

from __future__ import annotations

from maacp.tasks.policy import (
    POLICY_DEVICE_CONTROL,
    POLICY_STONE_GACHA,
    POLICY_UNTRUSTED_AUTHOR_TEXT,
)

# ---------------------------------------------------------------------------
# Group A: Device & Instance (5 tools)
# ---------------------------------------------------------------------------

DESC_DEVICE_DISCOVER: str = (
    "发现本机可用的 ADB 设备、Android 模拟器（MuMu12、雷电、BlueStacks、夜神、逍遥、"
    "Waydroid、Redroid、PlayCover）与真机，并返回推荐的连接配置（config / touch_mode / extras）、"
    "已安装 MaaCore 的可用连接配置名列表及安装状态。不会自动执行 `adb connect`。"
)

DESC_INSTANCE_CONNECT: str = (
    "连接指定设备或模拟器并初始化独立的 MaaCore worker 子进程，进入 Idle 状态。"
    "同一 instance_id 重复连接同一地址幂等返回当前状态；连接其他地址返回 INSTANCE_EXISTS。"
    "支持 MuMu12 / 雷电等 extras 加速截图与自动重连。"
)

DESC_INSTANCE_DISCONNECT: str = (
    "断开指定实例连接并回收其 MaaCore worker 子进程。"
    "实例处于 Running 时，force=false 返回 BUSY{run_id}，force=true 会先调用 run_stop 再断开。"
    "forget=true 会同时从实例注册表移除该实例记录。"
)

DESC_INSTANCE_STATUS: str = (
    "查询 MaaCore / 资源 / 活动数据安装状态，以及全部或指定实例的状态"
    "（Disconnected / Idle / Running）、运行中的任务摘要、断连原因、worker 进程状态、"
    "最近截图尺寸与最新 Box/Depot 引用（latest_refs）。"
)

# Verbatim per MCP_SPEC.md §2.5 (uses POLICY_DEVICE_CONTROL from maacp.tasks.policy)
DESC_DEVICE_CONTROL: str = (
    "手机/模拟器兜底操作工具，一次调用可执行多行命令。"
    "click / back_to_home / screenshot 使用 MaaCore 原生接口；"
    "swipe / key / type 复用实例已连接的 ADB 通道。"
    "实例 Running 时只允许 screenshot（返回任务缓存帧）与 wait，"
    "含写操作的整批命令会被整体拒绝并返回 BUSY。"
    "坐标默认使用你最近一次从本工具拿到的截图的像素坐标。\n"
    f"{POLICY_DEVICE_CONTROL}\n"
    "DSL 语法（每行一条，≤50行，# 为注释）：click <x> <y> | "
    'swipe <x1> <y1> <x2> <y2> [duration_ms] | key <name|keycode> | type "<text>" | '
    "wait <ms> | back_to_home | screenshot [max_side]（最多4张）。"
)

# ---------------------------------------------------------------------------
# Group B: MAA Tasks (2 tools)
# ---------------------------------------------------------------------------

DESC_MAA_TASK_SCHEMA: str = (
    "查询 MaaCore 20 类任务的完整参数 JSON Schema（Draft 2020-12）、运行中可变字段"
    "（runtime_mutable_fields）、不可变字段（immutable_fields）、MAACP 扩展字段"
    "（maacp_extensions）、示例与注意事项。传入 type='*' 获取全部 20 类任务的索引。\n"
    f"{POLICY_STONE_GACHA}"
)

# Verbatim opening paragraph per MCP_SPEC.md §3.2 (uses POLICY_STONE_GACHA)
DESC_MAA_RUN: str = (
    "在指定实例上执行一个 MaaCore 任务（20 类之一）。每次只执行一个任务；"
    "实例 Running 时返回 BUSY。参数结构用 maa_task_schema 获取。"
    "wait_s 内完成则直接返回结构化 summary，否则返回 run_id，用 run_wait 继续等待。\n"
    f"{POLICY_STONE_GACHA}"
)

# ---------------------------------------------------------------------------
# Group C: Run Control (3 tools)
# ---------------------------------------------------------------------------

DESC_RUN_WAIT: str = (
    "轮询或长轮询指定 run_id 的执行进度、增量语义事件与终态 summary。"
    "timeout_s=0 立即返回当前状态；return_on_event=true 在收到任一新语义事件时提前返回；"
    "since_seq 用于按游标增量拉取事件；include_raw=true 附带原始 AsstMsg（截断）。"
    "run 结束后在保留期内仍可查询。"
)

DESC_RUN_STOP: str = (
    "停止运行中的任务（调用 AsstStop 并等待 TaskChainStopped / AllTasksCompleted），"
    "返回终态与已收集的部分 summary。若任务已结束则幂等返回终态；"
    "超时返回 TIMEOUT（任务仍在后台终止，可继续 run_wait）。"
)

DESC_RUN_UPDATE_PARAMS: str = (
    "在任务 Running 期间热更新允许修改的参数（runtime_mutable_fields）。"
    "服务端将 patch 深合并到当前有效参数、执行完整 Schema 校验并拒绝不可变字段"
    "（PARAM_NOT_MUTABLE），随后以完整合并参数下发 AsstSetTaskParams。"
    "也是 SingleStep 持续推送单步作战指令的主要方式。"
)

# ---------------------------------------------------------------------------
# Group D: prts.plus (8 tools) — all include POLICY_UNTRUSTED_AUTHOR_TEXT
# ---------------------------------------------------------------------------

DESC_PRTS_SEARCH: str = (
    "按关卡、关键词、包含/排除干员或上传者搜索 prts.plus 作业站作业卡片。"
    "自动对关卡进行 canonical stageId 归一化并二次校验匹配；传入 box_ref 可计算干员匹配度"
    "（fit: full / one_missing / partial / none）并排序筛选。"
    "stage / keyword / operators / uploader_id 至少提供一项。\n"
    f"{POLICY_UNTRUSTED_AUTHOR_TEXT}"
)

DESC_PRTS_GET: str = (
    "按作业短码（prts://<id>、maa://<id>、纯数字或作业页 URL）获取 prts.plus 完整作业，"
    "自动执行纯白名单校验与 v2→v3 模组迁移，校验通过后登记为 copilot_ref 供 Copilot 任务使用。"
    "可选附带 Box 匹配评分与前 200 条 actions（完整正文请用 maa://copilot/{ref} 或 ref_read）。\n"
    f"{POLICY_UNTRUSTED_AUTHOR_TEXT}"
)

DESC_PRTS_SET_SEARCH: str = (
    "按关键词或创建者搜索 prts.plus 作业集（神秘代码集合），返回作业集短码（prts://s<id>）、"
    "成员数量与作者元信息。\n"
    f"{POLICY_UNTRUSTED_AUTHOR_TEXT}"
)

DESC_PRTS_SET_GET: str = (
    "获取 prts.plus 作业集详情，可选批量解析成员作业卡片（resolve_members）与 Box 匹配评分；"
    "设置 materialize=true 可逐条校验并落盘为 copilot_refs（单次最多 30 个），"
    "直接用于 Copilot.copilot_list 或 ParadoxCopilot.list。\n"
    f"{POLICY_UNTRUSTED_AUTHOR_TEXT}"
)

DESC_PRTS_RECOMMENDATIONS: str = (
    "获取 prts.plus 干员使用率推荐榜（本地缓存 1 小时），支持按干员名、职业、星级、关卡类别、"
    "活动或关卡进行本地筛选；传入 box_ref 可自动计算当前干员练度缺口（box.gap）。\n"
    f"{POLICY_UNTRUSTED_AUTHOR_TEXT}"
)

DESC_PRTS_COMMENTS: str = (
    "读取指定 prts.plus 作业的评论与回复（已清洗控制字符并截断），"
    "用于排查作业翻车原因或替换备选作业。\n"
    f"{POLICY_UNTRUSTED_AUTHOR_TEXT}"
)

DESC_PRTS_STAGE_RESOLVE: str = (
    "将关卡代号（如 1-7、H12-4、CE-6）、关卡名（如 暴君）或 levelId 归一化为 prts.plus "
    "canonical stage_id，遇到重名活动或普通/磨难歧义时返回候选列表。\n"
    f"{POLICY_UNTRUSTED_AUTHOR_TEXT}"
)

DESC_PRTS_USER: str = (
    "按 user_id 精确查询或按 user_name 搜索 prts.plus 作业站用户信息（二选一）。\n"
    f"{POLICY_UNTRUSTED_AUTHOR_TEXT}"
)

# ---------------------------------------------------------------------------
# Group E: Toolbox (8 tools)
# ---------------------------------------------------------------------------

DESC_COPILOT_VALIDATE: str = (
    "对自动抄作业 / 保全派驻（kind=sss）/ 悖论模拟（kind=paradox）JSON 执行纯白名单安全校验、"
    "结构上限检查与 v2→v3 模组自动迁移（copilot_ref / json / path 三选一）。"
    "校验通过时登记为 copilot_ref；valid=false 属于正常返回结果而非工具错误。"
)

DESC_INFRA_VALIDATE: str = (
    "使用 MAA 官方 maa-infra.schema.json 与语义规则校验自定义基建排班 JSON"
    "（json / path / infra_ref 三选一），检查 plans 非空、设施名合法、period 时间不重叠、"
    "同班干员冲突与干员名存在性；校验通过后登记为 infra_ref 供 Infrast(mode=10000) 使用。"
)

DESC_DEPOT_EXPORT: str = (
    "将仓库快照（depot_ref 支持具体 ref、'latest' 或 'latest:<instance_id>'）导出为 "
    "arkplanner（企鹅物流刷图规划器）、lolicon（arkntools）、json 或 csv 格式。"
    "inline 模式超过 200 KB 时自动落盘到 exports/ 并返回文件路径。"
)

DESC_BOX_QUERY: str = (
    "按干员名、星级、最低精英阶段与拥有状态分页查询干员 Box 快照"
    "（box_ref 支持具体 ref、'latest' 或 'latest:<instance_id>'）。"
)

DESC_STAGE_CATALOG: str = (
    "查询合并本地 stages.json、StageActivityV2.json 与内置资源关开放日表的关卡目录，"
    "按目标服务器时区（04:00 日切）实时计算 open_now，"
    "并返回可直接填入 Fight.stage 的 fight_stage_value。"
)

DESC_ITEM_LOOKUP: str = (
    "基于本地 MaaResource 的 item_index.json 按材料 ID、名称或别名模糊检索物品，"
    "返回 item_id 与名称，用于配置 Fight.drops 掉落目标。"
)

DESC_MAA_UPDATE: str = (
    "检查或后台安装/热更新 MaaCore、MaaResource 与活动数据（支持 GitHub 与 Mirror酱）。"
    "check_only=true 同步返回版本对比与当前更新进度；"
    "check_only=false 在无 Running 实例时启动后台更新并返回 op_id"
    "（有运行中任务时返回 UPDATE_BLOCKED）。"
)

DESC_REF_READ: str = (
    "为不支持 MCP Resources 的客户端提供统一的 maa:// 资源分页读取通道。"
    "对 JSON 数组型资源（如 Box、Depot、关卡目录、作业 actions 等）按条目分页，"
    "对文本类资源（日志、事件流、Skills、策略文档等）按行分页。"
)

# ---------------------------------------------------------------------------
# Resource descriptions (MCP_SPEC.md §9)
# ---------------------------------------------------------------------------

RES_DESC_POLICY: str = "MAACP 强制安全约束（碎石/抽卡禁令）与不可信第三方作者文本规则。"
RES_DESC_ABOUT: str = "MAACP 许可证（AGPL-3.0-only）、源码仓库、MAA 官方链接、免责声明与 ToS 要点。"
RES_DESC_SCHEMA_TASK: str = (
    "指定 MaaCore 任务类型的 JSON Schema（Draft 2020-12，与 maa_task_schema 一致）。"
)
RES_DESC_SCHEMA_COPILOT: str = "MAACP 自动抄作业（Copilot / ParadoxCopilot）白名单 JSON Schema。"
RES_DESC_SCHEMA_SSS: str = "MAACP 保全派驻作业（SSSCopilot）白名单 JSON Schema。"
RES_DESC_SCHEMA_INFRA: str = "MAA 自定义基建排班 JSON Schema（maa-infra.schema.json）。"
RES_DESC_STAGES: str = "合并后的明日方舟全量关卡目录（支持 ?client_type= 参数）。"
RES_DESC_STAGES_TODAY: str = "按服务器 04:00 日切计算的当前开放关卡列表。"
RES_DESC_ITEMS: str = "本地 MaaResource 物品索引（item_index.json）。"
RES_DESC_BOX: str = "完整干员 Box 快照 JSON（ref 支持 box_*、latest、latest:<instance_id>）。"
RES_DESC_DEPOT: str = "完整仓库材料快照 JSON（ref 支持 depot_*、latest、latest:<instance_id>）。"
RES_DESC_COPILOT: str = "完整作业 JSON（含 actions）与原作者署名元信息（attribution）。"
RES_DESC_SET: str = "已拉取的 prts.plus 作业集及其成员卡片 JSON。"
RES_DESC_INFRA: str = "已校验登记的自定义基建排班 JSON。"
RES_DESC_RUN: str = "指定 run_id 的运行状态与结构化 summary JSON。"
RES_DESC_RUN_EVENTS: str = "指定 run_id 的 NDJSON 事件流（支持 ?since=&raw= 参数）。"
RES_DESC_RUN_LOG: str = "指定 run_id 关联的 worker 与 MaaCore 日志摘录。"
RES_DESC_RUN_SCREENSHOT: str = "指定 run_id 在错误时自动捕获的 PNG 截图。"
RES_DESC_INSTANCE_SCREENSHOT: str = "指定实例最近一次缓存的截图帧（JPEG/PNG）。"
RES_DESC_SKILLS_INDEX: str = "MAACP 内置 Agent Skills 索引列表（Markdown）。"
RES_DESC_SKILL_DETAIL: str = "指定 MAACP 内置 Skill 的完整 Markdown 正文（SKILL.md）。"

__all__ = [
    "DESC_BOX_QUERY",
    "DESC_COPILOT_VALIDATE",
    "DESC_DEPOT_EXPORT",
    "DESC_DEVICE_CONTROL",
    "DESC_DEVICE_DISCOVER",
    "DESC_INFRA_VALIDATE",
    "DESC_INSTANCE_CONNECT",
    "DESC_INSTANCE_DISCONNECT",
    "DESC_INSTANCE_STATUS",
    "DESC_ITEM_LOOKUP",
    "DESC_MAA_RUN",
    "DESC_MAA_TASK_SCHEMA",
    "DESC_MAA_UPDATE",
    "DESC_PRTS_COMMENTS",
    "DESC_PRTS_GET",
    "DESC_PRTS_RECOMMENDATIONS",
    "DESC_PRTS_SEARCH",
    "DESC_PRTS_SET_GET",
    "DESC_PRTS_SET_SEARCH",
    "DESC_PRTS_STAGE_RESOLVE",
    "DESC_PRTS_USER",
    "DESC_REF_READ",
    "DESC_RUN_STOP",
    "DESC_RUN_UPDATE_PARAMS",
    "DESC_RUN_WAIT",
    "DESC_STAGE_CATALOG",
    "RES_DESC_ABOUT",
    "RES_DESC_BOX",
    "RES_DESC_COPILOT",
    "RES_DESC_DEPOT",
    "RES_DESC_INFRA",
    "RES_DESC_INSTANCE_SCREENSHOT",
    "RES_DESC_ITEMS",
    "RES_DESC_POLICY",
    "RES_DESC_RUN",
    "RES_DESC_RUN_EVENTS",
    "RES_DESC_RUN_LOG",
    "RES_DESC_RUN_SCREENSHOT",
    "RES_DESC_SCHEMA_COPILOT",
    "RES_DESC_SCHEMA_INFRA",
    "RES_DESC_SCHEMA_SSS",
    "RES_DESC_SCHEMA_TASK",
    "RES_DESC_SET",
    "RES_DESC_SKILLS_INDEX",
    "RES_DESC_SKILL_DETAIL",
    "RES_DESC_STAGES",
    "RES_DESC_STAGES_TODAY",
]
