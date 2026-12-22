# Threadline v4 · 100× 极速多软件通用原生 AI 直连协同总线

> **不造第三方套壳 UI，不买中转云 API，不手写 `/handoff`——用纯本机 Python 标准库 MCP 协议总线，把 Google Antigravity、OpenAI Codex、Anthropic Claude Code 与 DeepSeek Harness 连接成毫秒级本地同步、单轮直出快审、增量续聊、异步不卡窗的协同网络。**

[设计初衷](#一设计初衷为什么会有-threadline) · [v4 核心升级](#二核心机制多软件如何极速直连增量续聊并发盲审与异步派单) · [信息呈现与状态治理](#三信息呈现与状态治理为什么切软件不丢进度与硬约束) · [技术框架与代码/模型边界](#四技术框架哪些由代码执行哪些由模型处理) · [快速挂载与实机验证](#五两分钟一键挂载与回归验证)

---

## 一、设计初衷：为什么会有 Threadline？

在日常深度研发、写作与作品集打磨中，很少有人只依赖单一 AI 编程软件——我们会同时使用 **Google Antigravity（AGY）**、**OpenAI Codex**、**Anthropic Claude Code** 与 **DeepSeek Harness（DSH）**，让不同模型的长处互相补位。但真正重度混用时，会反复撞上四个极具体的摩擦：

1. **手工 `/handoff` 极其割裂**：每当做完一步想请另一家独立审稿，或对当前设计不满意想让对面换个思路，都要先让当前软件总结交接词 → 切窗口 → 粘贴背景 → 再把意见搬回来；
2. **单次传话无法闭环且等待漫长**：改完一轮代码没法直接回到**对方刚才那个会话**做纯增量复核；每次呼叫冷启动 + 多轮读盘导致窗口干等 1~3 分钟；
3. **硬约束、多目录与全局基线反复摩擦**：30 轮前定下的项目红线容易被聊天滑窗挤丢；跨项目长期基线需在多个目录逐一删改与投递；切窗口后对端对未读消息毫无感知；
4. **早期套壳工作台的教训（v1 → v4 的产品演进）**：在早期 v1（已完整封存于 `archive/v1-workbench` 分支）中，我曾尝试用独立网页工单台与前置决策板统一接管多 Agent。但真实日常使用证明：复杂创作是在“看结果 → 微调”中动态涌现的，外层网页壳会把人拽离原生桌面交互手感。

因此 **Threadline 彻底放弃第三方聊天壳**，作为**纯本机标准 MCP 协同总线**原生嵌入每一款 AI 编程软件；v4.0.0 在严守全部安全红线的前提下，将本地总线压缩至毫秒级、跨端推理支持切片预内联与增量续聊、并补齐全局记忆、短别名、异步派单与 Dirty-Aware 隔离试改闭环。

![Threadline 系统架构：四大内置原生宿主、harnesses.json 零代码扩展、标准 MCP 原语与确定性底座](docs/assets/threadline-architecture.png)

---

## 二、核心机制：多软件如何极速直连、增量续聊、并发盲审与异步派单？

Threadline 将任意本地 AI 编程软件抽象为统一的 **可插拔适配器协议**（零拷贝本地会话直读 + 安全缓存探测 + 安全沙箱执行 + 原生 `session_id` 续聊 + 三档推理路由），内置四大一等公民引擎并通过 `~/.local/share/threadline/harnesses.json` 支持零代码接入未来新 CLI：

1. **毫秒级本地底座（v4 100× I/O 与探测提速）**：
   - SQLite 活跃 WAL 原生 `?mode=ro` 零拷贝直读（仅真实锁冲突回退临时拷贝），Codex 倒序 `LIMIT` 截断、AGY `transcript.jsonl` 尾部块读取、惰性凭据脱敏；
   - `verify_google_codesign` 按 `(realpath, dev, ino, mtime_ns, size)` 防篡改缓存，`agy models` / `claude auth` 内存 + `0600` 磁盘 TTL 缓存，DeepSeek `.zstd` 头单次批量 Node 解码，Git 仓单进程 `--porcelain=v2 --branch`，账本四表全量 `project_key` 索引 + FTS5 检索与并行跨端搜索。
2. **三档快审（`depth: fast | standard | deep`）× 智能切片预内联 × 反幻觉校验（`peer_audit` / `peer_optimize`）**：
   - 自动将聚焦文件与小体积脏改动（≤32KB）脱敏并附上精确行号与 SHA-256 指纹内联进首包，对端单轮推理直出结论，砍掉 3~5 轮只读工具往返；
   - 三档 `depth` 自动映射 Codex `-c model_reasoning_effort`（`low`/`medium`/`high`）+ `--no-subagents` 与 AGY 分档模型 + `--effort`；
   - 确定性交叉比对 `findings.location` 与本轮真实读盘/预内联集合，输出 `evidence_audit` 标记未核验幻觉点。
3. **纯增量原生续聊（`peer_reply` 支持 `exchange_id="latest"`）**：
   - 账本记录每轮工作区文件指纹快照；传 `exchange_id="latest"` 自动定位项目组最新活跃链头，命中原生 `resume` 时仅发送**自上一轮以来的增量 Delta Diff 与新追问**，最大化保住对端 Prompt Cache。
4. **冻结快照并发盲审（`peer_panel`）× 非阻塞异步后台单（`async_mode=true` + `peer_jobs`）**：
   - `peer_panel` 冻结同一份预内联快照并发派发，新增确定性 `verdict_agreement`（一致/分歧）与 `divergent_hotspot_files`；
   - 任意重度审计、优化、会诊或试改均可传 `async_mode=true`，**10ms 立即返回 `job_id`** 不卡宿主窗口，跑完自动落账并写入收件箱触发 `inbox_pulse`，随时用只读 `peer_jobs` 查收。
5. **Dirty-Aware 隔离试改与带备份一键合入（`peer_try_in_worktree`）**：
   - `action="run"`（默认 `include_dirty=true`）自动把主工作区当前未提交改动镜像进 detach `git worktree` 并建立独立基线提交，使 Changeset 仅包含对端新增修改；
   - `action="apply"` 默认校验主工作区未漂移、在仓外生成 `0600` 回退补丁备份后一键安全合入主目录（显式传 `force=true` 可跳过漂移拦截，但仍强制保留 `0600` 回退备份）；`action="discard"` 立即清理，并自动回收超期 72 小时的孤儿 worktree。

![Threadline 核心交互机制：跨软件原会话多轮复核与冻结快照并发盲审会诊](docs/assets/threadline-multiturn-flow.png)

---

## 三、信息呈现与状态治理：为什么切软件不丢进度与硬约束？

- **Return Here, Persist There + 未读脉冲（`inbox_pulse`）**：跨端结果原地呈现且脱敏落盘到本机 `0600` 账本（`~/.local/share/threadline/ledger.sqlite`）；一旦对端投递了交接便签或后台异步单跑完，下次调用任意 Threadline 工具即自动附带 1 行 `inbox_pulse` 提醒。
- **双层共享记忆板（`peer_pin_memory`）**：支持 `project`（默认）与 `global`（跨工作区共享）双层作用域，支持 `add` / `upsert`（按 `key`/`title` 幂等覆盖并留存 `supersedes_id` 审计链）/ `batch_upsert` / `list` / `remove` 与可选 `ttl_hours` 过期时间，跨端呼叫按 `constraint` 最高优先最多注入 25 条。
- **项目短别名 + 可选 `workspace` + 平行目录组（`peer_link_workspaces`）**：所有工具均可省略 `workspace`（默认当前目录）或直接传短别名（如 `afr` / `threadline` / `finance`）；同时严格保持未绑定嵌套独立子 Git 仓库的边界隔离。
- **紧凑报文（Compact Envelope）**：MCP stdio 输出紧凑 JSON，默认去除重复会话块与冗余模型列表，大幅节省宿主上下文 Token（`verbose=true` 按需展开全量）。

![Threadline 信息呈现与状态治理：项目置顶共识板、广播信箱、平行目录项目组与磁盘真相校准](docs/assets/threadline-shared-state.png)

### 四大内置引擎能力矩阵 + `harnesses.json` 零代码扩展

| 引擎 ID（别名） | 会话历史直读机制 | 沙箱、三档路由与多轮续聊 | 图片审阅机制 | 单次 `model` 覆盖 | 工作区外只读路径 |
|---|---|---|---|---|---|
| `codex` | 零拷贝直读 `~/.codex` SQLite WAL + 倒序 `LIMIT` | 原生 `read-only` / `workspace-write` + `-c model_reasoning_effort` + `--no-subagents` + `exec resume` | 原生 CLI 附件（`-i`） | 支持（`-m`） | 支持（提示词自动告知） |
| `antigravity` (`agy`) | 零拷贝直读 `conversation_summaries.db` + 尾部快读 `transcript.jsonl` + Artifacts | Apple `EQHXZ8M8AV` `(inode,mtime)` 安全签名缓存 + macOS S2 Seatbelt + `--effort` 分档 + `--resume` | 多模态工具读取（Seatbelt 只读放行 + `read_file`） | 支持（`--model`） | 支持（Seatbelt 显式只读放行） |
| `claude_code` (`claude`) | 带 mtime 头缓存直读 `~/.claude/projects/*/*.jsonl`（按真实 `cwd` 匹配中文路径） | macOS S2 Seatbelt + `--permission-mode plan` 只读工具白名单 + `claude -r` | 多模态工具读取（`--add-dir` + Seatbelt 只读 + `Read`） | 支持（`--model`） | 支持（`--add-dir` + Seatbelt 只读） |
| `deepseek` (`dsh`) | 明文 JSONL 直读；压缩 `.zstd` 头单次批量 Node / Python 3.14+ / `zstd` 解码 + mtime 缓存 | `dsh --profile headless --json` 原生 `read-only` / `workspace-write` + `--session-id` | 不支持（显式报 `unsupported_capability`） | 不支持（显式报错） | `read-only` 下不支持显式传外部 `focus_files` |
| 自定义 CLI (`harnesses.json`) | 可选 `sessions_jsonl_dir` 带缓存 JSONL 直读 | **仅在具备受验证 macOS S2 Seatbelt（`sandbox-exec`）时启用**（非 macOS 或缺失时 fail-closed 拒绝） | 不支持（显式报错） | 配置 `model_flag` 时支持 | 支持（Seatbelt 显式只读放行） |

### 12 个标准 MCP 工具与副作用边界速查

| 工具名 | 核心作用 | `readOnlyHint` | `openWorldHint` | 实际写入范围（项目文件 / 0600 账本 / 隔离 Worktree） |
|---|---|---|---|---|
| `bridge_status` | 毫秒级并行缓存探测全部已注册软件状态与模型、项目短别名、关联目录组、未读数、后台任务数与最新会话头 | `true` | `false` | **不修改项目文件与业务记录**（首次连接初始化/核验 `0600` 账本与探测缓存） |
| `peer_sync_context` | 零拷贝紧凑上下文同步：拉取单端或全网（`from_runtime="all"`）最新会话、项目+全局置顶共识、未读信箱与单进程 Git 漂移校准 | `false` | `false` | **项目文件零写入**；`mark_inbox_read=true`（默认）时仅更新本机 `0600` 账本收件箱已读状态 |
| `peer_audit` | 呼叫指定对端软件在只读沙箱内做 P0/P1/P2 独立审计（支持三档 `depth`、SHA-256 切片预内联、反幻觉证据校验与 `async_mode`） | `true` | `true` | **项目文件零写入**；向目标模型发送脱敏上下文并在 `0600` 账本及对端会话留痕（`async_mode=true` 时另写 `0600` 账本 `async_jobs` 与完成提醒） |
| `peer_optimize` | 对当前成果不满意时，呼叫对端在只读沙箱内独立诊断并回传 1–3 套优化方案（支持三档 `depth`、预内联与 `async_mode`） | `true` | `true` | **项目文件零写入**；向目标模型发送脱敏上下文并在 `0600` 账本及对端会话留痕（`async_mode=true` 时另写 `0600` 账本 `async_jobs` 与完成提醒） |
| `peer_reply` | 基于同项目组 `exchange_id`（支持 `"latest"` 免记随机码）纯增量 Delta Diff 原生续聊复核（支持 `depth` 与 `async_mode`） | `true` | `true` | **项目文件零写入**；跨未绑定项目的 `exchange_id` 直接拒绝访问（`async_mode=true` 时另写 `0600` 账本 `async_jobs` 与完成提醒） |
| `peer_panel` | 基于冻结预内联快照并发会诊（1~6 个非宿主对端，隔离单端故障，输出共识与分歧矩阵，支持 `depth` 与 `async_mode`） | `true` | `true` | **项目文件零写入**；单端故障记入 `failed_runtimes` 并在 `0600` 账本记录汇总与子会话（`async_mode=true` 时另写 `async_jobs`） |
| `peer_try_in_worktree` | Dirty-Aware 隔离 Git 工作树试改（`action="run"` 默认带入未提交改动）、带 `0600` 回退备份安全合入（`apply`）与丢弃清理（`discard`） | `false` | `true` | `run`/`discard` **主工作区零写入**（仅操作隔离 Worktree 与 `0600` 账本）；仅显式 `action="apply"` 时经漂移校验（`force=true` 可显式覆写）并落盘 `0600` 仓外备份后合入主工作区 |
| `peer_pin_memory` | 管理跨软件共享记忆板：支持 `add` / `upsert` / `batch_upsert` / `list` / `remove`、`project`/`global` 双层作用域与可选 `ttl_hours` | `false` | `false` | **项目文件零写入**；仅写入本机 `0600` 账本（全输出带证据围栏，`remove` 严格校验项目归属） |
| `peer_send_message` | 向指定软件或 `*`（全体对端广播）投递 `project`/`global` 异步交接便签，按接收端独立已读并触发未读脉冲 | `false` | `false` | **项目文件零写入**；仅写入本机 `0600` 账本 |
| `peer_link_workspaces` | 绑定/解绑平行关联目录（`link`/`unlink`/`list`）及注册/管理项目短别名（`alias`/`unalias`/`aliases`） | `false` | `false` | **项目文件零写入**；仅写入本机 `0600` 账本 |
| `peer_search_history` | 并发极速按关键词跨同项目组全部已接入软件会话、置顶共识板与共享账本检索历史讨论 | `true` | `false` | **不修改项目文件与业务记录**（结果全量脱敏并加围栏） |
| `peer_jobs` | 列出或查询 `async_mode=true` 派发的异步后台跨端任务状态与最终结果（支持 `wait_sec` 短轮询） | `true` | `false` | **不修改项目文件与业务记录**；严格按项目组校验 `job_id` 归属 |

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
# 1. 离线全量单测（零账号、零网络，含 README ↔ MCP 12 项安全注解自动一致性校验）
python3 -B scripts/check.py

# 2. 查看本机全网多引擎状态、短别名与跨软件时间线
python3 -B -m threadline.cli status --workspace .

# 3. 幂等更新一条跨所有工作区生效的全局长期记忆
python3 -B -m threadline.cli pin --action upsert --scope global --category milestone --key core-projects --title "核心项目总览" --content "..."

# 4. 本机实机两轮连续对话探针（Round 1 fast 预内联审计 + Round 2 latest 纯增量原生续聊）
python3 -B scripts/live_probe.py --mode roundtrip --depth fast --host antigravity --target codex
```

- v4 100× 优化 PRD 与实测指标：[docs/PRD-v4-100x.md](docs/PRD-v4-100x.md)
- v3 通用总线 PRD：[docs/PRD-v3-universal-mesh.md](docs/PRD-v3-universal-mesh.md)
- 历史版本归档：原 v1 网页工单台与 9 角色编排系统（含 718 项回归）完整封存于 `archive/v1-workbench` 分支。
- 许可证：[MIT](LICENSE)
