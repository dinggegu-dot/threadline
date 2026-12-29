"""服务层跨轮门禁、异常清理与 MCP 回包边界。"""
import json
import os
import time
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from test_v5_supervised_delegation import _ScriptedSandboxDriver
from threadline.config import BridgePaths
from threadline.mcp_server import McpSession
from threadline.service import BridgeService


class ServiceBoundsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.ws = root / "workspace"
        self.ws.mkdir()
        (self.ws / "index.html").write_text("old")
        self.paths = BridgePaths.detect(home=root, ledger_dir=root / "state")
        self.driver = _ScriptedSandboxDriver("codex", [self.edit])
        self.svc = BridgeService(host_runtime="antigravity", paths=self.paths, codex_driver=self.driver)

    @staticmethod
    def edit(root, _kwargs):
        (root / "index.html").write_text("new")
        return {"summary": "updated"}

    def test_gate_and_automatic_budget_are_not_reset_by_manual_iteration(self):
        def violate(root, _kwargs):
            (root / f"out{len(self.driver.calls)}").write_text("unexpected")
            return {}
        self.driver.step_handlers = [violate]
        first = self.svc.peer_delegate(self.ws, "update", touch_files=["index.html"], auto_fix_rounds=10)
        self.assertEqual(first["auto_fix_used"], 2)
        second = self.svc.peer_iterate(self.ws, "manual", auto_fix_rounds=2)
        self.assertEqual(second["auto_fix_used"], 2)
        self.assertEqual(len(self.driver.calls), 4)
        with self.assertRaises(ValueError):
            self.svc.peer_apply(self.ws, action="apply", force=True)
        self.assertEqual(list(self.ws.iterdir()), [self.ws / "index.html"])
        self.svc.peer_apply(self.ws, action="discard")

    def test_pushback_breaks_automatic_review(self):
        self.driver.step_handlers = [lambda *_: {"pushback": "stop"}]
        self.svc.peer_delegate(self.ws, "update")
        with self.assertRaises(ValueError):
            self.svc.peer_iterate(self.ws, "retry", is_auto_review=True)
        self.assertEqual(len(self.driver.calls), 1)

    def test_probe_error_and_driver_failure_release_unregistered_sandbox(self):
        with mock.patch.object(self.driver, "invoke", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.svc.peer_delegate(self.ws, "update")
        self.assertFalse(list(self.paths.worktrees_dir.iterdir()))
        self.svc._visual_probe_fn = mock.Mock(side_effect=[
            {"captured": True, "passed": True}, {"captured": False, "passed": True},
        ])
        with self.assertRaises(RuntimeError):
            self.svc.peer_elevate(self.ws, "fix", entry="index.html", target_runtime="codex")
        self.assertFalse(list(self.paths.worktrees_dir.iterdir()))

    def test_visual_gate_survives_iteration_and_busy_apply_is_rejected(self):
        self.svc._visual_probe_fn = mock.Mock(side_effect=[
            {"captured": True, "passed": True}, {"captured": True, "passed": True},
            {"captured": True, "passed": False, "issues": ["overflow"]},
        ])
        self.svc.peer_elevate(self.ws, "fix", entry="index.html", target_runtime="codex")
        def busy_edit(root, kwargs):
            with self.assertRaises(ValueError):
                self.svc.peer_apply(self.ws, action="discard")
            return self.edit(root, kwargs)
        self.driver.step_handlers = [busy_edit]
        result = self.svc.peer_iterate(self.ws, "revision")
        self.assertFalse(result["gate_report"]["visual_passed"])
        with self.assertRaises(ValueError):
            self.svc.peer_apply(self.ws, action="apply")

    def test_mcp_keeps_identifiers_and_bounds_normal_and_error_payloads(self):
        session = McpSession(self.svc)
        large = "中文" * 100000
        with mock.patch.object(self.svc, "bridge_status", side_effect=[
            {"exchange_id": "ex-1", "status": "ready", "diff": large, "events": [large]}, ValueError(large),
        ]):
            for failed in (False, True):
                result = session._call_tool({"name": "bridge_status", "arguments": {}})
                self.assertEqual(result["isError"], failed)
                raw = result["content"][0]["text"]
                self.assertLessEqual(len(raw.encode()), 32768)
                payload = json.loads(raw)
                self.assertTrue(payload["truncated"])
                if not failed:
                    self.assertEqual(payload["exchange_id"], "ex-1")

    def test_missing_metadata_and_stale_digest_cannot_bypass_gate(self):
        result = self.svc.peer_delegate(self.ws, "update", task_slug="base")
        with mock.patch("threadline.service.load_sandbox_metadata", return_value=None):
            with self.assertRaises(ValueError):
                self.svc.peer_apply(self.ws, action="apply")
            with self.assertRaises(ValueError):
                self.svc.peer_iterate(self.ws, "retry")
        (Path(result["sandbox_root"]) / "index.html").write_text("stale")
        with self.assertRaises(ValueError):
            self.svc.peer_apply(self.ws, action="apply", force=True)
        with self.assertRaises(ValueError):
            self.svc.peer_delegate(self.ws, "stack", stack_on="base")
        self.assertEqual((self.ws / "index.html").read_text(), "old")

    def test_gc_preserves_old_active_tasks_from_other_projects(self):
        result = self.svc.peer_delegate(self.ws, "update", task_slug="base")
        root = Path(result["sandbox_root"])
        old = time.time() - 72 * 3600
        os.utime(root, (old, old))
        other = self.ws.parent / "other"
        other.mkdir()
        self.svc.peer_apply(other, action="gc")
        self.assertTrue(root.is_dir())

    def test_spawn_failure_ends_queued_job(self):
        self.svc._has_custom_driver_overrides = False
        with mock.patch("threadline.service.spawn_detached_job", side_effect=OSError):
            with self.assertRaises(OSError):
                self.svc.peer_delegate(self.ws, "update", background=True)
        job = self.svc.ledger.list_jobs(self.ws)[0]
        self.assertEqual((job["status"], job["stage"]), ("failed", "spawn_failed"))

    def test_gc_contention_does_not_mask_successful_apply(self):
        self.svc.peer_delegate(self.ws, "update")
        with mock.patch("threadline.service.prune_threadline_storage", side_effect=BlockingIOError):
            result = self.svc.peer_apply(self.ws, action="apply")
        self.assertTrue(result["applied"])
        self.assertTrue(result["sandbox_cleaned"])
        self.assertEqual((self.ws / "index.html").read_text(), "new")

    def test_old_exchange_cannot_select_new_task_with_same_slug(self):
        first = self.svc.peer_delegate(self.ws, "first", task_slug="reuse")
        self.svc.peer_apply(self.ws, action="discard", task_slug="reuse")
        second = self.svc.peer_delegate(self.ws, "second", task_slug="reuse")
        with self.assertRaises(ValueError):
            self.svc.peer_apply(self.ws, action="apply", task_slug=first["exchange_id"])
        self.assertTrue(Path(second["sandbox_root"]).is_dir())
        self.assertEqual((self.ws / "index.html").read_text(), "old")

    def test_stacking_after_manual_edit_is_rejected(self):
        self.svc.peer_delegate(self.ws, "first", task_slug="base")
        (self.ws / "index.html").write_text("user edit")
        with self.assertRaisesRegex(ValueError, "堆叠"):
            self.svc.peer_delegate(self.ws, "second", stack_on="base")
        self.assertEqual((self.ws / "index.html").read_text(), "user edit")

    def test_batch_pins_are_all_validated_before_replacing_existing_items(self):
        original = self.svc.peer_pin_memory(self.ws, action="upsert", key="a", title="Policy", content="old")
        with self.assertRaises(ValueError):
            self.svc.peer_pin_memory(self.ws, action="batch_upsert", items=[
                {"key": "a", "title": "Policy", "content": "changed"},
                {"title": "invalid", "content": "   "},
            ])
        active = self.svc.ledger.list_pins(self.ws)
        self.assertEqual([pin["id"] for pin in active], [original["pin"]["id"]])

    def test_sqlite_failure_rolls_back_entire_batch_and_active_flags(self):
        import sqlite3
        self.svc.peer_pin_memory(self.ws, action="upsert", key="a", title="Policy", content="old")
        with sqlite3.connect(str(self.paths.ledger_db)) as db:
            db.execute("""CREATE TRIGGER fail_last BEFORE INSERT ON project_pins
                          WHEN NEW.title = 'fail' BEGIN SELECT RAISE(ABORT, 'injected'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.svc.peer_pin_memory(self.ws, action="batch_upsert", items=[
                {"key": "a", "title": "Policy", "content": "new"},
                {"title": "fail", "content": "last"},
            ])
        self.assertEqual([x["content"] for x in self.svc.ledger.list_pins(self.ws, include_inactive=True)], ["old"])
