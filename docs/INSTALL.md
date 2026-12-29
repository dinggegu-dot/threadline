# 安装 Threadline 5.2

Threadline 的安装脚本需要 macOS 和 Python 3.9 或更新版本。先把源码放到准备用来长期运行的位置。试用可以在源码目录执行 `python3 -B -m threadline demo`，它使用本地替身。

在源码目录预览并安装 Codex：

```bash
python3 -B scripts/install_local_mcp.py --dry-run --host codex
python3 -B scripts/install_local_mcp.py --host codex
```

可重复传入 `--host`，例如 `--host codex --host antigravity`。省略该选项会检测全部四种宿主。计划逐文件显示新增、更新或无需修改，并列出未检测到的所选宿主。检查计划后运行安装，再重启对应宿主并调用 `bridge_status` 确认连接。源码移动后需要重新运行安装脚本，因为配置使用源码目录的绝对路径。

| `--host` | 检测条件 | 配置文件 |
|---|---|---|
| `codex` | 已有 `~/.codex/` | `~/.codex/config.toml`、`~/.codex/AGENTS.md` |
| `antigravity` | 已有 `~/.gemini/` | `~/.gemini/config/mcp_config.json`、`~/.gemini/config/rules/threadline-interop.md` |
| `claude_code` | 已有 `~/.claude.json` 或 `~/.claude/` | `~/.claude.json`，已有 `~/.claude/` 时也更新 `~/.claude/CLAUDE.md` |
| `deepseek` | 已有桌面补丁文件 | `~/.dsh/profiles/desktop/cordis.patch.yml` |

安装器默认登记 `/usr/bin/python3`。预览和写入前会验证该解释器能否导入 Threadline MCP，不启动助手。若系统 Python 不可用，可在两条命令里都加 `--python /可长期使用的路径/python3`。解释器须为 Python 3.9 或更新版本。宿主将一直使用这个绝对路径，避免选择会被清理的临时虚拟环境。以后更新时继续使用同一参数，预览会显示本次登记的解释器路径。

四个宿主都用 [Python 隔离模式](https://docs.python.org/3/using/cmdline.html#cmdoption-I)和源码目录里的 [serve_mcp.py](../scripts/serve_mcp.py) 启动服务。即使用户项目也叫 `threadline`，服务仍从登记的源码启动，默认工作目录保持为宿主传入的项目。此处只控制 Python 模块的加载。实际修改文件仍由项目范围与 macOS 沙箱约束。

从 5.1 升级时，重新预览并更新已连接的宿主即可采用新入口。若回退到不含该脚本的旧版本，请先停用相应服务，核对并恢复此前的服务登记，再重启宿主。保留备份之后新增的其他配置以及本机账本。

## 预检、备份和恢复

预览和安装使用同一套配置解析和计划。预览只读取所选宿主，并省略配置内容。安装先解析所有选中的配置，再逐文件原子替换。若检查因无效配置、链接或不受支持的结构中止，请按报错路径核对文件，再重新执行预览。安装器处理独立的 Codex 服务表及其 `env` 表。若以行内表、点分键或其他受管子表声明服务，请先在 Codex 配置里核对并迁移该项。DeepSeek 桌面补丁支持常用的块列表和映射。多行值、YAML 锚点等复杂结构会中止安装。

需要替换的文件如果带有 ACL（访问控制列表）、扩展属性、文件标志或非默认所属组，预检会列出相应路径和原因并中止。macOS 自动管理的 `com.apple.provenance` 不触发中止。文件内容一致时可以保持原样，无需处理这些属性。

更新已有文件时，在同目录保留一份权限为 `0600` 的 `原文件名.backup-threadline-时间戳`。新增文件使用 `0600`。内容相同的文件无需写入，也不会产生新备份。更新的配置可能含旧版服务名 `autoloop-bridge` 或 `autoloop_bridge`，安装会用 Threadline 的服务登记替代。Codex 和 Claude Code 的手写 Markdown 保留在管理标记外。Antigravity 的规则继续使用 `trigger: always_on`，有手改的旧规则需先核对内容。另有旧版 `autoloop-dual-bridge.md` 时，可在宿主中检查它是否仍需启用。

请在宿主暂停写配置时安装。实际写入会先确认目标卷支持原子交换和排他移动。每个待更新文件会先生成 `原文件名.backup-threadline-时间戳.recovery`，全部完成后才转为普通轮换备份。替换之后会核对实际移出的原件。若编辑器在最后一刻保存，程序会尝试恢复较新的内容。无法确定哪份应保留时会报告需人工检查的路径。

若进程中断或掉电，先暂停编辑，保留配置、`.recovery` 以及提示中的同目录暂存项。先另存后来的修改，逐项比对，再恢复需要的文件。再次安装不会自动淘汰受保护的恢复点。核对完毕后再手动移走它们。配置和备份都可能含有隐私信息，只在本机处理。

完成连接后，在合入对端工单前先用 `peer_apply(action="preview")` 查看变更。用户确认后用 `peer_apply(action="apply")` 传入原工单 ID 和预览返回的 `review_token`。
