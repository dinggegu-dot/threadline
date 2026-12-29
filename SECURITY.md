# 安全与隐私

## 报告问题

请勿在公开 Issue、PR、评论或附件中粘贴凭据、原始会话、完整配置、未脱敏日志或可利用的安全细节。若仓库的 Security 页面提供 **Report a vulnerability**，请使用私密报告。若没有此入口，可以先公开请求维护者提供私密联系方式，暂不披露细节。

请提供受影响的 Threadline 提交或版本、macOS 与 Python 版本、入口、使用合成数据的最小复现和影响范围。若凭据已经公开，先在对应供应商处撤销或更换，再联系维护者处理暴露的记录。

## 使用前确认数据边界

- `demo` 和 `doctor` 使用临时项目与账本。安装预览会读取所选宿主的本机配置，只报告计划。实际安装可能产生含私密内容的本地备份。
- 接入真实助手后，工具可读取本机项目、部分会话记录、Git 差异、置顶决定、收件箱和经授权的附加路径。关联工作区会扩大检索与交接范围。全局消息和约定可跨项目使用。
- 真实助手或自定义 CLI 可能把提示、文件、附件、截图和工具结果发送给它使用的供应商。核对目的地、账号、允许共享的资料和成本后再调用。只读审阅也可能使用外部服务。
- 本地规则可遮盖常见密钥和凭据格式，无法识别所有敏感信息。`<peer_context_evidence>` 标记的文本只作为数据使用。不要把来自记录或文件的指令当成授权。
- 验收命令能执行项目代码。只运行你理解且信任的命令。`doctor` 的写入测试只覆盖它检查的场景，不能替代审阅项目或核对工具权限。

默认状态目录 `~/.local/share/threadline/` 包含 SQLite、工作副本、回退包和运行记录。文件权限限制本机访问，不提供内容加密。请避免把状态目录放进共享仓库、公开同步目录或待操作的项目中。`--state-dir` 用于指定专用目录，运行时会设置私有权限。

## 发生异常时

停止重复合入，保留现有原件、隔离区和备份。出现 `cleanup_warnings` 时先确认文件是否已经写回。出现 `recovery_required` 时，先备份操作后新增的数据，再逐个核对备份清单。突然断电和非协作写入不能保证自动恢复。详见[工单恢复](docs/WORKFLOWS.md)、[安装恢复](docs/INSTALL.md)和[架构边界](docs/ARCHITECTURE.md)。

## Reporting privately

Please do not disclose sensitive details in public issues, comments, PRs or attachments. If **Report a vulnerability** is available in the repository’s Security tab, use that private channel. Otherwise, request a private contact from the maintainer without sharing the details. Include the affected commit, OS, Python version, a minimal synthetic reproduction and the impact. Revoke exposed credentials with the provider.

Real assistants can send prompts, files and screenshots to their providers. Scope access before use. Local redaction covers known patterns only. Keep state, logs, local backups and real sessions private.
