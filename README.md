# Threadline

[English](README.en.md) · [安装与升级](docs/INSTALL.md) · [使用示例](docs/WORKFLOWS.md) · [架构](docs/ARCHITECTURE.md) · [实测](docs/VALIDATION-5.2.md) · [参与开发](CONTRIBUTING.md)

让一个编程助手在独立副本里改代码，你继续在原目录工作。回来后，先看两边的改动合在一起会是什么样，再决定要不要写回。

Threadline 是运行在 Mac 上的 MCP 服务和命令行工具。它连接 Codex、Antigravity、Claude Code 和 DeepSeek Harness。核心只用 Python 标准库，真实协作复用本机已配置的助手。

## 先试一次

需要 macOS、Python 3.9+ 和 Git。在仓库根目录运行下面的命令，无需账号或安装依赖。

```bash
python3 -B -m threadline demo
```

```text
Threadline · 离线演练（模拟对端，临时项目）
1  在隔离区修改 welcome.txt，文件范围和原文检查通过。
2  预览  Hello! → Hello, Threadline!
3  合入  Hello, Threadline!
4  撤回  Hello!
临时项目、隔离区和撤回包已清理。
```

对端由本地程序模拟。隔离、文件检查、SQLite 记录、合入和撤回都在临时目录实际执行。试试在同一行插入一次手改，预览会指出冲突，最终保留你自己的版本。

```bash
python3 -B -m threadline demo --conflict
python3 -B -m threadline doctor
```

`doctor` 会检查 Git、MCP 握手、临时账本权限和 macOS 的写入隔离。它不检查账号。若当前终端本身处在沙箱里，系统可能阻止嵌套隔离，可换到 Mac 的普通终端复测。

## 把第一项工作交给另一个助手

把仓库放到长期使用的位置。以 Codex 为例，第一行只显示配置计划。确认后再执行第二行并重启宿主。需要其他宿主时见[四种宿主的安装与恢复步骤](docs/INSTALL.md)。

```bash
python3 -B scripts/install_local_mcp.py --dry-run --host codex
python3 -B scripts/install_local_mcp.py --host codex
```

先让宿主调用 `bridge_status` 检查连接，再在有对应文件和测试的项目里提出类似请求。

> 请让另一个助手在隔离副本修复空列表崩溃。仅改 `src/total.py` 和 `tests/test_total.py`，运行 `python3 -B -m unittest tests.test_total`。把实际差异和失败原因给我看，等我确认后再合入。

| 你想知道什么 | 在宿主里调用 | 如何判断 |
|---|---|---|
| 做到哪了 | `peer_apply(action="list")` | 在途工单排在前面。用 ID 区分同名任务 |
| 现在合入会怎样 | `peer_apply(action="preview", task_slug=工单ID)` | 看增删改、冲突、保留的权限和待复验命令数。预览不执行项目命令 |
| 发现遗漏 | `peer_iterate(task_slug=工单ID, feedback=修改意见)` | 留在同一副本修改，完成后重新预览 |
| 想撤回 | `peer_apply(action="undo", task_slug=工单ID)` | 先检查合入后的手改。成功后消费撤回包 |

**确认要合入时**，将预览返回的 `exchange_id` 和 `review_token` 一起传给 `peer_apply(action="apply")`。项目中纳入扫描的内容或权限、工单轮次等发生变化时，旧确认失效。已配置的验收命令会重跑。确认值仅用于比对版本，授权仍由用户决定。[查看完整调用和冲突处理](docs/WORKFLOWS.md)

也可以留在终端审阅。把示例路径换成实际项目，第二行的 `fix-total` 换成工单名或 ID。

```bash
python3 -B -m threadline review --workspace /path/to/project
python3 -B -m threadline review fix-total --workspace /path/to/project
```

