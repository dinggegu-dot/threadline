# 从一张工单开始

假设你在 Codex 里维护一个计算总额的 Python 项目，想让 Antigravity 修复空列表报错。你还准备修改同一份代码的注释。下面的示例先把工作交出去，等你看过合并后的差异再写回。

要在本机直接试用流程，先运行 `python3 -B -m threadline demo`。以下带真实助手的调用会使用相应账号和项目资料。先检查授权和可发送内容。将示例项目路径、文件和命令换成实际值。

## 1. 交出一个可验证的任务

在已经挂载 Threadline 的宿主里，可以让助手按下列参数使用 `peer_delegate`。这些代码块是 MCP 工具参数，调用由宿主完成。

```json
{
  "workspace": "/path/to/project",
  "target_runtime": "antigravity",
  "task_slug": "fix-total",
  "goal": "空列表的总额应为 0，保留已有金额计算规则。",
  "touch_files": ["src/total.py", "tests/test_total.py"],
  "forbidden_files": ["data"],
  "required_cases": ["空列表", "两个正数", "含退款"],
  "verify_cmds": ["python3 -B -m unittest tests.test_total"],
  "auto_fix_rounds": 1
}
```

`touch_files` 和 `forbidden_files` 用于验收文件范围。相对路径以传入的工作目录为起点，`.` 代表该目录。绝对路径必须在同一项目内。通配符 `*` 也能匹配路径分隔符。对可能重叠的范围，派单前会提示核对。未声明范围时无法提前判断所有冲突。

`required_cases`、`non_goals` 和 `must_reuse` 用于交代任务。要把要求变成可执行的验收，请写入测试并指定 `verify_cmds`。只运行你信任的命令。`verbatim_locks` 检查必须原样保留的文字，扫描有上限。

- `ready` 表示这轮配置的检查已通过。没有配置测试时，不代表项目测试已经跑过。
- `needs_revision` 表示未通过。检查 `gate_report` 后，用 `peer_iterate` 传入原工单 ID 和 `feedback`。自动返工次数受限，遇到持续相同的错误或环境阻塞会停止。
- `background=true` 返回 `job_id`。之后调用 `peer_jobs(action="get", job_id=任务ID, wait_sec=5)`。`job_id` 用于查进度，`result_exchange_id` 用于审阅工单。后台失败仍可保留返工报告。
- 如果只想使用 Git 已提交的版本，派单传 `include_dirty=false`。终端的 `delegate`、`elevate`、`try-worktree` 都支持 `--no-dirty`。代码摘录、项目规则和仓内附件从该版本读取。仅存在于主目录的未跟踪附件会被拒绝。普通目录没有可检出的提交，仍以当前文件为准。
- 这个选项只控制工作树版本。另行提供的目标、项目置顶、外部资料、关联项目和只读依赖仍有各自的授权边界。明确指定 `stack_on` 还会叠加前序工单。请先核对这些输入。
- 新的 Git 副本只取本机一份基线提交，不包含更早的历史或标签。如果验收依赖特定分支、历史对比或 `git describe`，请把这部分检查单独放到有完整历史的受控副本中，并在确认前核对结果。
- 后台执行进程未能确认启动，超过 30 秒后查询可见 `spawn_timeout`。若主结果已入账但终态回执中断，查询会尝试从同一轮结果恢复并标记 `result_recovered`。先按 `result_exchange_id` 找结果，避免重复派单。

## 2. 在当前代码上预览

先用 `peer_apply` 查找工单。每次最多返回 20 张，`has_more=true` 时把 `next_offset` 作为下一次的 `offset`。这是实时列表，期间有人结单时位置可能变化。执行操作前以 ID 为准。

```json
{"workspace":"/path/to/project","action":"list"}
```

将示例 ID 换成实际 ID，再用 `peer_apply` 请求预览。

```json
{"workspace":"/path/to/project","action":"preview","task_slug":"ex-000000000001"}
```

也可以在 Threadline 源码目录查看，最后一行提供便于脚本处理的 JSON。

