# 参与 Threadline 开发

先用一个临时项目复现你想改善的问题。维护者需要知道你从哪个入口操作、原来发生了什么、怎样才算修好。涉及私人数据或安全问题时，请先读[安全与隐私](SECURITY.md)。

## 在本机跑起来

在 macOS 的普通终端，从仓库根目录运行。需要 Python 3.9+、Git 和可用的系统隔离功能。核心不需要安装 Python 依赖。

```bash
python3 -B -m threadline demo
python3 -B -m threadline demo --conflict
python3 -B -m threadline doctor
python3 -B scripts/check.py
```

只调试一条路径时，可以按模块运行。

```bash
PYTHONPATH=tests:. python3 -B -m unittest test_review test_public_entrypoints
```

运行 `doctor` 时，若只有 Seatbelt 项失败，先检查是否已经在受限沙箱中。请在普通终端确认，保留失败信息。禁止通过禁用隔离让测试变绿。

## 开一个能被复核的改动

1. 在 Issue 里写下具体操作和预期结果。重大变化需要一份简短的产品需求，写清使用者、取舍、验收和回退。可参考 [5.2 的工作包](docs/PRD-reviewable-handoffs.md)。
2. 从最新 `main` 创建独立分支。先用合成输入重现问题，再修改对应模块。[代码入口](docs/ARCHITECTURE.md)列出了主要模块与回归用例。
3. CLI 和 MCP 共用工具契约。参数变更同时核对工具表、CLI 参数、服务默认值、README 的读写声明和真实 stdio 用例。模型输出格式另见 `threadline/response_schemas.py`。
4. 文件操作要覆盖原件保持、冲突和失败后的恢复。后台任务要覆盖执行与查询。性能优化给出同一负载的前后结果，先检查结果是否相同，再比较耗时。
5. 保持提交可单独复核和回退。历史 PRD 和审计记录用于追溯。当前能力以运行中的工具清单为准。

## 提交 PR 之前

```bash
git diff --check
git diff --cached --check
python3 -B scripts/check_repository.py
python3 -B scripts/check.py
```

新增文件先纳入 Git 索引再运行检查器。检查器从每份 Markdown 所在目录解析相对链接，核对常见的标题锚点，不请求外部网址。可用 `python3 -B scripts/check_repository.py --since <基线提交SHA>` 检查分支的中间提交。检查器不扫描未跟踪文件，不能证明所有内容都适合公开。请手工复核差异和附件。

使用临时 HOME、独立账本、合成项目和本地助手替身。不要用真实原始资料、账号、Cookie、会话库、宿主配置或绝对用户路径做夹具。不要把真实模型调用、宿主安装或额外媒体生成设为离线回归前提。`scripts/live_probe.py` 是单独的实机入口，可能调用外部服务，须先确认授权。

PR 描述应包含关联 Issue、可复现步骤、测试环境、未验证项、兼容影响和恢复方法。共享历史用单独的回退 PR 修正。版本回退前保留新增数据，避免把旧状态目录整体覆盖到当前目录。

## Contributing in English

Issues and pull requests in English are welcome. A small reproducible example, the observed result and the expected result are enough to start. Run the offline commands above from a regular macOS terminal. Use synthetic fixtures and a temporary home. Include the verification steps, limitations and rollback plan in your PR. Keep private data out of tickets, commits and screenshots. See [security reporting](SECURITY.md).
