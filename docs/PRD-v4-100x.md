# Threadline v4 PRD — 100× 极速直连引擎、零摩擦协同与安全试改闭环

## 1. 谁遇到了什么困难，改完后能怎样使用？

- **实测基线痛点（v3.0.0 @ `9e9aaf9` 本机实测数据）**：
  1. **本地总线严重拖慢**：热态 `bridge_status` 耗时 **10.3~11.0 秒**（每次重跑 `codesign`、`agy models`、整库拷贝 WAL SQLite 至 `/tmp`、扫 45 个 DeepSeek `.zstd` 会话）；`peer_search_history` 耗时 **6.7~7.3 秒**；`peer_sync_context` 耗时 **0.65~1.78 秒**且单次吐出 **29~44 KB** 冗余 JSON（含双倍重复会话块）。
  2. **跨端 AI 互审与续聊耗时长且卡死窗口**：不内联目标文件切片，逼迫对端冷启动后多跑 3~5 轮工具读盘（单次 60~150 秒）；`peer_reply` 原生续聊时仍重复塞入全量 25 条置顶、12 轮历史链与全仓 `HEAD` Diff，破坏 Prompt Cache；全程同步阻塞宿主窗口。
  3. **多目录/长期记忆日常操作繁琐**：每个工具强制手填绝对路径；缺少全局作用域（`scope="global"`）与 `upsert`，更新跨项目基线需在 4~6 个目录反复 `list -> remove -> add` 与逐个发信箱；切窗口后对端无未读感知。
  4. **隔离试改与真实开发割裂**：`peer_try_in_worktree` 只基于干净 `HEAD`，丢失主工作区未提交脏改动，且缺少安全合入与孤儿工作树清理闭环。
- **改完后怎样使用**：
  - 保留全部 11 个原 MCP 工具向后兼容，并新增只读 `peer_jobs` 共 12 个标准 MCP 工具；严守 v3 全部安全红线（零第三方套壳 UI、主目录只读、`THREADLINE_DEPTH` 防递归、Apple `EQHXZ8M8AV` 代码签名校验、macOS S2 Seatbelt、凭据黑名单脱敏、`<peer_context_evidence>` 围栏与规范化 Git 项目隔离）。
  - **极速本地响应**：`bridge_status` / `peer_sync_context` / `peer_search_history` 热调用进入毫秒级（`<50ms`），载荷压缩约 60%~75%，并自带零开销未读脉冲（`inbox_pulse`）。
  - **快审与无阻塞并发**：`peer_audit` / `peer_optimize` / `peer_reply` / `peer_panel` 支持三档 `depth`（`fast` / `standard` / `deep`）、小文件智能预内联（带行号与 SHA-256）、原生续聊纯增量 Delta Diff、`exchange_id="latest"` 免记随机码，以及 `async_mode=true` 10ms 后台派单不卡宿主窗口。
  - **零摩擦跨项目治理**：支持 `workspace` 可选（默认 `cwd`）及短别名（如 `afr` / `threadline`）、`scope="global"` 全局记忆与广播、`peer_pin_memory(action="upsert"|"batch_upsert")` 幂等覆盖更新，以及 `peer_try_in_worktree` 默认携带未提交脏改动（`include_dirty=true`）并支持 `action="apply"|"discard"` 带备份安全合入与自动回收。
- **具体验收操作与预期结果**：
  1. 运行 `python3 -B scripts/check.py`：全部离线单测（含 v3 既有安全回归、v4 新功能、README↔MCP 12 项安全注解一致性）100% 通过且总耗时 `<5s`（原 `22.2s`）；
  2. 在真实工作区对比 Benchmark：热态 `bridge_status` `<30ms`（≥300× 提速）、`peer_search_history` `<100ms`（≥60× 提速）、`peer_sync_context` `<50ms` 且体积缩减 ≥50%；
  3. 运行 `python3 -B scripts/live_probe.py --mode roundtrip`：真实 Codex ⇄ Antigravity 跨端 `fast` 预内联首轮审计 + `peer_reply(exchange_id="latest")` 原生增量续聊一次跑通。

## 2. 核心架构升级清单

