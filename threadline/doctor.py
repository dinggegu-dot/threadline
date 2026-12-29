"""离线环境检查。所有写入限定在临时项目，不启动宿主 CLI 或读取会话。"""
from __future__ import annotations

import json
from pathlib import Path
import platform
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile

from . import __version__
from .config import BridgePaths
from .git_truth import find_git_root
from .mcp_server import McpSession, PROTOCOL_VERSIONS
from .sandbox import create_isolated_sandbox, remove_isolated_sandbox, run_isolated_verify_cmds
from .service import BridgeService
from .tools import TOOLS_BY_NAME


def _protocol_check(paths: BridgePaths) -> bool:
    session = McpSession(BridgeService(paths=paths))
    session.dispatch({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": PROTOCOL_VERSIONS[0]}})
    session.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"})
    response = session.dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = (response or {}).get("result", {}).get("tools", [])
    return ({item["name"] for item in tools} == set(TOOLS_BY_NAME)
            and len(json.dumps(tools, ensure_ascii=False, separators=(",", ":")).encode()) < 15000)


def _isolation_check(root: Path) -> bool:
    # 两个目录都归本次演练所有。即使本机隔离失效，也只会写一份临时样本。
    project, box = root / "project", root / "worktrees" / "check"
    project.mkdir()
    (project / "example").write_bytes(b"original")
    meta = create_isolated_sandbox(project, box, home=root)
    try:
        report = run_isolated_verify_cmds(box, [
            'printf copied > example && ! (printf unexpected > "$HOME/project/example")',
        ], meta=meta, home=root, timeout_sec=5)
        return (report["passed"] and (project / "example").read_bytes() == b"original"
                and (box / "example").read_bytes() == b"copied")
    finally:
        remove_isolated_sandbox(project, box)


def diagnose() -> dict:
    checks = []

    def check(key, label, probe, hint):
        try:
            passed = bool(probe())
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
            passed = False
        checks.append({"id": key, "label": label, "passed": passed, "hint": "" if passed else hint})

    with tempfile.TemporaryDirectory(prefix="threadline-check-") as tmp:
        root = Path(tmp).resolve()
        if find_git_root(root) is not None:
            raise ValueError("请将 TMPDIR 设为 Git 仓库以外的临时目录再检查")
        paths = BridgePaths.detect(home=root)
        check("git", "Git 命令", lambda: shutil.which("git") and subprocess.run(
            ["git", "--version"], cwd=root, capture_output=True, timeout=5,
        ).returncode == 0, "请检查系统 Git 和命令行开发工具。")
        check("protocol", f"MCP 握手和 {len(TOOLS_BY_NAME)} 个工具",
              lambda: _protocol_check(paths), "请从完整源码目录运行，并检查 Python 与 SQLite。")
        check("storage", "临时账本权限 0600",
              lambda: stat.S_IMODE(paths.ledger_db.stat().st_mode) == 0o600,
              "请检查临时目录能否创建仅本人可读写的 SQLite 文件。")
        check("isolation", "Seatbelt 允许修改副本并阻止写回原件",
              lambda: sys.platform == "darwin" and _isolation_check(root),
              "请在 macOS 的普通终端重试。已处于受限环境时可能无法嵌套沙箱，验收命令不会降级执行。")
    return {
        "version": __version__, "python": platform.python_version(), "system": platform.system(),
        "passed": all(row["passed"] for row in checks), "checks": checks, "host_login_checked": False,
    }


def render_diagnosis(report: dict) -> str:
    lines = [f"Threadline {report['version']} · {report['system']} · Python {report['python']}"]
    for row in report["checks"]:
        lines.append(("通过  " if row["passed"] else "受阻  ") + row["label"])
        if row["hint"]:
            lines.append("      " + row["hint"])
    lines.append("未启动编程助手或检查登录。挂载后可用 bridge_status 查看各端状态。")
    return "\n".join(lines)
