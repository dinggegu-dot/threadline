# Threadline v5.1 · 双平台双向专长共生、原地视觉救场与零垃圾隔离监工引擎

> **不造第三方套壳 UI，不买中转云 API，不留一丝工程垃圾——无论你从 Antigravity 还是从 Codex 开局，都能留在当前窗口调用对端最强长板：在 Antigravity 聊透方案可派 Codex 在水合隔离区严谨写后端跑单测（`peer_delegate`）；在 Codex 觉得网页/交互太糙太工程师化，可原地召唤 Antigravity 通过无头 Chrome 实拍真图重塑体验并自动同沙箱前后端联调（`peer_elevate`）。默认在合入或丢弃后清除隔离沙箱与临时截图。**

[设计初衷](#一设计初衷为什么会有-threadline) · [v5 核心升级](#二核心机制前店后厂如何契约派单双层监工与无损合入) · [信息呈现与状态治理](#三信息呈现与状态治理为什么切软件不丢进度与硬约束) · [技术框架与代码/模型边界](#四技术框架哪些由代码执行哪些由模型处理) · [快速挂载与实机验证](#五两分钟一键挂载与回归验证)

---

## 一、设计初衷：为什么会有 Threadline？

在日常深度研发、写作与作品集打磨中，很少有人只依赖单一 AI 编程软件——我们会同时使用 **Google Antigravity（AGY）**、**OpenAI Codex**、**Anthropic Claude Code** 与 **DeepSeek Harness（DSH）**，让不同模型的长处互相补位。但真正重度混用时，会反复撞上四个极具体的摩擦：

1. **手工 `/handoff` 极其割裂**：每当做完一步想请另一家独立审稿，或对当前设计不满意想让对面换个思路，都要先让当前软件总结交接词 → 切窗口 → 粘贴背景 → 再把意见搬回来；
2. **单次传话无法闭环且等待漫长**：改完一轮代码没法直接回到**对方刚才那个会话**做纯增量复核；每次呼叫冷启动 + 多轮读盘导致窗口干等 1~3 分钟；
3. **硬约束、多目录与全局基线反复摩擦**：30 轮前定下的项目红线容易被聊天滑窗挤丢；跨项目长期基线需在多个目录逐一删改与投递；切窗口后对端对未读消息毫无感知；
4. **早期套壳工作台的教训（v1 → v4 的产品演进）**：在早期 v1（已完整封存于 `archive/v1-workbench` 分支）中，我曾尝试用独立网页工单台与前置决策板统一接管多 Agent。但真实日常使用证明：复杂创作是在“看结果 → 微调”中动态涌现的，外层网页壳会把人拽离原生桌面交互手感。

因此 **Threadline 彻底放弃第三方聊天壳**，作为**纯本机标准 MCP 协同引擎**原生嵌入每一款 AI 编程软件；v5.0.0 在全面继承 v4 毫秒级本地底座与全部安全红线的基础上，将协作范式从“只读评委传话”升级为**「前店共创定方案 + 后厂统一水合隔离施工 + 双层自动监工（≤2 轮）+ 沙箱预追平安全合入与一键 `undo`」**闭环。

![Threadline 系统架构：四大内置原生宿主、harnesses.json 零代码扩展、标准 MCP 原语与确定性底座](docs/assets/threadline-architecture.png)

---

升级前请先处理需要保留的旧 v5 在途工单。缺少仓外校验摘要的旧隔离区需重新派单。合入前会检查验收状态和文件指纹，`force=true` 也不能跳过这两项。多文件更新逐个原子替换，写入异常时尝试恢复。详见[审计结果与验证边界](docs/AUDIT-v5.1.md)。

## 二、核心机制：前店后厂如何契约派单、双层监工与无损合入？

Threadline 将任意本地 AI 编程软件抽象为统一的 **可插拔适配器协议**（零拷贝本地会话直读 + 过期秒回 SWR 探测缓存 + 安全沙箱执行 + 原生 `session_id` 续聊 + `code`/`prose` 双模输出），内置四大一等公民引擎并通过 `~/.local/share/threadline/harnesses.json` 支持零代码接入未来新 CLI：

1. **《5+3 施工契约》派单与双层自动监工（`peer_delegate` + `peer_iterate`）**：
   - 主脑提炼 5 项意图边界（`goal`/`non_goals`、`touch_files`/`must_reuse`/`forbidden_files`、`verbatim_locks` 原样锁死文案、`verify_cmds`/`required_cases`、`assumptions`/`pushback` 回传槽），Threadline 代码自动注入 3 项仓库硬锚点（AST 符号大纲与引用切片、实时 `AGENTS.md` 摘要、隔离区运行环境清单）；
   - **第 1 层确定性硬门禁**：Threadline 在锁定于隔离沙箱的 Seatbelt 中独立运行 `verify_cmds`、核查文件越界与 `verbatim_locks` 字面量，未通过直接在底层 `resume` 唤醒原会话当场修补（遇环境阻断或连续相同错误立即智能熔断）；
   - **第 2 层主脑方案核验与连续返工**：`peer_iterate` 支持在**同一隔离沙箱**保留 `workspace-write` 权限与原生 `resume` 缓存连续打磨第 2、第 3 版（自动监工累计上限默认 2 轮）。
2. **统一隔离沙箱（`IsolatedWorkspace`）：Git 水合环境 + 非 Git APFS 副本**：
   - Git 仓库在 Dirty-Aware `git worktree` 基础上自动挂载 `.venv*` / `node_modules` 只读软链（Seatbelt 硬件禁写源目录，独立 `TMPDIR` / `PYTHONPYCACHEPREFIX`），让 Codex 在隔离区真能跑起全量单测；
   - 非 Git 目录（如简历目录、独立方案文件夹）自动通过 macOS APFS `cp -c` 建立零双倍空间占用的写时复制隔离副本，体验与代码仓完全统一。
3. **多工单并行雷达、沙箱预追平合体测试与一键撤回（`peer_apply`）**：
   - 每张工单拥有可读 `task_slug`，派单前自动扫描在途工单文件交集预警（支持 `stack_on` 堆叠），多单并行时拦截含糊 `"latest"` 防串单；
   - `action="apply"` 若检测到主目录在派单期间有新增改动（如刚合入了并行单 A），**先在当前隔离沙箱内追平主目录差异并重跑合体测试**，全绿后再建立仓外 `0600` 逐文件原件备份包原子落入主目录；`action="undo"` 在备份保留期内按原字节撤回。每项目最多保留 3 份 24 小时内的撤回包，成功撤回即删除。
4. **双向长板释放（`output_mode="prose"`）与脱离父进程的真后台执行器**：
   - 工程默认路由 `codex`；润色简历、打磨文案或方案叙事支持 `output_mode="prose"`（默认路由 `antigravity`，免除紧凑 JSON 束缚，保住文字呼吸感与活人味）；
   - `background=true` / `async_mode=true` 拉起 `start_new_session` 独立后台子进程（带 `0600` 阶段日志、有界并发锁与孤儿 PID 存活自愈），关掉宿主窗口也不丢单；探测缓存过期也 `<5ms` 先返回旧快照并后台静默刷新，彻底消除冷启动卡顿。

![Threadline 核心交互机制：跨软件原会话多轮复核与冻结快照并发盲审会诊](docs/assets/threadline-multiturn-flow.png)

---

## 三、信息呈现与状态治理：为什么切软件不丢进度与硬约束？

- **Return Here, Persist There + 未读脉冲（`inbox_pulse`）**：跨端结果原地呈现且脱敏落盘到本机 `0600` 账本（`~/.local/share/threadline/ledger.sqlite`）；一旦对端投递了交接便签或后台异步单跑完，下次调用任意 Threadline 工具即自动附带 1 行 `inbox_pulse` 提醒。
- **双层共享记忆板（`peer_pin_memory`）**：支持 `project`（默认）与 `global`（跨工作区共享）双层作用域，支持 `add` / `upsert`（按 `key`/`title` 幂等覆盖并留存 `supersedes_id` 审计链）/ `batch_upsert` / `list` / `remove` 与可选 `ttl_hours` 过期时间，跨端呼叫按 `constraint` 最高优先最多注入 25 条。
- **项目短别名 + 可选 `workspace` + 平行目录组（`peer_link_workspaces`）**：所有工具均可省略 `workspace`（默认当前目录）或直接传短别名（如 `afr` / `threadline` / `finance`）；同时严格保持未绑定嵌套独立子 Git 仓库的边界隔离。
- **紧凑报文（Compact Envelope）**：MCP stdio 输出紧凑 JSON，默认去除重复会话块与冗余模型列表，大幅节省宿主上下文 Token（单条工具 JSON 文本上限 32 KiB，超限时返回 `truncated=true`）。

![Threadline 信息呈现与状态治理：项目置顶共识板、广播信箱、平行目录项目组与磁盘真相校准](docs/assets/threadline-shared-state.png)

### 四大内置引擎能力矩阵 + `harnesses.json` 零代码扩展

| 引擎 ID（别名） | 会话历史直读机制 | 沙箱、三档路由与多轮续聊 | 图片审阅机制 | 单次 `model` 覆盖 | 工作区外只读路径 |
|---|---|---|---|---|---|
| `codex` | 零拷贝直读 `~/.codex` SQLite WAL + 倒序 `LIMIT` | 原生 `read-only` / `workspace-write` + `-c model_reasoning_effort` + `--no-subagents` + `exec resume` | 原生 CLI 附件（`-i`） | 支持（`-m`） | 支持（提示词自动告知） |
| `antigravity` (`agy`) | 零拷贝直读 `conversation_summaries.db` + 尾部快读 `transcript.jsonl` + Artifacts | Apple `EQHXZ8M8AV` `(inode,mtime)` 安全签名缓存 + macOS S2 Seatbelt + `--effort` 分档 + `--resume` | 多模态工具读取（Seatbelt 只读放行 + `read_file`） | 支持（`--model`） | 支持（Seatbelt 显式只读放行） |
| `claude_code` (`claude`) | 带 mtime 头缓存直读 `~/.claude/projects/*/*.jsonl`（按真实 `cwd` 匹配中文路径） | macOS S2 Seatbelt + `--permission-mode plan` 只读工具白名单 + `claude -r` | 多模态工具读取（`--add-dir` + Seatbelt 只读 + `Read`） | 支持（`--model`） | 支持（`--add-dir` + Seatbelt 只读） |
| `deepseek` (`dsh`) | 明文 JSONL 直读；压缩 `.zstd` 头单次批量 Node / Python 3.14+ / `zstd` 解码 + mtime 缓存 | `dsh --profile headless --json` 原生 `read-only` / `workspace-write` + `--session-id` | 不支持（显式报 `unsupported_capability`） | 不支持（显式报错） | `read-only` 下不支持显式传外部 `focus_files` |
| 自定义 CLI (`harnesses.json`) | 可选 `sessions_jsonl_dir` 带缓存 JSONL 直读 | **仅在具备受验证 macOS S2 Seatbelt（`sandbox-exec`）时启用**（非 macOS 或缺失时 fail-closed 拒绝） | 不支持（显式报错） | 配置 `model_flag` 时支持 | 支持（Seatbelt 显式只读放行） |

### 16 个标准 MCP 工具与副作用边界速查

| 工具名 | 核心作用 | `readOnlyHint` | `openWorldHint` | 实际写入范围（项目文件 / 0600 账本 / 隔离沙箱） |
|---|---|---|---|---|
| `peer_delegate` | 按《5+3 施工契约》在统一隔离区（Git 水合环境 / 非 Git APFS 副本）派单施工，并在 Seatbelt 内独立执行 `verify_cmds` 与边界校验自动打回（支持 `code`/`prose`、`task_slug`、`stack_on`、`background`） | `false` | `true` | **主工作区零写入**；仅操作隔离沙箱目录与本机 `0600` 账本/运行日志 |
| `peer_elevate` | 留在当前窗口（如 Codex）原地召唤主创引擎（默认 `antigravity`）接管重塑粗糙网页/交互/文案：无头 Chrome 双视口真图体检 → 注入 UI/UX 标尺重构 → 按需同沙箱唤醒 `codex` 补后端字段 → 零报错零溢出复验 | `false` | `true` | **主工作区零写入**；临时截图仅存于隔离沙箱内，合入或丢弃时整棵物理清除，无头 Chrome Profile 当场即焚 |
| `peer_iterate` | 对指定 `task_slug` 在**同一隔离沙箱**通过原生 `resume` 继续可写返工或微调并重跑硬门禁（支持主脑自动复核与用户多轮打磨） | `false` | `true` | **主工作区零写入**；仅更新对应隔离沙箱与 `0600` 账本 |
| `peer_apply` | 管理隔离工单收口与零垃圾回收：`list` 查看在途/可撤回单；`apply` 执行沙箱预追平 + 合体测试 + `0600` 备份后合入并当场删除沙箱与临时截图；`discard` 丢弃清理；`undo` 无损撤回并消费备份；`gc` 清理过期缓存 | `false` | `false` | `list`/`discard`/`gc` 主工作区零写入；仅显式 `apply` / `undo` 经冲突与指纹核验后原子更新主工作区目标文件 |
| `bridge_status` | 毫秒级并行 SWR 探测全部已注册软件状态与模型、短别名、在途施工单、父子嵌套仓活跃度、未读数与后台任务数 | `true` | `false` | **不修改项目文件与业务记录**（首次连接初始化/核验 `0600` 账本与探测缓存） |
| `peer_sync_context` | 零拷贝紧凑上下文同步：拉取单端或全网最新会话、实时 `AGENTS.md` 摘要、在途工单、置顶共识、未读信箱与 Git 漂移校准 | `false` | `false` | **项目文件零写入**；`mark_inbox_read=true`（默认）时仅更新本机 `0600` 账本收件箱已读状态 |
| `peer_audit` | 呼叫指定对端软件在只读沙箱内做 P0/P1/P2 独立审计（支持三档 `depth`、AST 符号级切片预内联、反幻觉证据校验与 `async_mode`） | `true` | `true` | **项目文件零写入**；向目标模型发送脱敏上下文并在 `0600` 账本及对端会话留痕 |
| `peer_optimize` | 对当前成果不满意时，呼叫对端在只读沙箱内输出优化方案或 `output_mode="prose"` 纯自然语言改写原稿 | `true` | `true` | **项目文件零写入**；向目标模型发送脱敏上下文并在 `0600` 账本及对端会话留痕 |
| `peer_reply` | 基于同项目组 `exchange_id`（支持 `"latest"` 免记随机码）纯增量 Delta Diff 原生只读续聊复核 | `true` | `true` | **项目文件零写入**；跨未绑定项目的 `exchange_id` 直接拒绝访问 |
| `peer_panel` | 基于冻结预内联快照并发会诊（1~6 个非宿主对端，隔离单端故障，输出共识与分歧矩阵，支持 `depth` 与 `async_mode`） | `true` | `true` | **项目文件零写入**；单端故障记入 `failed_runtimes` 并在 `0600` 账本记录汇总与子会话 |
| `peer_try_in_worktree` | 向后兼容 v4 Dirty-Aware 隔离 Git 工作树试改（`run`）、带 `0600` 回退补丁合入（`apply`）与丢弃（`discard`） | `false` | `true` | `run`/`discard` **主工作区零写入**；仅显式 `action="apply"` 经漂移校验并落盘 `0600` 仓外备份后合入主工作区 |
| `peer_pin_memory` | 管理跨软件共享记忆板：支持 `add` / `upsert` / `batch_upsert` / `list` / `remove`、`project`/`global` 双层作用域与可选 `ttl_hours` | `false` | `false` | **项目文件零写入**；仅写入本机 `0600` 账本（全输出带证据围栏，`remove` 严格校验项目归属） |
| `peer_send_message` | 向指定软件或 `*`（全体对端广播）投递 `project`/`global` 异步交接便签，按接收端独立已读并触发未读脉冲 | `false` | `false` | **项目文件零写入**；仅写入本机 `0600` 账本 |
| `peer_link_workspaces` | 绑定/解绑平行关联目录（`link`/`unlink`/`list`）及注册/管理项目短别名（`alias`/`unalias`/`aliases`） | `false` | `false` | **项目文件零写入**；仅写入本机 `0600` 账本 |
| `peer_search_history` | 并发极速按关键词跨同项目组全部已接入软件会话、置顶共识板与共享账本检索历史讨论 | `true` | `false` | **不修改项目文件与业务记录**（结果全量脱敏并加围栏） |
| `peer_jobs` | 列出或查询脱离父进程的异步后台任务状态、阶段心跳日志与最终结果（带孤儿 PID 存活自愈与 `wait_sec` 短轮询） | `true` | `false` | **不修改项目文件与业务记录**；严格按项目组校验 `job_id` 归属 |

---

## 四、技术框架：哪些由代码执行，哪些由模型处理？

Threadline 的核心工程原则是**严格拆分 AI 认知判断与确定性系统工程**——任何关乎安全、隐私、缓存失效校验、存储解析、并发隔离、证据核验与状态一致性的职责绝不交给模型“自觉遵守”，全部由零第三方依赖的 **Python 3 标准库代码**硬性兜底：

![Threadline 技术框架与职责边界：确定性 Python 标准库代码 vs 各端原生 AI 模型](docs/assets/threadline-ai-vs-code.png)

---

## 五、两分钟一键挂载与回归验证

### 1. 自动挂载到本机全部已安装宿主（自动创建时间戳备份）

```bash
# 先预览将被检测与挂载的宿主配置（不写盘）
python3 -B scripts/install_local_mcp.py --dry-run

# 自动备份并注册至本机 Antigravity / Codex / Claude Code / DeepSeek Harness
python3 -B scripts/install_local_mcp.py
```

### 2. 常用命令与全量回归测试

```bash
# 1. 离线全量单测（零账号、零网络，含 README ↔ MCP 16 项安全注解一致性与零垃圾 GC 校验）
python3 -B scripts/check.py

# 2. 本机实机 Codex -> Antigravity 原地网页视觉实拍救场与零残留探针
python3 -B scripts/live_probe.py --mode elevate-ui --depth fast --host codex --target antigravity

# 3. 本机实机 Antigravity -> Codex 契约施工监工闭环探针
python3 -B scripts/live_probe.py --mode delegate-loop --depth fast --host antigravity --target codex

# 4. 本机实机两轮只读连续对话探针
python3 -B scripts/live_probe.py --mode roundtrip --depth fast --host antigravity --target codex
```

- v5 前店后厂隔离监工 PRD：[docs/PRD-v5-supervised-delegation.md](docs/PRD-v5-supervised-delegation.md)
- v4 100× 优化 PRD 与实测指标：[docs/PRD-v4-100x.md](docs/PRD-v4-100x.md)
- v3 通用总线 PRD：[docs/PRD-v3-universal-mesh.md](docs/PRD-v3-universal-mesh.md)
- 历史版本归档：原 v1 网页工单台与 9 角色编排系统（含 718 项回归）完整封存于 `archive/v1-workbench` 分支。
- 许可证：[MIT](LICENSE)
