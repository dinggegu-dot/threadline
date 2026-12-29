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
| `gate_passed=false` | 回到门禁报告。在原隔离副本返工后再预览 |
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

列表中的 `can_undo` 表示撤回包还在。实际撤回时仍会核对所属项目、工单、备份内容与当前文件。`gc` 会回收过期项。`force` 可能覆盖手改，不能与预览确认值一起使用，也不能跳过文件路径和已验收内容检查。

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

5.1 生成的撤回包可按当时的写入规则推断原有文件权限。若旧包包含新增文件，权限无法可靠推断，默认撤回会停止。先核对并备份变更。旧 `peer_try_in_worktree` 只有 Git 回退补丁，不提供绑定预览或逐文件自动撤回。

[返回首页](../README.md) · [安装与恢复](INSTALL.md) · [架构与约束](ARCHITECTURE.md)
