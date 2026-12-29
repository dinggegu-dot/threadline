"""CLI 与 MCP 的公开契约、完整进程边界及离线演练。"""
import argparse
from contextlib import redirect_stdout
import inspect
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver
from threadline import cli, __version__
from threadline.config import BridgePaths
from threadline.mcp_server import MAX_JSON_DEPTH, McpSession, _tool_text
from threadline.service import BridgeService
from threadline.tools import invoke_tool, TOOLS_BY_NAME


ROOT = Path(__file__).resolve().parents[1]


class PublicContractTests(unittest.TestCase):
    def test_every_public_parameter_is_declared_and_cli_can_reach_it(self):
        parser = cli.build_parser()
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        self.assertEqual(set(cli.COMMANDS.values()), set(TOOLS_BY_NAME))
        for command, name in cli.COMMANDS.items():
            with self.subTest(command=command):
                fields = set(TOOLS_BY_NAME[name]["inputSchema"]["properties"])
                params = inspect.signature(getattr(BridgeService, name)).parameters
                self.assertTrue(fields.issubset(params))
                self.assertFalse(any(k.startswith("_") for k in fields))
                self.assertEqual(fields, {a.dest for a in sub.choices[command]._actions} - {"help"})

    def test_mcp_and_cli_share_defaults_and_explicit_flags(self):
        examples = {
            "status": ["--refresh"], "sync": ["--keep-unread"], "audit": ["check", "--no-inline"],
            "optimize": ["edit", "--mode", "prose"], "reply": ["latest", "question"],
            "panel": ["check", "--target", "codex", "--target", "deepseek"],
            "try-worktree": ["task", "--no-dirty"], "pin": ["--action", "list"],
            "send": ["body", "--to", "codex"], "link": ["--action", "aliases"],
            "search": ["term", "--scope", "all"], "jobs": ["--limit", "20"],
            "delegate": ["update", "--bg", "--touch", "a"], "iterate": ["fix", "--lock", "copy"],
            "apply": ["--action", "preview"], "elevate": ["improve", "--no-coop", "--no-visual"],
        }
        for cmd, args in examples.items():
            with self.subTest(cmd=cmd):
                svc = Mock()
                svc.registered_runtimes.return_value = ("codex", "antigravity")
                method = getattr(svc, cli.COMMANDS[cmd])
                method.return_value = {"ok": True}
                with patch.object(cli, "BridgeService", return_value=svc), redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main([cmd, *args]), 0)
                sent = method.call_args.kwargs
                reply = McpSession(svc)._call_tool({"name": cli.COMMANDS[cmd], "arguments": sent})
                self.assertFalse(reply["isError"])
                self.assertEqual(method.call_count, 2)
                self.assertEqual(method.call_args.kwargs, sent)
                inspect.signature(getattr(BridgeService, cli.COMMANDS[cmd])).bind(svc, **sent)

    def test_unknown_or_internal_params_and_nested_bad_items_never_reach_service(self):
        svc = Mock()
        for name, args in (
            ("_run_storage_gc", {}), ("peer_delegate", {"goal": "x", "_resources": {}}),
            ("peer_apply", {"action": "apply", "force": 1}),
            ("peer_apply", {"action": "apply", "review_token": ""}),
            ("peer_pin_memory", {"ttl_hours": float("nan")}),
            ("peer_pin_memory", {"ttl_hours": float("inf")}),
        ):
            with self.assertRaises(ValueError):
                invoke_tool(svc, name, args)
        for tail in ({"content": "missing title"}, {"title": "ok", "content": 4},
                     {"title": "t", "content": "v", "extra": 1}):
            with self.assertRaisesRegex(ValueError, r"items\[1\]"):
                invoke_tool(svc, "peer_pin_memory", {
                    "action": "batch_upsert", "items": [{"title": "t", "content": "v"}, tail],
                })
        self.assertEqual(svc.mock_calls, [])

    def test_overflow_keeps_task_identity_and_review_decision(self):
        tasks = [{"exchange_id": f"ex-{i:012x}", "summary_evidence": "长" * 10000,
                  "next_action": "preview", "status": "ready"} for i in range(20)]
        raw = _tool_text({"action": "list", "tasks": tasks})
        self.assertLessEqual(len(raw.encode()), 32768)
        parsed = json.loads(raw)
        self.assertTrue(parsed["truncated"])
        self.assertEqual([t["exchange_id"] for t in parsed["tasks"]], [t["exchange_id"] for t in tasks])
        preview = json.loads(_tool_text({
            "action": "preview", "can_apply": True, "diff_evidence": "<peer_context_evidence>" + "文" * 50000,
            "review_token": "a" * 64, "diff_incomplete": False, "will_reverify": True,
        }))
        self.assertTrue(preview["diff_incomplete"])
        self.assertEqual(preview["review_token"], "a" * 64)
        self.assertTrue(preview["will_reverify"])


class ProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ws = self.root / "演练 项目"
        self.ws.mkdir()
        self.state = self.root / "state"
        self.env = {
            "HOME": str(self.root), "THREADLINE_HOME": str(self.root), "PYTHONPATH": str(ROOT),
            "PATH": os.defpath, "PYTHONUTF8": "1", "TMPDIR": str(self.root),
        }

    def run_cli(self, *args, stdin=None, expected=0):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "threadline", "--state-dir", str(self.state), *args],
            cwd=self.ws, capture_output=True, env=self.env, text=True, input=stdin, timeout=25,
        )
        self.assertEqual(proc.returncode, expected, (proc.stdout, proc.stderr))
        self.assertNotIn("Traceback", proc.stderr)
        return proc

    def mcp(self, action, **args):
        return self.call_tool("peer_apply", action=action, **args)

    def call_tool(self, name, **args):
        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}},
            {"id": 3, "method": "ping"},
        ]
        stream = "".join(json.dumps({"jsonrpc": "2.0", **req}) + "\n" for req in requests)
        proc = self.run_cli("serve-mcp", stdin=stream)
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual(replies[-1]["result"], {})
        result = replies[1]["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    def test_demo_repeats_without_using_host_state(self):
        self.assertIn(__version__, self.run_cli("--version").stdout)
        for flag in ([], ["--conflict"], []):
            report = json.loads(self.run_cli("demo", "--json", *flag).stdout)
            self.assertEqual(report["before"], report["final"])
            self.assertEqual(report["applied"], not flag)
            self.assertTrue(report["cleaned"])
            # macOS 的 /usr/bin/git 可能在 TMPDIR 建立 Xcode 工具定位缓存。
            self.assertEqual([p for p in self.root.iterdir() if p.name != "xcrun_db"], [self.ws])
            self.assertFalse(list(self.ws.iterdir()))

    def start(self):
        path = self.ws / "hello.txt"
        path.write_text("before")

        def update(root, _kw):
            (root / path.name).write_text("after")
            return {"summary": "done"}

        svc = BridgeService(paths=BridgePaths.detect(home=self.root, ledger_dir=self.state),
                            codex_driver=_ScriptedSandboxDriver("codex", [update]))
        ticket = svc.peer_delegate(self.ws, "edit", task_slug="hello", target_runtime="codex")
        return path, ticket["exchange_id"]

    def test_human_readable_review_is_read_only_and_uses_the_same_token(self):
        self.assertIn("没有工单", self.run_cli("review").stdout)
        path, ex_id = self.start()
        self.assertIn(ex_id, self.run_cli("review").stdout)
        token = self.mcp("preview", task_slug=ex_id)[1]["review_token"]
        for ident in (ex_id, "hello"):
            view = self.run_cli("review", ident).stdout
            self.assertIn(token, view)
            self.assertIn("-before", view)
            self.assertIn("+after", view)
        self.assertEqual(path.read_text(), "before")
        path.write_text("manual")
        blocked = self.run_cli("review", ex_id).stdout
        self.assertIn("冲突", blocked)
        self.assertNotIn("review_token", blocked)
        self.assertEqual(path.read_text(), "manual")
        self.assertIn("无法查看工单", self.run_cli("review", "missing", expected=1).stderr)

    def test_stdio_preview_cli_apply_and_stdio_undo_across_processes(self):
        path, ex_id = self.start()
        error, result = self.mcp("preview", task_slug=ex_id)
        self.assertFalse(error, result)
        self.assertTrue(result["can_apply"])
        self.assertEqual(path.read_text(), "before")
        proc = self.run_cli("apply", "--action", "apply", "--review-token", result["review_token"], "--slug", ex_id)
        self.assertTrue(json.loads(proc.stdout)["applied"])
        self.assertEqual(path.read_text(), "after")
        error, undo = self.mcp("undo", task_slug=ex_id)
        self.assertFalse(error, undo)
        self.assertTrue(undo["undone"])
        self.assertEqual(path.read_text(), "before")
        self.assertEqual(list(self.ws.iterdir()), [path])

    def test_conflicts_are_valid_previews_but_failed_writes(self):
        path, ex_id = self.start()
        path.write_text("hand edit")
        self.assertFalse(self.mcp("preview", task_slug=ex_id)[0])
        failed, result = self.mcp("apply", task_slug=ex_id)
        self.assertTrue(failed)
        self.assertFalse(result["applied"])
        proc = self.run_cli("apply", "--action", "apply", "--slug", ex_id, expected=1)
        self.assertTrue(json.loads(proc.stdout)["conflict"])
        self.assertEqual(path.read_text(), "hand edit")
        self.run_cli("apply", "--action", "discard")
        missing = self.run_cli("apply", "--action", "preview", expected=1)
        self.assertEqual(json.loads(missing.stderr)["error"], "ValueError")

    def test_old_nonfinite_job_result_cannot_break_json_clients(self):
        svc = BridgeService(paths=BridgePaths.detect(home=self.root, ledger_dir=self.state))
        job = svc.ledger.create_job(workspace=self.ws, kind="audit", task="test",
                                    source_runtime="antigravity", target_runtime="codex")
        job_id = job["job_id"]
        svc.ledger.update_job(job_id, status="completed", result={"score": float("nan")})
        error, data = self.call_tool("peer_jobs", action="get", job_id=job_id)
        self.assertTrue(error)
        self.assertEqual(data["error"], "ValueError")
        proc = self.run_cli("jobs", "--action", "get", "--id", job_id, expected=1)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(json.loads(proc.stderr)["error"], "ValueError")

    def test_stdio_history_keeps_a_long_matching_exchange(self):
        svc = BridgeService(paths=BridgePaths.detect(home=self.root, ledger_dir=self.state))
        ex = svc.ledger.record(workspace=self.ws, kind="audit", task="fixture needle",
                               source_runtime="codex", target_runtime="antigravity",
                               summary="needle " + "长" * 16000, response={})
        error, result = self.call_tool("peer_search_history", query="needle")
        self.assertFalse(error)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["exchange_hits"][0]["id"], ex["id"])

    def test_invalid_json_does_not_end_session(self):
        inputs = ['{', r'{"id":"\udfff"}', '{"bad": NaN}', '[' * 2000 + ']' * 2000,
                  '{"jsonrpc":"2.0","id":4,"method":"ping"}']
        proc = self.run_cli("serve-mcp", stdin="\n".join(inputs) + "\n")
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([r["error"]["code"] for r in replies[:-1]], [-32700] * 4)
        self.assertEqual(replies[-1]["result"], {})

    def test_stdio_depth_limit_counts_containers_and_recovers_from_invalid_keys(self):
        def ping(depth):
            payload = '[' * (depth - 2) + '1' + ']' * (depth - 2)
            return '{"jsonrpc":"2.0","id":5,"method":"ping","params":{"doc":' + payload + '}}'

        inputs = [ping(MAX_JSON_DEPTH), ping(MAX_JSON_DEPTH + 1), r'{"\udfff":0}',
                  '{"meta":[1e1000]}', ping(2)]
        result = self.run_cli("serve-mcp", stdin="\n".join(inputs) + "\n")
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([row.get("error", {}).get("code") for row in rows],
                         [None, -32700, -32700, -32700, None])
        self.assertEqual(rows[0], rows[-1])
        self.assertEqual(rows[-1]["result"], {})

    def test_doctor_checks_isolation_and_never_opens_user_ledger(self):
        result = json.loads(self.run_cli("doctor", "--json").stdout)
        self.assertTrue(result["passed"])
        self.assertEqual([c["id"] for c in result["checks"]], ["git", "protocol", "storage", "isolation"])
        self.assertFalse(result["host_login_checked"])
        self.assertFalse(self.state.exists())

    def test_doctor_reports_missing_isolation_instead_of_downgrading(self):
        with patch("threadline.doctor._isolation_check", side_effect=RuntimeError("disabled")):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(["doctor", "--json"]), 1)
        data = json.loads(output.getvalue())
        self.assertFalse(data["passed"])
        self.assertTrue(data["checks"][-1]["hint"])