忘记工单名时，可以按之前讨论过的关键词找回 ID。比如 `python3 -B -m threadline search 'old_flag' --workspace /path/to/project` 会按原样匹配下划线，并区分命中的是会话、置顶约定还是工单。[查询范围与返回字段](docs/WORKFLOWS.md#按关键词找回工单)

## 什么时候适合用

- **跨窗口接着做。** 切换助手后，用 `peer_sync_context` 查上轮决定、在途工单和未读消息。需要回到原对话时，用 `peer_reply` 追问。
- **想先听另一种判断。** `peer_audit` 标出哪些位置能找到文件或行号依据。`peer_panel` 展示各端的意见和失败项。位置可核验不代表判断一定正确。
- **交出一段修改，保留决定权。** `peer_delegate` 约定改动范围、原文和验收命令。`peer_elevate` 可在已授权的本机页面上采集静态截图，检查界面改动。

### 数据与恢复边界

- 真实模型调用可能把任务、上下文、附件或助手读取的内容发给对应供应商。先确认项目允许共享。脱敏只能处理已知格式。[数据处理和问题报告](SECURITY.md)
- Git 新工单从本机复制一份基线提交，索引、引用和对象都放在仓外。依赖旧提交或标签的命令可能失败。需要排除未提交的本地编辑时，派单加 `include_dirty=false`，或在 CLI 使用 `--no-dirty`。[查看隔离范围](docs/WORKFLOWS.md)
- 本机账本、隔离区、临时日志及撤回包默认放在 `~/.local/share/threadline/`。合入后默认删除副本。正常清理时每个项目最多保留最近 3 份且不超过 24 小时的撤回包。看到 `recovery_required` 时先保留现场，[核对恢复包](docs/WORKFLOWS.md)。长期历史请用 Git 保存。
- 预览只展示有限的文本差异。二进制、大文件、脱敏和截断会标为 `diff_incomplete`，需要另行核对。文件逐个原子替换，中途可捕获的错误会尝试补偿。多文件写入中突然断电仍需核对原件和备份。
- 本版保留 5.1 的无确认值兼容调用。旧 `peer_try_in_worktree` 使用补丁，不支持绑定预览。升级与兼容限制见[使用示例](docs/WORKFLOWS.md)。

<details>
<summary>16 个 MCP 工具和写入范围</summary>

下表的两个 Hint 是工具级声明。只读表示不修改用户项目，仍可能生成本机记录。跨助手调用需考虑目标供应商的数据边界。

| 工具 | 用途 | `readOnlyHint` | `openWorldHint` | 主要影响 |
|---|---|---|---|---|
| `bridge_status` | 查看已接入的助手和任务状态 | `true` | `false` | 本机探测与缓存 |
| `peer_sync_context` | 读取工作进度、约定与未读消息 | `false` | `false` | 默认仅将返回全文的消息标为已读。MCP 超长时可重复同步，单条超限用同一宿主的 CLI `sync` 查看 |
| `peer_audit` | 请另一端独立审阅 | `true` | `true` | 对端会话、本机账本 |
| `peer_optimize` | 获得方案或文稿 | `true` | `true` | 对端会话、本机账本 |
| `peer_reply` | 继续讨论上轮结果 | `true` | `true` | 对端会话、本机账本 |
| `peer_panel` | 多端审阅同一批材料 | `true` | `true` | 分别记录成功和失败 |
| `peer_delegate` | 隔离修改与验收 | `false` | `true` | 副本、账本、运行日志 |
| `peer_iterate` | 在原副本返工，代码模式本轮无新改动时要求修订 | `false` | `true` | 副本、账本、运行日志 |
| `peer_elevate` | 改进界面或文稿 | `false` | `true` | 副本、临时截图、账本 |
| `peer_apply` | 列单、预览、合入、撤回、丢弃、清理 | `false` | `false` | 只有显式 apply 和 undo 会写项目 |
| `peer_try_in_worktree` | 兼容旧版 Git 试改 | `false` | `true` | 显式 apply 才会写项目 |
| `peer_jobs` | 查看后台任务进度和结果 | `true` | `false` | 识别并记录异常退出的任务 |
| `peer_pin_memory` | 维护项目或全局约定 | `false` | `false` | 本机账本 |
| `peer_send_message` | 在本机助手之间留便签 | `false` | `false` | 本机账本 |
| `peer_link_workspaces` | 关联工作区或设置别名 | `false` | `false` | 本机账本 |
| `peer_search_history` | 查找会话、约定与工单 | `true` | `false` | 本机检索 |

</details>

## 验证与贡献

```bash
python3 -B scripts/check.py
python3 -B scripts/check_repository.py
```

在 2,424 条合成记录的测试中，用首轮 ID 定位同一工单的最新轮次，从解码 161 条完整记录降到 1 条。普通目录的 304 个文件在建立副本时省掉了 608 次 `cp` 启动。耗时、索引开销、测试限制和复现命令见[验收记录](docs/VALIDATION-5.2.md)。

[贡献指南](CONTRIBUTING.md) · [架构与代码入口](docs/ARCHITECTURE.md) · [5.2 产品需求](docs/PRD-reviewable-handoffs.md) · [MIT 许可](LICENSE)