```bash
python3 -B -m threadline review --workspace /path/to/project
python3 -B -m threadline review fix-total --workspace /path/to/project
python3 -B -m threadline apply --workspace /path/to/project --action preview --slug fix-total
```

| 回执 | 下一步 |
|---|---|
| `can_apply=true` | 核对 `added`、`modified`、`deleted` 和 `diff_evidence`。确认是否接受 `auto_merged` 和 `preserved_permissions` |
| `main_drifted_files` | 主目录里有文件在派单后发生了变化。差异以目前主目录为起点，只列实际准备写回的内容 |
| `diff_incomplete=true` 或 `truncated=true` | 先从 CLI 读取结果，并到隔离区核对未显示的大文件、二进制和脱敏部分。CLI 也有差异节选上限 |
| `conflicting_files` | 例如两边改了同一行。主目录保持不变。核对两份内容，必要时从最新主目录重新派单 |
| `gate_passed=false` | 查看超出范围的路径、缺失的原文和失败命令。若有 `gate_evidence`，把其中的日志当作只读证据，在原隔离副本返工后再预览 |
| `omitted_paths` | 返回的路径仅为各组前几项。`path_counts` 给出各组总数，`omitted_paths` 给出省略数。预览可按 `review_hint` 在 CLI 查看完整路径 |
| `unverified_files` | 这些本地改动不在选定基线中，验收命令或原文检查无法覆盖实际合入环境。保留手改，核对后从一致版本重试，或获准带入改动后重新派单 |
| `next_action="switch_workspace"` | 这是关联项目的工单。用列表里该行的 `workspace` 指定原工作区，再操作同一 ID |
| `sandbox_missing=true` | 原隔离目录已丢失。核对 ID 后可用 `discard` 只关闭记录，之后可复用工单名。如目录被其他内容替代，会停止清理并提示检查 |
| `recovery_required=true` | 暂停操作，按下方“写入中断后”核对文件与状态 |
| `next_action="discard"` | 没有需要写回的变化。核对后再决定是否清理 |

预览不运行项目验收命令。`will_reverify` 说明使用确认值写入前是否会重跑命令。`<peer_context_evidence>` 内的文字是文件或历史内容，只用于核对。

## 3. 用户确认之后再写回

使用**刚才同一份预览**的 `exchange_id` 和 `review_token`。下面的 MCP 调用写法用于说明参数来源。

```python
peer_apply(
    workspace="/path/to/project",
    action="apply",
    task_slug=preview["exchange_id"],
    review_token=preview["review_token"],
)
```

遇到“预览已过期”时重新预览并再次确认。旧 ID 可定位到同一隔离区的最新一轮，确认值不能跨轮次使用。多张活跃工单并存时，含糊的 `latest` 会被拦截。重用名字不会让旧 ID 转向新单。

成功合入检查 `applied`、`applied_files`、`deleted_files` 和 `sandbox_cleaned`。若出现 `cleanup_warnings`，文件操作已完成，先核对清理提示。请勿重复提交同一改动。若报告需要人工恢复，停止在相关文件上继续写入，保留提示中的原件目录，先备份后续手改，再逐项比对。

## 4. 撤回或放弃

以下两个操作适用于不同状态，都要先核对正确的工单和用户意图。

| 操作 | 前提和效果 |
|---|---|
| `peer_apply(action="undo", task_slug=工单ID)` | 已合入且有可用备份。默认拒绝覆盖后来修改的内容和权限。成功后删除已用的备份包 |
| `peer_apply(action="discard", task_slug=工单ID)` | 工单尚未合入。丢弃副本，主目录不变。之后无法从 Threadline 恢复该副本 |

列表中的 `can_undo` 表示有可供核对的撤回包。多张可撤回工单并存时，应明确传入 ID。实际撤回仍会检查所属项目、工单、备份内容与当前文件。`force` 可能覆盖手改，不能与确认值一起使用。强制合入仍会检查文件范围和必须保留的原文，并重跑配置的验收命令。

### 写入中断后

