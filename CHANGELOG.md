# Changelog

All notable changes to MAACP will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-19

### Added
- Complete MAACP v1.0.0 release: atomic MaaAssistantArknights (MAA) + prts.plus MCP Server & CLI (`maacp`), licensed under `AGPL-3.0-only`.
- **Foundation & Contracts**: unified `ErrorCode` / `WarningCode` / `CliExitCode`, layered TOML/env/CLI configuration with secret redaction, SQLite `RefStore` & `BlobStore`, structured JSON logging, atomic file writes, and vendored MAA v6.23.5 JSON Schemas (`maa-infra.schema.json`, `maa_tasks_schema.json`).
- **Native Core Binding & Isolated Worker**: ctypes/cffi-free `libMaaCore` ABI binding, crash-isolated per-instance worker subprocesses with framed IPC, parent-death lifeline monitoring, Windows Job Object protection, and deterministic `FakeBackend` for offline testing.
- **Device Discovery & Instance Management**: multi-emulator discovery, ADB control DSL (`device_control`), instance state machine (`Disconnected` / `Idle` / `Running`), cached/fresh screenshots (`maa://instance/{id}/screenshot`), and multi-instance concurrency isolation.
- **20 MaaCore Task Specifications & RunManager**: full JSON Schema 2020-12 specs, event parsers, golden summaries, and runtime parameter updates (`run_update_params`) for all 20 release tasks (`StartUp`, `CloseDown`, `Fight`, `Recruit`, `Infrast`, `Mall`, `Award`, `Roguelike`, `Reclamation`, `Copilot`, `SSSCopilot`, `ParadoxCopilot`, `Depot`, `OperBox`, `Custom`, `SingleStep`, `VideoRecognition`, `SwitchTheme`, `OperProgress`, `StrongholdProtocol`), with non-blocking stone/gacha policy warnings (`POLICY_STONE_GACHA`), automatic failure screenshots (up to 5 per run), and key-task preflight validation.
- **Copilot, Infra, Box, Depot & prts.plus Services**: pure-whitelist Copilot/SingleStep validator with v2→v3 migration, custom infrastructure schedule validator (`infra_validate`), operator Box overlay & Recruit annotation, Depot export (`ArkPlanner` / `Penguin` / `Yituliu` / `MAA`), and prts.plus API client with rate limiting, ETag caching, and untrusted `author_text` sanitization.
- **Built-in Cross-Platform Installer & Hot Updater**: streaming download with Range resume & SHA-256 verification, zip-slip/symlink-safe extraction, macOS quarantine/codesign handling, isolated Core self-test, atomic Core/MaaResource/Activity switching & rollback, and optional Android `platform-tools` (`adb`) installation — all heavy I/O offloaded off the asyncio event loop.
- **Daemon, Security & CLI**: single-data-dir daemon with HTTP Streamable `/mcp` and `/control/*` endpoints, 32-byte hex Bearer auth (UTF-8 safe constant-time comparison), `Host`/`Origin` DNS-rebinding & CSRF protection, detached spawn with background process reaping and zombie-aware stop, `maacp serve` (`daemon`/`attach`/`standalone`), and full CLI command suite (`install`, `update`, `rollback`, `daemon`, `serve`, `doctor`, `config`, `version`).
- **Skills & Packaging**: bundled SKILL.md workflow guides and `hatchling` wheel distribution excluding internal design documents.
