# Threadline 仓库约定

本机 Python 标准库实现的 MCP 与 CLI（v5.2，16 个标准工具），内置 Codex、Antigravity、Claude Code、DeepSeek Harness（DSH），支持 `harnesses.json` 扩展。旧网页工单台封存于 `archive/v1-workbench`，主干禁止引入网页工单壳。

版本查当前 Git 分支、提交与工作区差异。可调用能力以当前 MCP 工具清单为准，开发时对照 [build_tools](threadline/tools.py)，区分源码与已加载服务。修改全局协同段时核对 [安装模板](scripts/install_local_mcp.py)（含 Antigravity `trigger: always_on` YAML 头与幂等单备份滚动策略）。

## 安全与零工程垃圾红线

1. `bridge_status`、`peer_audit`、`peer_optimize`、`peer_reply`、`peer_panel`、`peer_sync_context`、`peer_search_history`、`peer_jobs` 必须保持对用户项目文件严格只读，不得修改主工作区。
2. `peer_delegate`、`peer_elevate`、`peer_iterate` 以及 `peer_try_in_worktree` 的 `action="run"` / `"discard"`、`peer_apply` 的 `action="list"` / `"preview"` / `"discard"` / `"gc"` 仅操作仓外统一隔离沙箱，**主工作区零写入、零临时截图或 `.pyc` 残留**。仅当显式调用 `peer_apply(action="apply"|"undo")` 或兼容 `peer_try_in_worktree(action="apply")` 时，经冲突/预追平核验与仓外 `0600` 备份后逐文件原子更新主工作区源码。用户确认后用同一预览的 `exchange_id` 和 `review_token` 合入。
3. **阅后即焚与有界存储纪律**：无头 Chrome 临时 Profile 与预览进程必须在单次采集 `finally` 块内当场 `killpg` + `rmtree` 销毁；`peer_apply(apply|discard)` 必须当场物理删除隔离沙箱与临时截图；`undo` 消费后当场删除备份包，且每项目最多环形保留最近 3 份 24h 内备份包；安装脚本内容未变时禁止重复写盘与堆积备份。
4. 必须保留 `THREADLINE_DEPTH` 递归守卫、Apple Developer ID `EQHXZ8M8AV` 代码签名核验、macOS S2 Seatbelt 禁写与跨软件凭据互锁策略、敏感目录黑名单、`0600` 账本/缓存/日志/回退包权限、本地凭据脱敏及 `<peer_context_evidence>` 只读证据围栏。

## 验证

- 先用 `python3 -B -m threadline demo` 和 `python3 -B -m threadline doctor` 检查入口。在 macOS 普通终端运行 `python3 -B scripts/check.py`。提交前检查 `python3 -B scripts/check_repository.py`，推送前用 `--since <基线提交SHA>` 复核新增历史。
- 调整工具时核对命令行、MCP、默认值和 README 一致性。执行和返回格式约束见[架构](docs/ARCHITECTURE.md)。测试使用临时 HOME、专用状态目录和合成项目，区分离线替身和实机运行。
- 仅获准实机联调时运行 `python3 -B scripts/live_probe.py --mode elevate-ui --depth fast` 与 `--mode delegate-loop --depth fast`。分别记录离线与联调结果。
