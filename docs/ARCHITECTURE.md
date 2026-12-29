# Threadline 5.2 的代码入口与边界

用户从任一宿主发起一次协作。Threadline 负责选择项目、组装上下文、创建隔离副本、执行本机检查并记录结果。对端助手负责判断和修改。写回主目录是独立操作。

```mermaid
flowchart LR
    CLI[命令行] --> Tools[公开工具契约]
    MCP[MCP stdio] --> Tools
    Tools --> Service[协作服务]
    Service --> Read[本机会话与 Git]
    Service --> Ledger[(SQLite)]
    Service --> Peer[对端助手]
    Peer --> Box[隔离副本]
    Box --> Gate[文件范围与命令验收]
    Gate --> Ledger
    Gate --> Plan[合入计划]
    Main[主目录] -->|只读比较| Plan
    Plan --> Review[预览差异与冲突]
    Review -->|确认后重新计算| Write[复验、备份、写回]
    Write --> Main
    Write --> Ledger
```

## 按问题找源码

| 需要调整什么 | 首先阅读 | 回归入口 |
|---|---|---|
| 公开参数、提示和返回大小 | [tools.py](../threadline/tools.py)、[mcp_server.py](../threadline/mcp_server.py)、[cli.py](../threadline/cli.py)、[tool_output.py](../threadline/tool_output.py) | [真实进程](../tests/test_public_entrypoints.py)、[长回执](../tests/test_tool_output.py) |
| 对端选择、会话和模型输出格式 | [service.py](../threadline/service.py)、[drivers.py](../threadline/drivers.py)、[readers.py](../threadline/readers.py)、[response_schemas.py](../threadline/response_schemas.py) | [多端替身](../tests/test_universal_mesh.py) |
| 实际送出的代码与行号 | [git_truth.py](../threadline/git_truth.py)、[ast_slicer.py](../threadline/ast_slicer.py)、[evidence.py](../threadline/evidence.py)、[panel.py](../threadline/panel.py) | [证据核对](../tests/test_evidence.py) |
| 历史、在途任务与队列 | [ledger.py](../threadline/ledger.py)、[pending.py](../threadline/pending.py)、[worker.py](../threadline/worker.py) | [历史](../tests/test_delegation_history.py)、[并行](../tests/test_pending.py)、[终态](../tests/test_outcomes.py) |
| 数据库升级与关键词检索 | [ledger_schema.py](../threadline/ledger_schema.py)、[history_match.py](../threadline/history_match.py)、[readers.py](../threadline/readers.py) | [多宿主启动](../tests/test_ledger_open.py)、[字面检索](../tests/test_history_search.py) |
| 隔离、允许范围与验收 | [sandbox.py](../threadline/sandbox.py)、[file_clone.py](../threadline/file_clone.py)、[scope.py](../threadline/scope.py)、[supervision.py](../threadline/supervision.py) | [复制](../tests/test_file_clone.py)、[范围](../tests/test_scope.py)、[派单](../tests/test_v5_supervised_delegation.py) |
| 预览、写回与撤回 | [merge_plan.py](../threadline/merge_plan.py)、[review_view.py](../threadline/review_view.py)、[file_transaction.py](../threadline/file_transaction.py)、[file_metadata.py](../threadline/file_metadata.py) | [预览和故障注入](../tests/test_review.py)、[存储](../tests/test_storage_bounds.py) |
| 宿主安装 | [安装入口](../scripts/install_local_mcp.py)、[TOML](../scripts/install_toml.py)、[文件操作](../scripts/install_files.py)、[启动入口](../scripts/serve_mcp.py) | [临时 HOME](../tests/test_install_plan.py)、[四端启动](../tests/test_host_startup.py) |

## 工单与进程

`job_id` 标识后台执行，`exchange_id` 标识账本里的一次交流或一轮结果，`task_slug` 是方便人阅读的名字。查询以项目键和隔离路径识别同一条工单，按时间、轮次和 ID 排序，复核记录所在工作区。早期 ID 可找到同一工单的最新结果。一次查询使用同一 SQLite 读快照。

`exchanges` 上的两个部分索引分别服务于项目时间顺序和精确工单路径查询。列表先取轻量字段，只为选中的结果读详情。索引会占用空间，见[复现实测](VALIDATION-5.2.md)。批量置顶会先检查所有输入，再用一次事务更新。

建表、补列、索引、历史缺失键回填与 SQLite 的 `user_version` 在同一个事务中提交。5.1 账本的版本号为 0，本版为 1。多宿主同时升级时，取得写锁后重新确认版本。当前结构的账本允许其他进程在写入时打开读取。遇到更高版本，停止升级。今后调整结构时需要同步递增 `SCHEMA_REVISION`。

