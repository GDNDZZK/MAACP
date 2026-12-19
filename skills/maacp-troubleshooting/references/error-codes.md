# MAACP 错误码、告警码与 CLI 退出码对照表

本文对照 `src/maacp/errors.py` 与 `docs/ARCHITECTURE.md` §10，供 `maacp-troubleshooting` 与 `maacp-daemon-ops` 速查。

## 1. 工具错误码（`ok: false, error.code`）

### 实例与运行状态
| 错误码 | 含义 | 推荐处理 |
|---|---|---|
| `BUSY` | 实例正在运行任务（`details.run_id`）或正在连接（`details.op="connect"`） | 用 `run_wait` 等待完成，或经用户确认后调用 `run_stop`；`device_control` 仅发 `screenshot`/`wait` 可只读观察 |
| `NOT_CONNECTED` | 实例尚未连接或已断线 | 先查 `instance_status` 确认 `disconnected_reason`，再调用 `instance_connect` |
| `INSTANCE_NOT_FOUND` | 指定的 `instance_id` 不存在 | 调用 `instance_status` 查看已注册实例或先 `instance_connect` |
| `RUN_NOT_FOUND` | 指定的 `run_id` 不存在或已过保留期 | 检查 `run_id` 拼写或查 `instance_status` 获取当前运行 ID |
| `REF_NOT_FOUND` | `box_`/`depot_`/`cop_`/`set_`/`infra_` 引用不存在或已过期 | 重新执行对应生成步骤（如 `OperBox`/`Depot`/`prts_get`/`infra_validate`） |
| `INSTANCE_EXISTS` | 该 `instance_id` 已连接到其他设备地址 | 改用新 `instance_id`，或先 `instance_disconnect(forget=true)` 再连 |
| `RUN_NOT_ACTIVE` | run 已进入终态（`details.state`），不能再调 `run_update_params` | 读取终态 `summary`，需要继续则发起新 `maa_run` |

### 参数校验与任务下发
| 错误码 | 含义 | 推荐处理 |
|---|---|---|
| `SCHEMA_INVALID` | 参数或 `device_control` DSL 校验失败（`details.errors[]` 或 `line/reason`） | 调用 `maa_task_schema` 核对字段类型、枚举与 `if/then` 条件后修正 |
| `PARAM_NOT_MUTABLE` | `run_update_params` 尝试修改不可变字段（`details.fields[]`） | 先 `run_stop`，再用新参数重新 `maa_run` |
| `TASK_APPEND_FAILED` | MaaCore `AsstAppendTask` 返回 0（Core 拒绝参数） | 检查 `maacp daemon logs --core <id>` 与 `maa_task_schema` |
| `SET_PARAMS_FAILED` | MaaCore `AsstSetTaskParams` 返回 false | 用 `run_wait(timeout_s=0)` 核对 run 状态，必要时重开任务 |
| `VALIDATION_REJECTED` | 作业未通过白名单/安全校验（`details.reasons[]`） | 切勿强行执行，查看 `reasons` 修正本地 JSON 或换用其他 prts 作业 |

### 连接、Core 与 ADB
| 错误码 | 含义 | 推荐处理 |
|---|---|---|
| `CONNECT_FAILED` | 连接设备失败（`details.what/why`） | 检查模拟器已启动、ADB 调试已开、分辨率与 `config`/`extras` 匹配 |
| `CORE_NOT_INSTALLED` | 尚未安装 MaaCore | 终端运行 `maacp install` 或在会话中调用 `maa_update(check_only=false)` |
| `CORE_LOAD_FAILED` | 动态库加载失败（含 `details.platform_diagnosis`） | 运行 `maacp doctor` 按平台修复 VC++ / glibc / macOS 签名 |
| `CORE_CRASHED` | worker 子进程异常退出或心跳超时（`details.exit_code`） | 若 `auto_reconnect=true` 将自动重连恢复 `Idle`；查 `--worker`/`--core` 日志，确认后重跑任务 |
| `ADB_NOT_FOUND` | 找不到可用 `adb` | 执行 `maacp install --with-adb`（Linux arm64 用系统包管理器）或传 `adb_path` |
| `ADB_ERROR` | `adb` 命令执行失败或超时 | 检查设备是否 `offline`/`unauthorized`，重启模拟器或 adb server |
| `UNSUPPORTED_TEXT` | `device_control type` 含非 ASCII 文本且未启用 ADBKeyBoard | 请用户安装并切换 ADBKeyBoard，或改用虚拟键盘点击 |