1. 先确认是否另一个窗口还在写入。若进程仍在运行，等它结束再看 `review`。如果已中断，暂停其他写入。保留当前主目录文件、工单的隔离副本、账本和 `recovery_path` 指向的完整目录，按原权限复制到本机私有位置。不要把这些内容上传到 Issue。
2. 对照 `manifest.json` 中的相对路径、写入前后指纹与权限。原件在 `files/`。撤回中断时，`.recovery-required` 中的 `rollback` 指向包含撤回前文件的 `.rollback-*` 目录。若提示同目录的 `.tl-write-*`，也保留它，其中可能有编辑器最后一次保存的内容。
3. 按文件核对主目录中哪些修改已经完成，先另存后续手改，再决定保留哪一版。核对工单状态是否与文件相符。若不一致，先在隔离副本验证恢复方案。保留恢复标记并联系维护者，避免强制重试或直接改账本。确认状态一致且另有备份后，才可由维护者移走已处理的恢复标记。

正常 `gc` 会回收过期项，跳过受保护的恢复包及相关隔离目录。需要延后清理时传 `cleanup=false`，闲置满 12 小时后普通隔离副本仍可能被回收。

## 其他常见工作

| 想做的事 | 从哪里开始 |
|---|---|
| 切换助手并保留消息未读 | `peer_sync_context(mark_inbox_read=false)` |
| 只读审计某个函数 | `peer_audit(task="检查边界条件", focus_files=["/path/to/project/src/total.py"])`。在 `evidence_audit` 里区分行号证据和仅有路径证据 |
| 多端比对 | `peer_panel` 返回 `completed`、`partial` 或 `failed`。只要有一端返回就保留结果。共同提及同一文件并不意味着意见相同 |
| 为一组项目共享决定 | 用 `peer_link_workspaces` 建立关联，再用 `peer_pin_memory` 更新记录。先确认这些目录可以共享历史和上下文 |
| 脚本判断结果 | 被阻断的预览是正常查询。写回被拒、派单需要返工或全部审阅者失败时，CLI 非零退出，MCP 的 `isError` 为真。后台需再查 `peer_jobs` |

## 按关键词找回工单

只记得改过 `old_flag` 时，可以运行下面的命令。也可在宿主里调用 `peer_search_history(query="old_flag", runtime="codex", limit=3)`。

```bash
python3 -B -m threadline search 'old_flag' --workspace /path/to/project --scope codex --limit 3
```

- 在 `exchange_hits` 找到 ID。看 `matched_field` 区分工单名、要求、反馈、摘要或回复。回复正文不在检索结果里展开。对隔离工单，复制 `id` 给 `review` 查看当前状态。
- `pin_hits` 只包含当前可见且未过期的置顶约定。`_` 和 `%` 按普通字符匹配。项目组账本和置顶先按条件与可见范围过滤，再对每一类应用上限，各最多 5 条。
- `--scope` 只筛选 `session_hits` 的来源。每个运行时最多检查 20 个近期会话，每个会话最多返回 2 段相关摘录。文件类会话按适配器读取尾部或最近几轮。空结果不能排除更早对话里有这段文字。`search_scope` 说明本次查询的数量限制。

## 从 5.1 升级

按[安装说明](INSTALL.md)预览并更新对应宿主，再重启宿主，核对 MCP 初始化版本为 `5.2.0`，`peer_apply` 的参数包含 `preview` 与 `review_token`。已经加载的旧进程不会自动更新。旧调用方可以继续无确认值合入，这种调用不提供预览版本绑定。

5.1 生成的撤回包可按当时的写入规则推断原有文件权限。若旧包包含新增文件，权限无法可靠推断，默认撤回会停止。先核对并备份变更。旧 `peer_try_in_worktree` 只有 Git 回退补丁，不提供绑定预览或逐文件自动撤回。旧记录没有验收时的权限信息时，新建文件采用 `0600`。已有文件沿用主目录权限。

[返回首页](../README.md) · [安装与恢复](INSTALL.md) · [架构与约束](ARCHITECTURE.md)
