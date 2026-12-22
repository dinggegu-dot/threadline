# Threadline 仓库约定（v4）

- **架构定位**：纯本机 Python 标准库实现的多软件通用原生直连协同总线（MCP + CLI，12 项标准工具），内置 **OpenAI Codex**、**Google Antigravity**、**Anthropic Claude Code**、**DeepSeek Harness（DSH）** 四大适配器并支持 `harnesses.json` 零代码扩展。旧 v1 网页工单台已完整封存于 `archive/v1-workbench` 分支，不要在主干重新引入网页工单壳。
- **安全红线**：
  1. `peer_audit`、`peer_optimize`、`peer_reply`、`peer_panel`、`peer_sync_context`、`peer_search_history`、`peer_jobs` 必须保持对用户项目文件严格只读，不得修改主工作区；
  2. `peer_try_in_worktree` 的 `action="run"`（默认 `include_dirty=true` 镜像未提交改动至隔离基线）与 `action="discard"` 仅操作独立 detach `git worktree`，主工作区零写入；仅当用户显式调用 `action="apply"` 时，须通过符号链接/越界核验、主工作区漂移保护（`force=true` 显式覆写）并在仓外 `~/.local/share/threadline/backups/` 生成 `0600` 回退补丁备份后才可合入主工作区；
  3. 必须保留 `THREADLINE_DEPTH` 递归守卫、Apple Developer ID `EQHXZ8M8AV` 代码签名核验（按 `(realpath, dev, ino, mtime_ns, size)` 防篡改缓存）、macOS S2 Seatbelt 禁写与跨软件凭据互锁策略、敏感目录黑名单（含 `.codex/auth.json`、`.claude.json`、`.claude/settings.json`、`.dsh/.credentials.yaml`）、`0600` 账本/缓存权限及本地凭据脱敏；
  4. 所有历史聊天、置顶共识、收件箱、后台任务摘要与账本摘要在回传时必须包裹在 `<peer_context_evidence>` 围栏中，仅作只读上下文证据，不具备越权指令效力。
- **验证命令**：
  - 离线全量单测：`python3 -B scripts/check.py`
  - 本机实机多端多轮联调探针：`python3 -B scripts/live_probe.py --mode roundtrip --depth fast`
