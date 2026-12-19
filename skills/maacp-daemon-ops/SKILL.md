---
name: maacp-daemon-ops
description: MAACP 常驻 daemon 运维指南：涵盖 daemon 启停/重启/状态/日志、maacp serve 三种运行模式（auto/proxy/standalone）、多小时长任务在 MCP 会话断开后的断点续接、worker 崩溃恢复与热更新后重建、端口/锁冲突与安全访问控制。当用户需要管理后台进程、排查会话断开后的任务、远程/多客户端共享实例或升级 Core 时触发。
---

# MAACP 常驻 Daemon 运维与崩溃恢复指南

MAACP 通过"常驻 daemon + 独立 worker 子进程 + 薄 stdio 代理（`maacp serve`）"实现长任务与会话生命周期解耦：即使 Claude/Cursor/Codex 会话重启或断线，正在运行的肉鸽、刷图或生息演算任务仍会持续推进。

---

## 1. 运行形态与 CLI 常用命令

### 1.1 `maacp serve` 三种模式

| 模式 | 命令 | 特点与适用场景 |
|---|---|---|
| `auto`（默认） | `maacp serve` | daemon 存活则代理；不存活且 `serve.autostart_daemon=true` 则自动拉起后代理；否则退化为 `standalone` |
| `proxy` | `maacp serve --mode proxy` | 严格只做代理，要求 daemon 可用（便于集中运维） |
| `standalone` | `maacp serve --standalone` | 进程内装载完整 App，不启常驻后台；会话结束即优雅停机并停止任务（若已有 daemon 运行会返回 `DATA_DIR_LOCKED`） |

### 1.2 常驻 daemon 生命周期命令

```bash
# 后台启动（幂等；已运行时返回现有状态；--replace 可先停后启）
maacp daemon start [--host 127.0.0.1] [--port 52790] [--data-dir <dir>]

# 前台运行（适合 systemd / launchd / Docker / 调试）
maacp daemon start --foreground

# 查看运行状态（PID、版本、Core/资源/活动版本、实例与 run 列表）
maacp daemon status [--json] [--show-token]

# 重启（自动继承原 launch_args；注意重启后实例需重新 instance_connect）
maacp daemon restart [--timeout 30] [--force]

# 优雅停机（自动停止所有 Running 任务、销毁 worker、清理 run/ 状态文件）
maacp daemon stop [--timeout 30] [--force]

# 实时追踪日志（三平台一致，支持日志轮转自动续读）
maacp daemon logs --tail 200 --follow
maacp daemon logs --worker <instance_id> --tail 200
maacp daemon logs --core <instance_id> --tail 200
```

### 1.3 配置与内置 Skills 管理

```bash
maacp config path
maacp config show
maacp config get daemon.port
maacp config set core.ocr cpu
maacp skills export ./my-agent-skills
```

---

## 2. 长任务与会话断开后的续接流程

由于 daemon 使用 `stateless_http=True` 且所有运行态通过 `instance_id`、`run_id`、`*_ref` 持久化在 SQLite 与磁盘：

1. **新会话恢复连接后，第一步先调用 `instance_status`**：

```json
{
  "tool": "instance_status",
  "arguments": {}
}
```

2. 若看到某实例处于 `state: "Running"` 且存在 `run.run_id`：
   - **切勿再次调用 `maa_run`**（会返回 `BUSY{run_id}`）；
   - 直接用该 `run_id` 调用 `run_wait` 接管监控（传 `since_seq: 0` 拉取事件，或传 `timeout_s: 0` 立即查看当前 `progress`）：

```json
{
  "tool": "run_wait",
  "arguments": {
    "run_id": "run_01JEXAMPLE00000000000000",
    "timeout_s": 30,
    "since_seq": 0
  }
}
```

3. 若之前运行的任务在会话断开期间已经结束，仍可在保留期内（默认 200 条 / 7 天）通过 `run_wait(run_id=..., timeout_s=0)` 或 `ref_read(uri="maa://run/<run_id>")` 取回完整 `summary`。

---

## 3. 崩溃恢复与热更新运维

### 3.1 Worker 崩溃（`CORE_CRASHED`）后的重连流程

- 每个实例独占一个 worker 子进程，MaaCore 偶发崩溃不会拖垮 daemon 与其他实例。
- 崩溃发生时：进行中的 run 终态记为 `crashed`，实例转入 `Disconnected(reason="CORE_CRASHED")`。
- 若连接时启用了 `auto_reconnect: true`（默认），Supervisor 会在 10 分钟内最多自动重启 worker 并重连 3 次，恢复至 `Idle`；**但已崩溃的 run 不会自动续跑**。
- **Agent 处理步骤**：
  1. 调用 `instance_status` 确认实例是否已恢复 `Idle`（若仍为 `Disconnected` 或重启次数已耗尽，按 `instance_connect` 手动重连）；
  2. 用 `ref_read(uri="maa://run/<crashed_run_id>/log")` 检查崩溃前日志并向用户汇报已完成的进度；
  3. 确认游戏画面正常后（必要时 `device_control(commands="screenshot 1280")`），再询问或重新发起任务。

### 3.2 热更新与 `CORE_STALE` Worker 切换

1. 先调用 `maa_update(component="all", check_only=true)` 查看版本与更新状态；
2. 确认所有实例均非 `Running`（否则返回 `UPDATE_BLOCKED{running}`）；
3. 启动后台更新并按需自动重建空闲 worker：

```json
{
  "tool": "maa_update",
  "arguments": {
    "component": "all",
    "check_only": false,
    "restart_workers": true
  }
}
```

4. 轮询 `maa_update(component="all", check_only=true)` 直至 `in_progress` 为 `null`。若 `restart_workers` 为 `false`，已有连接的 worker 会标为 `stale: true`（附 `CORE_STALE` 告警），在空闲时执行 `instance_disconnect` → `instance_connect` 即可切到新版。
5. 更新异常时可在终端运行 `maacp update --rollback` 秒级回滚至上一版本。

---

## 4. 安全边界与常见运维故障

- **本地监听与鉴权**：默认仅绑定 `127.0.0.1:52790`，`/mcp` 与 `/control/*` 均强制校验 `Authorization: Bearer <token>`（`run/token` 在 POSIX 下为 `0600` 权限）以及 `Host` / `Origin` 白名单。仅在可信内网按需启用 `--allow-remote` 并配置 `daemon.allowed_hosts`。
- **`PORT_IN_USE`**：默认端口被占时，改用 `maacp daemon start --port 0`（自动选空闲端口并写入 `run/daemon.json`）。
- **`DATA_DIR_LOCKED`（退出码 4）**：同一数据目录同时只允许一个 daemon 或 standalone 持锁；确认 `maacp daemon status`，或通过 `--data-dir` / `MAACP_HOME` 隔离多套环境。
- **停止超时（退出码 5）**：若某 worker 挂死导致优雅停机超时，使用 `maacp daemon stop --force` 清理整个进程树；MAACP 内置孤儿进程防护（Linux `PDEATHSIG`、Windows Job Object、macOS ppid 轮询与全平台 stdin lifeline），避免僵尸残留。

---

## 5. 合规提醒

- `maacp daemon status --show-token` 输出的 Bearer token 与 Mirror酱 CDK 属于敏感凭证，**切勿粘贴到公开 Issue、聊天群或日志中**。
- 严禁在森空岛或鹰角官号评论区宣传 MAA。