### P0 · 极速本地总线底座（100×+ I/O 与探测提速）
1. **SQLite WAL 零拷贝直读 + 倒序截断 + 惰性脱敏**（`readers.py`）：默认 `?mode=ro` 原生直读活跃 WAL（仅 `OperationalError` 锁冲突回退临时拷贝）；Codex 倒序 `LIMIT` 查询、AGY `transcript.jsonl` 尾部块读取；脱敏正则仅作用于最终保留的 `max_turns` 条消息；提供轻量 `latest_session_header` 供 `bridge_status` 与路由使用，避免拉取全量正文。
2. **安全可验证缓存 + 批量 Zstd 解码 + 并行检索**（`drivers.py`, `readers.py`）：`verify_google_codesign` 按 `(realpath, dev, ino, mtime_ns, size)` 缓存（文件任何改动即时失效重验）；`agy models` 与 `claude auth` 做内存 + `0600` 磁盘 TTL 缓存；DeepSeek `.zstd` 头解析使用文件 mtime 缓存 + 单次批量 Node 解码；`search_sessions` 并行 + 原文/SQL 预筛。
3. **单进程 Git 真相 + 账本 `project_key` 索引与 FTS5**（`git_truth.py`, `ledger.py`）：Git 仓内使用 `git status --porcelain=v2 --branch -z -uall` 合并分支/HEAD/脏文件检测，取消 Git 仓内无条件 `os.walk`；账本四表增加 `project_key` 索引并构建 FTS5 全文索引（无损自动迁移已有 v3 账本）。

### P1 · 跨端推理提速、增量续聊与异步非阻塞（5×~15× 推理效率 + 零卡顿）
4. **Smart Slice Pre-Inlining**：当 `focus_files` 或脏文件改动总计 ≤32KB 时，本地脱敏并附带精确行号与 SHA-256 直接内联进首包，对端可单轮推理直出结论；同步输出确定性反幻觉校验 `evidence_audit`（标出未读盘却被指责的位置）。
5. **Delta-Only Native Resume**：账本 `snapshot_json` 记录每轮文件指纹与 diff 基线；`peer_reply` 命中原生 `resume` 时仅发自上轮以来的增量 Delta Diff 与新追问，避免重复塞入全量历史与置顶，并支持 `exchange_id="latest"` 自动定位项目组最新链头。
6. **三档路由（`depth: fast | standard | deep`）**：统一映射 Codex `-c model_reasoning_effort` + `--no-subagents` 与 AGY 分档模型 + `--effort low|medium|high`。
7. **异步后台单（`async_mode=true` + `peer_jobs`）**：长耗时审计、会诊与试改可 10ms 立即返回 `job_id`，后台完成后落账并自动写入宿主收件箱触发 `inbox_pulse`。

### P2 · 零摩擦易用性与 Dirty-Worktree 闭环
8. **项目别名 + `workspace` 可选 + `scope="global"` 双层作用域**：`peer_link_workspaces` 支持短别名管理；`peer_pin_memory` 支持 `upsert` / `batch_upsert` / `ttl_hours` 与 `global` 跨项目共享层；`peer_send_message` 支持 `global` 广播并在任意工具响应头附带未读脉冲。
9. **紧凑报文（Compact Envelope）**：`mcp_server.py` 采用紧凑 JSON 序列化；`bridge_status` / `peer_sync_context` 默认去重瘦身（`verbose=true` 展开全量）；`peer_panel` 增补确定性共识/分歧汇总。
10. **Dirty-Aware Worktree 与安全合入闭环**：`peer_try_in_worktree` 默认 `include_dirty=true` 携带主目录未提交改动进隔离工作树（并提交隔离基线使 diff 仅包含对端改动）；支持 `action="apply"`（漂移检测 + `~/.local/share/threadline/backups/` `0600` 回退补丁备份 + 安全合入）与 `action="discard"`，并自动回收超期孤儿工作树。

## 3. 安全红线与向后兼容承诺

- **零放松安全底线**：非 macOS 或缺少 Seatbelt 时自定义 CLI 与 AGY/Claude 仍严格 fail-closed；跨项目 `peer_reply` / `remove_pin` / `peer_jobs(get)` / `apply_worktree` 仍严格按规范化 Git 边界拦截；`global` 作用域仅作用于用户显式声明的 `scope="global"` 记录，绝不改变默认项目隔离行为；所有持久化文件与缓存保持 `0600` 权限。
- **向后兼容**：所有既有 v3 参数调用与离线账本数据零损迁移；README 速查表与 MCP 12 项安全注解由单测强制锁定一致。
