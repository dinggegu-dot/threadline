"""从临时安装生成的命令启动四个真实 MCP 进程。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import install_local_mcp as installer
from threadline import __version__, BUILTIN_RUNTIMES


def _launch_values(text: str, delimiter: str) -> dict:
    # 只提取这份合成夹具中以 JSON 字面值呈现的启动字段，无需第三方解析库。
    fields = {}
    for line in text.splitlines():
        key, sep, raw = line.strip().partition(delimiter)
        if sep and key in ("command", "args", "PYTHONUTF8"):
            fields[key] = json.loads(raw)
    return {"command": fields["command"], "args": fields["args"], "env": {"PYTHONUTF8": fields["PYTHONUTF8"]}}


def _host_commands(home: Path) -> dict:
    result = {}
    for name, path in (("antigravity", ".gemini/config/mcp_config.json"), ("claude_code", ".claude.json")):
        result[name] = json.loads((home / path).read_text())["mcpServers"]["threadline"]
    toml = (home / ".codex/config.toml").read_text()
    if sys.version_info >= (3, 11):
        import tomllib
        result["codex"] = tomllib.loads(toml)["mcp_servers"]["threadline"]
    else:
        result["codex"] = _launch_values(toml, " = ")
    yaml = (home / ".dsh/profiles/desktop/cordis.patch.yml").read_text()
    result["deepseek"] = _launch_values(yaml, ": ")
    return result


class HostStartupTests(unittest.TestCase):
    def test_installed_hosts_ignore_unrelated_same_name_package_but_keep_project_cwd(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            home = root / "模拟主目录"
            project = root / "用户 项目"
            source = root / '源码 "release"'
            source.symlink_to(installer.REPO_ROOT, target_is_directory=True)
            for folder in (".gemini", ".codex", ".claude", ".dsh/profiles/desktop"):
                (home / folder).mkdir(parents=True)
            (home / ".dsh/profiles/desktop/cordis.patch.yml").write_text("[]\n")
            # 项目内的同名包没有 MCP 入口。也不应在该目录遗留 pyc。
            (project / "threadline").mkdir(parents=True)
            (project / "threadline/__init__.py").write_text("")
            with patch.object(installer, "REPO_ROOT", source):
                installed = installer.install_all(home=home)
                self.assertEqual(set(installed["registered"]), set(BUILTIN_RUNTIMES))
                self.assertEqual(installer.install_all(home=home)["changed_files"], [])

            requests = [
                {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                {"method": "notifications/initialized"},
                {"id": 2, "method": "tools/list"},
                {"id": 3, "method": "tools/call", "params": {"name": "peer_apply", "arguments": {"action": "list"}}},
                {"id": 4, "method": "ping"},
            ]
            stream = "".join(json.dumps({"jsonrpc": "2.0", **req}) + "\n" for req in requests)
            commands = _host_commands(home)
            self.assertEqual(set(commands), set(BUILTIN_RUNTIMES))
            for host, server in commands.items():
                with self.subTest(host=host):
                    self.assertEqual(server["command"], "/usr/bin/python3")
                    self.assertEqual(server["args"], [
                        "-I", "-B", "-X", "utf8", str(source / "scripts/serve_mcp.py"), "--runtime", host,
                    ])
                    self.assertEqual(server["env"], {"PYTHONUTF8": "1"})
                    env = {"PATH": os.defpath, "HOME": str(home), "THREADLINE_HOME": str(home),
                           "TMPDIR": temp, "PYTHONPATH": str(project), **server["env"]}
                    proc = subprocess.run([server["command"], *server["args"]], env=env, cwd=project,
                                          input=stream, capture_output=True, text=True, check=True, timeout=15)
                    replies = [json.loads(line) for line in proc.stdout.splitlines()]
                    self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4])
                    self.assertEqual(replies[0]["result"]["serverInfo"]["version"], __version__)
                    self.assertEqual(len(replies[1]["result"]["tools"]), 16)
                    listing = json.loads(replies[2]["result"]["content"][0]["text"])
                    self.assertEqual(listing["workspace"], str(project))
                    self.assertEqual(listing["tasks"], [])
                    self.assertEqual(replies[3]["result"], {})
            self.assertEqual(sorted(str(p.relative_to(project)) for p in project.rglob("*")),
                             ["threadline", "threadline/__init__.py"])

    def test_explicit_stable_python_is_used_by_all_hosts_and_checked_before_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            for folder in (".gemini", ".codex", ".claude", ".dsh/profiles/desktop"):
                (home / folder).mkdir(parents=True)
            (home / ".dsh/profiles/desktop/cordis.patch.yml").write_text("[]\n")
            missing = home / "missing-python"
            for dry_run in (True, False):
                with self.assertRaisesRegex(ValueError, "无法启动.*--python"):
                    installer.install_all(home=home, dry_run=dry_run, python=missing)
                with self.assertRaisesRegex(ValueError, "无法加载.*--python"):
                    installer.install_all(home=home, dry_run=dry_run, python="/usr/bin/true")
                self.assertFalse((home / ".codex/config.toml").exists())
                self.assertFalse((home / ".gemini/config").exists())

            # 保持稳定入口路径，包括指向正式解释器的符号链接。
            python = home / "Python 长期入口 𠮷"
            python.symlink_to(Path(sys.executable).resolve())
            preview = installer.install_all(home=home, dry_run=True, python=python)
            self.assertEqual(preview["python"], str(python))
            self.assertFalse((home / ".claude.json").exists())
            actual = installer.install_all(home=home, python=python)
            self.assertEqual(preview["plan"], actual["plan"])
            self.assertEqual({server["command"] for server in _host_commands(home).values()}, {str(python)})
            self.assertEqual(installer.install_all(home=home, python=python)["changed_files"], [])
