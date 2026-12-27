# Threadline v5 PRD — 前店定方案、后厂隔离施工与双层自动监工引擎

## 1. 谁遇到了什么困难，改完后能怎样使用？

- **真实协作痛点**：日常推进研发与作品打磨时，最顺手的分工是留在 **Antigravity** 中讨论方案、推演产品取舍并打磨有活人味的文字（如简历、PRD、用户提示语），而把要求高度严谨的后端代码与测试交给 **Codex（GPT）** 落地。但 v4 核心原语（`peer_audit` / `peer_optimize` / `peer_reply`）将对端固定为只读评委：
  1. `peer_try_in_worktree` 改完第 1 版后无法在同一隔离区保持可写权限继续多轮返工；
  2. 裸 `git worktree` 缺少 `.venv` / `node_modules` 等运行依赖无法跑真实单测，遇到简历等非 Git 目录直接报错；
  3. 全员强制紧凑 JSON Schema 输出，反向调用 Antigravity 打磨文稿时压伤自然语感；
  4. `install_local_mcp.py` 生成的 Antigravity 规则缺少 `trigger: always_on` 头，且模型探测缓存超过 24 小时仍会在前台阻塞 12 秒，后台异步任务依附于 MCP 进程内存易在关窗后变成僵尸单。
- **改完后怎样使用**：
  - 在 Antigravity 中定好方案后直接调用 **`peer_delegate`**：按《5+3 施工契约》自动创建带只读虚拟环境软链的 Git 水合工作树或非 Git APFS 写时复制隔离区，默认派发 `codex` 施工；
  - **双层自动监工（默认累计 ≤2 轮）**：第 1 层由 Threadline 在 Seatbelt 沙箱内独立运行 `verify_cmds`、核查 `file_scope` 越界与 `verbatim_locks` 原样锁死文案，失败直接 `resume` 原会话打回修补（遇环境阻断或重复同错即时熔断）；第 2 层由主脑核对 `required_cases` 与 `assumptions`，未达标直接调用 **`peer_iterate`** 在同一隔离区继续可写返工；
  - **点头安全落盘与后悔药（`peer_apply`）**：主目录在合入前零修改；`action="apply"` 若检测到主目录期间发生过新增改动（如先合入了并行工单 A），先在当前隔离沙箱内追平主目录差异并重跑合体测试，通过后再生成仓外 `0600` 逐文件原件备份包原子落盘；在撤回包保留期内可通过 `action="undo"` 逐字节无损回滚。
  - **双向长板与零冷卡顿**：支持 `output_mode="prose"` 无 JSON 束缚纯原稿通道（默认路由 `antigravity`）；SWR 缓存过期秒回 + 后台静默刷新；`background=true` 脱离父进程独立运行并自愈孤儿 PID。
- **验收操作与预期结果**：
  1. 离线全量单测 `python3 -B scripts/check.py`：涵盖 v4 全部回归 + v5 AST 切片、水合环境、非 Git 隔离与 `undo`、硬门禁自动打回与熔断、双单并行防串与沙箱预追平合体测试、README ↔ MCP 16 项注解一致性，100% 通过；
  2. 真机闭环探针 `python3 -B scripts/live_probe.py --mode delegate-loop --depth fast`：在隔离环境真实跑通 `Antigravity -> Codex` 契约派单、实测验收、`peer_iterate` 原隔离区连续微调、`peer_apply` 合入及 `undo` 无损撤回。

## 2. 核心模块与契约边界

1. **《5+3 施工契约》与 AST 符号级切片**（`threadline/ast_slicer.py`, `threadline/service.py`）：
   - 主脑提供 `goal`、`non_goals`、`touch_files` / `must_reuse` / `forbidden_files`、`verbatim_locks`、`verify_cmds` / `required_cases`；
   - 代码自动注入大文件 AST 符号签名大纲与函数/Hunk 窗口 + 同仓调用点索引、实时 `AGENTS.md` 指纹摘要与沙箱运行环境清单。
