# MAACP 真机 / 模拟器端到端验收指南（§5.5）

本目录提供 `docs/IMPLEMENTATION_PLAN.md` §5.5 定义的 **13 项真机/模拟器端到端验收清单** 的半自动验收驱动脚本 `run_e2e.py` 与操作说明。

> **【强制约束】除非用户明确要求，否则严禁使用源石碎石（Fight.stone > 0）或执行抽卡操作（GachaOnce / GachaTenTimes）。同样严禁通过点击手动执行碎石或寻访。**
>
> `run_e2e.py` 内置了硬性安全护栏：任何 `Fight` 调用若 `stone > 0`、或任何 `Custom` 调用若包含 `GachaOnce` / `GachaTenTimes`，均会被驱动直接拦截拒绝。

---

## 1. 平台与设备验收矩阵

验收目标覆盖以下 7 类平台/设备组合（每平台至少一种设备全项通过）：

| 平台 | 目标设备 / 模拟器 | 重点验证项 |
|---|---|---|
| Linux x64 | Redroid（Docker）、Waydroid | `libMaaCore.so`、`LD_LIBRARY_PATH`（V2）、ADB 发现与连接 |
| Linux arm64 | Redroid（arm64 宿主） | arm64 资产下载、无 Google platform-tools 时系统 `adb` 提示 |
| Windows x64 | MuMu12（MumuExtras）、雷电 9（LDPlayer Extras）、BlueStacks 5 | Extras JSON 结构（V4）、VC++ 运行库检测（V7）、Job Object 孤儿防护 |
| Windows arm64 | 真机（USB / 无线调试） | `win-arm64` Core 包、真机分辨率与坐标映射 |
| macOS arm64 | MuMu Pro、PlayCover（`MacPlayTools` / `CompatMac`） | `xattr` 去隔离、ad-hoc `codesign`（V2）、PlayCover 发现 |
| macOS x64 | 真机 | `macos-runtime-universal` 加载、ppid 轮询孤儿防护 |
| 真机（Android） | 1080p 与 1440p 各一台 | **T-COORD** 坐标精度（V1）、ADBKeyBoard 中文输入 |

---

## 2. 前置条件

1. 已安装 Python >= 3.11 与 `maacp`（`uv sync --group dev` 或 `uvx maacp`）。
2. 目标模拟器或真机已启动、已开启 USB/无线调试，且明日方舟客户端已登录测试账号并处于主界面（或可由 `StartUp` 启动）。
3. **测试账号安全准备**：
   - 确认测试账号有少量理智用于 `1-7 ×2`（`stone=0`）；
   - 如需验证 `OperProgress`，提前准备一个低成本干员养成计划并通过 `--oper-progress-plan` 显式传入（默认跳过，避免误耗材料）；
   - 如需验证 `VideoRecognition`，准备样例通关视频并通过 `--sample-video` 传入；
   - 如需验证 `StrongholdProtocol`，在游戏内卫戍协议活动开放期间传入 `--enable-stronghold`；
   - 如需验证 Mirror酱安装源，设置环境变量 `MAACP_TEST_MIRRORCHYAN_CDK` 并传 `--test-mirrorchyan`。

---

## 3. 快速使用

### 3.1 干跑检查（无需真机，验证 13 步清单与报告生成）

```bash
uv run python tests/e2e/run_e2e.py --dry-run --report-dir /tmp/maacp-e2e-dryrun
```

将在指定目录输出 `report.json` 与 `report.md`。

### 3.2 连接已有 Daemon 运行全量 13 项验收

```bash
# 1. 启动常驻 daemon（若尚未启动）
uv run maacp daemon start

# 2. 运行 E2E 验收（自动从 MAACP_HOME/run/daemon.json 与 token 读取连接信息）
uv run python tests/e2e/run_e2e.py \
  --device 127.0.0.1:16384 \
  --instance-id e2e-mumu \
  --client-type Official \
  --long-run-seconds 7200 \
  --report-dir tests/e2e/reports/linux-x64-mumu
```

### 3.3 指定步骤或部分任务

```bash
# 仅运行步骤 2, 3, 4（设备发现、连接幂等、T-COORD 坐标检验）
uv run python tests/e2e/run_e2e.py \
  --device 127.0.0.1:16384 \
  --steps 2,3,4 \
  --t-coord-targets tests/e2e/t_coord_sample.json

# 仅运行步骤 7 中的指定任务子集
uv run python tests/e2e/run_e2e.py \
  --device 127.0.0.1:16384 \
  --steps 7 \
  --tasks StartUp,Award,Fight,Depot,OperBox,Mall

# 快速长任务模式（例如 90 秒内完成 3 次断线重连验证）
uv run python tests/e2e/run_e2e.py \
  --device 127.0.0.1:16384 \
  --steps 9 \
  --long-run-seconds 90
```