### 上游与网络
| 错误码 | 含义 | 推荐处理 |
|---|---|---|
| `UPSTREAM_NOT_FOUND` | prts.plus / GitHub / Mirror酱 资源不存在（含 prts HTTP 200 + `status_code: 404`） | 核对短码/版本号，换用搜索接口 |
| `UPSTREAM_BAD_REQUEST` | 上游请求参数被拒（`status_code: 400`） | 核对输入参数格式并检查 MAACP 日志 |
| `UPSTREAM_ERROR` | 上游服务返回业务错误或非 2xx（如 Mirror酱 CDK 无效） | 检查 `details.upstream_message`（注意不可信）及网络/CDK 配置 |
| `NETWORK_ERROR` | 网络连接失败或超时 | 检查网络连通性，国内下载 Core 可配置 `core.download_proxy` 或 Mirror酱 |

### 更新器、Daemon 与通用
| 错误码 | 含义 | 推荐处理 |
|---|---|---|
| `UPDATE_BLOCKED` | 有实例正处于 `Running`（`details.running[]`），禁止安装更新 | 等任务结束或 `run_stop` 后再调用 `maa_update(check_only=false)` |
| `DATA_DIR_LOCKED` | 已有 daemon/standalone 占用数据目录 `run/server.lock` | 改用现有 daemon（`maacp daemon status`），或指定新的 `--data-dir` |
| `PORT_IN_USE` | 监听端口被占用 | 使用 `maacp daemon start --port 0` 随机端口或更换 `daemon.port` |
| `DAEMON_UNAVAILABLE` | 代理无法连接到本地 daemon | 运行 `maacp daemon status` / `maacp daemon start` 检查并拉起 |
| `DAEMON_SHUTTING_DOWN` | daemon 正在优雅停机，拒绝新调用 | 稍候待停机完成后重启 daemon |
| `AUTH_FAILED` | Bearer token 校验失败（401） | 重新读取 `run/token` 或用 `maacp daemon status --show-token` 获取最新 token |
| `TIMEOUT` | 单次工具操作超时（注：run 未完成返回 `done: false` 不算 `TIMEOUT`） | 拆分 `device_control` 批次，或适当提高 `run_stop` 等待后再次 `run_wait` |
| `INTERNAL` | 未预期内部异常（`details.trace_id`） | 用 `trace_id` 在 `maacp daemon logs` 中检索堆栈定位 |

## 2. 非阻断告警码（`ok: true, warnings[]`）

| 告警码 | 含义 |
|---|---|
| `STONE_USE_REQUESTED` | `Fight.stone > 0`；请复核是否确有用户明确碎石要求 |
| `GACHA_REQUESTED` | `Custom.task_names` 含 `GachaOnce` / `GachaTenTimes`；复核用户明确抽卡要求 |
| `UNKNOWN_PARAM` | 任务参数含当前 Schema 未声明的键，已透传给 Core |
| `REPORT_NOT_SUPPORTED` | 启用了 `report_to_penguin` / `report_to_yituliu`，MAACP 不处理 `ReportRequest` |
| `CORE_STALE` | Core/资源已更新，但该实例 worker 仍在运行旧版本；空闲时重连即可生效 |
| `MODULE_UNVERIFIED` | v2→v3 模组迁移时表缺失或下标越界，已置为 `-1`（不自动切换模组） |
| `FILTER_UNSUPPORTED` | `prts_recommendations` 当前版本不含该筛选字段，已忽略该筛选 |
| `CORE_INCOMPATIBLE` | 作业 `minimum_required` 高于当前已装 Core 版本 |
| `KEY_TASK_MISSING` | 当前 Core 资源缺失部分关键任务名，对应 summary 计数返回 `null` |
| `FIELD_DROPPED` | 作业白名单之外的未知字段已被安全剔除 |

## 3. CLI 退出码

`0` 成功 · `1` 一般错误 · `2` 参数用法错误 · `3` daemon 未运行（`status`） · `4` 数据目录被锁（`DATA_DIR_LOCKED`） · `5` 停止超时（提示 `--force`） · `6` Core 未安装 · `7` 网络/上游错误。