2. **统一隔离沙箱与预追平合入**（`threadline/sandbox.py`）：
   - `git_worktree` 自动挂载 `.venv*` / `venv` / `node_modules` 只读软链（记入 `.threadline-sandbox.json`，Seatbelt 硬件禁写源目录，变更集扫描自动忽略水合软链）；
   - `apfs_staging` 对非 Git 目录采用 `/bin/cp -c` 写时复制克隆并维护 `.threadline-baseline`；
   - `pre_rebase_and_apply_sandbox` 在主目录漂移时先于沙箱内执行不重叠同步或 `git merge-file` 三方合并并重跑 `verify_cmds`，通过后生成 `0600` 逐文件备份包落盘；`undo_applied_bundle` 校验合入后文件指纹未被二次手改后精确回滚。
3. **独立后台执行器与安全红线延续**（`threadline/worker.py`, `threadline/drivers.py`, `threadline/ledger.py`）：
   - `start_new_session=True` 独立进程 + `fcntl.flock` 有界写并发槽位 + `0600` 阶段日志与死进程自动收敛；
   - 完整保留 `THREADLINE_DEPTH` 防递归、Apple `EQHXZ8M8AV` 代码签名校验、macOS S2 Seatbelt、敏感路径脱敏、`<peer_context_evidence>` 围栏与全部持久化文件 `0600` 权限。

## 3. v5.1 增量规范：Codex 原地召唤 Antigravity 视觉救场（`peer_elevate`）与零工程垃圾架构

1. **双向长板对称闭环（`peer_elevate`）**：
   - 针对在 Codex 中启动项目但网页/前端界面/交互体验“太糙、太工程师化”的高频场景，新增 `peer_elevate`（默认路由 `antigravity`）：调用方仅提交用户任务与不满（`complaint`）、可选预览入口（`entry`）及后端测试底线（`verify_cmds`），不预设死板样式指令；
   - `threadline/visual_probe.py` 直接调用本机正式 Google Chrome `--headless=new` + 纯标准库 CDP，在单一标签页内一次完成桌面（`1280x800`）与窄屏（`390x844`）两张 `1x` 紧凑截图，并运行 DOM 体检脚本核查 `console.error` / `pageerror`、404 资源、横向溢出及 `prefers-reduced-motion: reduce` 关闭动效可读性；
   - 自动注入 350 字高密度 `ui-ux-standard` 交互标尺供 Antigravity 接管重塑；若返回 `backend_coop_requests` 且 `auto_coop=True`，自动在同一隔离沙箱内唤醒 1 轮 `codex` 补齐衍生接口字段与单测，再通过无头 Chrome 复验门禁。
2. **轻负载与零工程垃圾六项硬约束**：
   - 压缩全部 16 项 MCP 工具 Schema 描述体积 ≥30%，降低宿主每轮上下文 Token 开销；
   - 无头 Chrome 临时 Profile（`/private/tmp/tl-chrome-*`）与临时预览服务进程组在 `finally` 块当场销毁；
   - 截图仅暂存于隔离沙箱 `.threadline-tmp/shots/`（每单封顶 4 张），`peer_apply(apply|discard)` 当场整目录物理删除，主项目目录全过程 0 临时文件；
   - `prune_threadline_storage` 环形限制每项目最多保留 3 份 24h 内 `undo` 备份包（`undo` 后即刻删除）、运行日志封顶 15 条、SQLite 执行 `wal_checkpoint(TRUNCATE)`，且 `install_local_mcp.py` 改为内容幂等写盘 + 单备份滚动。

## 4. 合入与回退的验收边界

[专项审计与验证记录](AUDIT-v5.1.md)列出支持的升级路径、失败补偿和实测范围。硬门禁未通过、元数据不可信或变更摘要失配时拒绝合入。验收时可在隔离副本手改已通过的文件，确认 force 也无法绕过摘要检查。逐文件替换失败时回滚本次已写文件，撤回前先校验所有备份。