### 3.4 通过 stdio 模式运行（`maacp serve`）

```bash
uv run python tests/e2e/run_e2e.py \
  --transport stdio \
  --device 127.0.0.1:16384 \
  --steps 2,3,4,5,6,7,8,13
```

> 注：步骤 9（daemon 长任务断线重连）与步骤 12（运行中 `daemon stop`）要求 daemon 模式。

---

## 4. 13 项验收步骤明细

| # | 步骤 ID | 验证内容 | 对应规格 / 验证项 |
|---|---|---|---|
| 1 | `01_install_and_doctor` | `maacp install`（GitHub 与可选 Mirror酱）、`maacp update --check`、`--rollback`、`maacp doctor` 全绿 | §5.5 #1、V2、V3、V7 |
| 2 | `02_device_discover` | `device_discover` 发现目标设备并返回合理 `suggested.config` / `extras` | §5.5 #2、V4 |
| 3 | `03_instance_connect` | `instance_connect` 获取分辨率/截图方式/UUID；重复连接幂等 | §5.5 #3 |
| 4 | `04_t_coord` | **T-COORD**：截图选取 3 个已知按钮，`click` 与 `swipe` 起点落点误差 ≤ ±4px | §5.5 #4、V1、ARCHITECTURE §4.5 |
| 5 | `05_device_control` | `key BACK/HOME/ESC`、`type` ASCII、`type` 中文（装/未装 ADBKeyBoard）、`wait`、`back_to_home`、`screenshot_after` | §5.5 #5、MCP_SPEC §2.5 |
| 6 | `06_running_busy_and_cached` | Running 时 `device_control click` → `BUSY`；`screenshot` → `cached:true` | §5.5 #6 |
| 7 | `07_all_20_tasks` | 20 类任务逐一执行并核对 summary（严格 `Fight.stone=0`、无抽卡、`Depot` ArkPlanner 格式验证、`Infrast` 默认+自定义排班、`SingleStep` 推送 3 动作等） | §5.5 #7、V5、V6、V10 |
| 8 | `08_run_update_params` | Fight 运行中改 `times` 成功；改 `stage` 报 `PARAM_NOT_MUTABLE` | §5.5 #8 |
| 9 | `09_long_run_reconnect` | daemon 模式 Roguelike 持续运行（默认 2h，可 `--long-run-seconds` 调整），期间 MCP 客户端断开重连 3 次，任务不中断且 `run_wait` 游标 `seq` 连续 | §5.5 #9 |
| 10 | `10_crash_recovery` | 运行中强杀 worker（`SIGKILL` / `TerminateProcess`）→ `CORE_CRASHED` → 自动重连恢复 `Idle` | §5.5 #10 |
| 11 | `11_update_blocked_and_stale` | 运行中 `maa_update(check_only=false)` → `UPDATE_BLOCKED`；空闲更新资源后检查 `stale` 与 `restart_workers=true` 自动重连 | §5.5 #11 |
| 12 | `12_daemon_stop_during_run` | 运行中执行 `maacp daemon stop` → 任务停止、无残留进程与端口 | §5.5 #12 |
| 13 | `13_prts_full_chain` | `prts_search(stage="1-7", box_ref="latest")` → `prts_get` → `maa_run(Copilot)` → 失败或校验回退时 `prts_comments` → 切换下一份作业 | §5.5 #13、V8、V9 |

---

## 5. T-COORD 目标配置文件格式（Step 4）

可通过 `--t-coord-targets <file.json>` 指定当前截图坐标系下的 3 个已知安全按钮（例如「终端」「干员」「采购中心」等非破坏性界面入口）：

```json
[
  {"label": "terminal_btn", "x": 960, "y": 210, "swipe_dx": 0, "swipe_dy": 0},
  {"label": "operators_btn", "x": 960, "y": 430, "swipe_dx": 40, "swipe_dy": 0},
  {"label": "depot_btn", "x": 1150, "y": 560, "swipe_dx": -40, "swipe_dy": 0}
]
```

如果启用了 ADB 开发者选项「指针位置」或传入 `--t-coord-interactive`，脚本会在每次点击/滑动后提示记录实测偏移（单位 px），自动校验是否落在 ±4px 容差内并写入 `report.json` / `report.md`。

---

## 6. 验收产物说明

每次运行会在 `--report-dir` 下生成：
- `report.json`：完整结构化报告（平台环境、Core/资源版本、13 步状态/耗时/日志路径/详情、T-COORD 测量表、20 类任务 summary 快照）。
- `report.md`：可直接粘贴到 Release Issue / PR 的 Markdown 验收报告。
- `logs/<step_id>.log`：各步骤的详细工具调用入参、返回 JSON 与 CLI 输出。
- `screenshots/`：T-COORD 与 `device_control` 采集的截图文件。
