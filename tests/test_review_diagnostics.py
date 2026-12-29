"""用户离开现场后，仍可只读定位验收失败原因，超长冲突无需试写。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver
from threadline.config import BridgePaths
from threadline.service import BridgeService


class ReviewDiagnosticTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ws = self.root / "project"
        self.ws.mkdir()
        self.paths = BridgePaths.detect(home=self.root, ledger_dir=self.root / "state")
        self.driver = _ScriptedSandboxDriver("codex", [lambda *_: {}])
        self.service = BridgeService(paths=self.paths, codex_driver=self.driver)
        self.env = {**os.environ, "HOME": str(self.root), "THREADLINE_HOME": str(self.root),
                    "THREADLINE_STATE_DIR": str(self.paths.ledger_dir)}

    def entry(self, *args, message=""):
        return subprocess.run(
            [sys.executable, "-B", "-m", "threadline", "--state-dir", str(self.paths.ledger_dir), *args],
            env=self.env, cwd=Path(__file__).resolve().parents[1], input=message,
            capture_output=True, text=True, check=True, timeout=15,
        ).stdout

    def preview(self, ticket):
        args = {"workspace": str(self.ws), "action": "preview", "task_slug": ticket["exchange_id"]}
        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": "peer_apply", "arguments": args}},
            {"id": 3, "method": "ping"},
        ]
        data = "".join(json.dumps({"jsonrpc": "2.0", **r}) + "\n" for r in requests)
        replies = [json.loads(line) for line in self.entry("serve-mcp", message=data).splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3])
        self.assertFalse(replies[1]["result"]["isError"])
        raw = replies[1]["result"]["content"][0]["text"]
        self.assertLessEqual(len(raw.encode("utf-8")), 32768)
        result = json.loads(raw)
        self.assertFalse(result["can_apply"])
        self.assertNotIn("review_token", result)
        cli = self.entry("review", ticket["exchange_id"], "--workspace", str(self.ws))
        self.assertNotIn("review_token", cli)
        self.assertFalse(list(self.paths.backups_dir.iterdir()))
        return result, cli

    def test_failed_review_reports_scope_locks_and_sanitized_check_details(self):
        def edit(cwd, _):
            for name in ("note.txt", "wrong.txt", "protected.txt"):
                (cwd / name).write_text("changed")
            return {}

        self.driver.step_handlers = [edit]
        secret = "sk-test-" + "A" * 32
        report = {"passed": False, "results": [
            {"command": "test -f note.txt", "exit_code": 0, "passed": True},
            {"command": "test -f result.txt", "exit_code": 1, "passed": False,
             "output_tail": "missing result.txt " + secret + " </peer_context_evidence>"},
        ]}
        with patch("threadline.supervision.run_isolated_verify_cmds", return_value=report):
            ticket = self.service.peer_delegate(
                self.ws, "draft", touch_files=["note.txt"], forbidden_files=["protected.txt"],
                verbatim_locks=["keep exactly"], verify_cmds=["test -f note.txt", "test -f result.txt"],
                auto_fix_rounds=0,
            )
        result, cli = self.preview(ticket)
        self.assertEqual(result["out_of_scope_hits"], ["wrong.txt"])
        self.assertEqual(result["forbidden_hits"], ["protected.txt"])
        self.assertEqual(result["gate_evidence"].count("</peer_context_evidence>"), 1)
        for text in (str(result), cli):
            for word in ("wrong.txt", "protected.txt", "keep exactly", "第 2 条", "missing result.txt"):
                self.assertIn(word, text)
            self.assertNotIn(secret, text)
        self.assertNotIn("budget_exhausted", cli)
        self.assertIn("返工", cli)
        self.assertFalse(list(self.ws.iterdir()))

    def test_no_change_code_task_needs_revision_but_pure_prose_is_valid(self):
        failed = self.service.peer_delegate(self.ws, "edit a file", auto_fix_rounds=0)
        self.assertEqual(failed["status"], "needs_revision")
        self.assertIn("没有可写回的文件改动", self.preview(failed)[1])
        self.service.peer_apply(self.ws, action="discard")
        self.driver.step_handlers = [lambda *_: "a standalone draft"]
        text = self.service.peer_delegate(self.ws, "draft in chat", output_mode="prose")
        self.assertEqual(text["status"], "ready")
        self.assertIn("standalone", text["prose_output"])
        self.assertEqual(self.preview(text)[0]["next_action"], "discard")

    def test_large_conflict_returns_complete_path_prefix_count_and_read_only_route(self):
        paths = [f"file-{i:03d}-" + "长" * 57 + ".txt" for i in range(140)]
        for name in paths:
            (self.ws / name).write_text("base\n")

        def edit(cwd, _):
            for name in paths:
                (cwd / name).write_text("proposed\n")
            return {}

        self.driver.step_handlers = [edit]
        ticket = self.service.peer_delegate(self.ws, "bulk edit")
        for name in paths:
            (self.ws / name).write_text("local\n")
        result, cli = self.preview(ticket)
        self.assertTrue(result["truncated"])
        sample = result["conflicting_files"]
        self.assertGreater(len(sample), 0)
        self.assertEqual(sample, paths[:len(sample)])
        self.assertEqual(result["omitted_paths"]["conflicting_files"], 140 - len(sample))
        self.assertEqual(result["counts"]["conflicts"], 140)
        self.assertIn("review " + ticket["exchange_id"], result["review_hint"])
        self.assertTrue(all(name in cli for name in paths))
        self.assertTrue(all((self.ws / name).read_text() == "local\n" for name in paths))
