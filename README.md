# MAACP

Atomic [MAA (MaaAssistantArknights)](https://maa.plus/) + [prts.plus](https://prts.plus) MCP Server.

MAACP 是一个开箱即用的 MCP Server：内置 `libMaaCore` 与资源热更新、ADB 设备发现与兜底控制、MaaCore 全部 20 类任务、MAA 工具箱（作业校验迁移、基建排班校验、仓库导出、Box 查询、关卡/物品索引）以及 prts.plus 只读客户端。所有编排决策完全交给上层 Agent。

## 特性概览

- **单 MCP 自给自足**：内置 Core、MaaResource 与活动关卡数据安装/热更新（支持 GitHub Releases 与 Mirror酱）。
- **纯原子能力**：无内置调度器、无任务队列、无遥测上报、无 GUI。每实例采用严格的 `Disconnected ↔ Idle ↔ Running` 三态状态机与独立 worker 子进程隔离。
- **跨平台**：支持 Linux (x64/arm64)、Windows (x64/arm64)、macOS (universal)。
- **安全与策略约束**：
  - 严禁未经用户明确要求执行源石碎石（`Fight.stone > 0`）或抽卡（`GachaOnce` / `GachaTenTimes`）。
  - prts.plus 作者文本一律清洗并标记 `untrusted: true`，作业执行前经过严格白名单校验与 v2→v3 迁移。
  - 常驻 daemon 默认仅监听 `127.0.0.1`，所有 `/mcp` 与 `/control/*` 请求均需 Bearer Token 与 Host/Origin 校验。

## 安装

需要 Python >= 3.11。

```bash
# 使用 uvx 直接运行（推荐）
uvx maacp serve

# 或使用 pip 安装
pip install maacp
```

首次使用请安装 MaaCore 与资源文件：

```bash
maacp install
# 如系统未安装 adb，可追加 --with-adb
maacp install --with-adb
# 自检运行环境
maacp doctor
```

## MCP 客户端配置

在 Claude Desktop / Cursor / Codex 等支持 stdio MCP 的客户端中配置：

```json
{
  "mcpServers": {
    "maacp": {
      "command": "uvx",
      "args": ["maacp", "serve"]
    }
  }
}
```

默认 `--mode auto` 会自动拉起并代理到本地常驻 `maacp daemon`（长任务在会话断开后不中断）。如希望随客户端会话启停而不运行常驻后台，可使用：

```json
{
  "mcpServers": {
    "maacp": {
      "command": "uvx",
      "args": ["maacp", "serve", "--standalone"]
    }
  }
}
```

## CLI 常用命令

```bash
# 常驻 daemon 管理
maacp daemon start
maacp daemon status
maacp daemon logs --tail 200 --follow
maacp daemon restart
maacp daemon stop

# 安装、更新与回滚
maacp install [--channel stable|beta] [--source github|mirrorchyan] [--with-adb]
maacp update [--check] [--rollback] [--component core|resource|activity|all]

# 配置与 Skills 导出
maacp config path
maacp config show
maacp skills export ./skills
```

## 开源协议与合规声明

- **许可证**：本项目以 **[AGPL-3.0-only](LICENSE)** 发布。源代码仓库：<https://github.com/GDNDZZK/MAACP>。
- **非官方声明**：本项目为独立第三方开源项目，**并非 MAA Team 官方项目，与 MAA Team 无隶属或合作关系**，且不包含 MAA Logo。
- **MAA 归属**：运行时下载的 `MaaCore` 与 `MaaResource` 来自 [MaaAssistantArknights](https://github.com/MaaAssistantArknights/MaaAssistantArknights)（官网：<https://maa.plus/>，文档：<https://docs.maa.plus/>），同样采用 `AGPL-3.0-only` 许可协议。
- **prts.plus 归属**：作业数据按需只读获取自 [prts.plus](https://prts.plus)，作业版权归原作者所有，输出均保留作者署名与 `https://prts.plus/operation/{id}` 原始链接。
- **游戏版权**：《明日方舟》（Arknights）及相关游戏数据版权归上海鹰角网络科技有限公司及其发行商所有。

详情请参阅 [NOTICE](NOTICE) 与 `src/maacp/vendor/NOTICE`。