关键词查询按字面匹配。对每个候选检查工作区授权，命中数达到上限后结束。新写入的回复会记录一个标志，指示 SQLite 的 ASCII 小写转换能否得到同样的 Unicode 折叠结果。旧记录及含特殊大小写的回复走 Python 比较。引号、反斜杠和换行等需要转义的查询会核对解码后的文本。旧的 `ledger_fts` 表保留，5.2 停止向它重复写回复，检索无需这张表。关键词没有命中时可能扫描全项目的账本记录。

同一个状态目录中的新派单先登记工单名和声明的文件范围。登记时短暂持有运行目录锁，运行期间只保留本次记录上的文件锁。异常退出时，操作系统释放锁，下一次登记回收残留项。异步任务入队和实际执行分别检查。没有声明范围或明确允许重叠的任务，仍需在合入时处理冲突。

返工、预览、合入和丢弃锁定对应的隔离目录。只在最终写回、撤回或回收备份时锁定备份目录。外部编辑器和其他版本的进程不受这些协作锁约束。

## 预览与写回的共同步骤

1. 核对项目、工单和隔离元数据。拒绝未通过验收、内容已变化或无法读出基线的工单。
2. 比较派单时的原件、现在的主目录与隔离结果。Git 工作树用基线提交，普通目录用仓外原件副本。两边改过同一文件时，在临时目录调用 `git merge-file`。不能无冲突合并时停止。
3. 生成 `MergePlan`。`targets` 是本次可写回的文件。`overlay` 还可包含只为复验而暂时同步的主目录变化。预览从当前原件和计划写入的字节生成脱敏差异，不运行项目命令。
4. 用户确认后重新计算。`review_token` 绑定工单轮次、隔离变更指纹、扫描到的主目录内容与权限、验收命令和计划结果。带确认值合入时重跑已配置的命令，复验结束后还原临时同步，再核对文件状态。
5. 对所有目标先备份，逐个在同目录准备临时文件并原子替换。更新账本失败会按逆序补偿，撤回也使用同一逻辑。补偿遇到新改动时停止并保留原件。结单后的清理故障单独报告。

**限制**　文件系统与 SQLite 没有跨资源的原子提交。突然断电、强制结束进程、外部程序在最后一次核对与替换之间写入，都可能需要人工核对。不能把短期撤回包作为长期版本库。

## 运行边界

- 快照关注普通文件，跳过依赖、缓存、内部目录、软链和超过 32 MiB 的单文件。隔离变更集最多 300 个候选文件，单文件上限 16 MiB。普通目录优先尝试 macOS 的 [clonefile 接口](https://raw.githubusercontent.com/apple-oss-distributions/xnu/main/bsd/man/man2/clonefile.2)，不支持时走独占创建的复制路径。Git 项目沿用独立工作树。
- 预览最多展示 6,000 个字符。非 UTF-8、二进制、超过 128 KiB 的文件只列文件名。脱敏和截断均会设置 `diff_incomplete`。MCP 工具文本限 32 KiB UTF-8，超限先保留 ID、判定、清理状态和可继续查找的摘要。CLI 的 JSON 输出没有这一层传输裁剪。
- 预览确认只覆盖已记录的输入。外部服务状态、只读依赖、未扫描文件和用户授权不能靠指纹证明。`force` 不能与确认值同时使用。
- 对既有文件保留主目录的权限。遇到不支持的文件所有者、硬链接、ACL 或扩展属性时拒绝替换。5.1 兼容边界见[使用示例](WORKFLOWS.md)。
- 本机服务采用 [MCP stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) 和 [工具调用](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)。协议输出只写 stdout。输入允许最多 64 层 JSON 对象或数组，超限、孤立代理项和非有限数均返回解析错误，后续请求可以继续。宿主可协商 `2025-11-25`、`2025-06-18`、`2025-03-26` 和 `2024-11-05`。版本清单跟随本仓代码。

## 适配器能力

| 运行时 | 读取本机会话 | 调用边界 |
|---|---|---|
| `codex` | SQLite 与本地记录 | CLI 的只读或工作区写入模式，可续聊和传图 |
| `antigravity` | 会话库、转录与产物 | 核验签名，使用 macOS Seatbelt，可续聊和读取图片 |
| `claude_code` | 项目 JSONL，按实际工作目录匹配 | 使用 macOS Seatbelt，可续聊和读取图片 |
| `deepseek` | JSONL，压缩记录另需可用解码器 | 原生沙箱。不支持传图、单次模型覆盖或只读模式下的额外外部路径 |
| 自定义 CLI | 可选 `sessions_jsonl_dir` | 在本机状态目录的 `harnesses.json` 声明。需要可用的 macOS Seatbelt |

这是仓库适配器的实现范围。实际安装的 CLI 版本、登录状态和模型可用性需分别核对。仅添加你信任的可执行程序。[驱动实现](../threadline/drivers.py)和[配置解析](../threadline/config.py)给出了各项限制。
