"""工单可见性、隔离目录丢失与同路径换目录的真实文件回归。"""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver, _init_git_repo
from threadline.config import BridgePaths
from threadline.review_view import render_review
from threadline.service import BridgeService
from threadline.tool_output import tool_text


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "project"
        self.home.mkdir()
        self.path = self.home / "file"
        self.path.write_text("original")
        self.paths = BridgePaths.detect(home=self.root, ledger_dir=self.root / "state")

        def edit(cwd, _kw):
            (cwd / "file").write_text("edited")
            return {}

        self.driver = _ScriptedSandboxDriver("codex", [edit, edit])
        self.svc = BridgeService(paths=self.paths, codex_driver=self.driver)

    def start(self):
        ticket = self.svc.peer_delegate(self.home, "edit", task_slug="first")
        self.box = Path(ticket["sandbox_root"])
        self.ident = ticket["exchange_id"]

    def act(self, action, **options):
        return self.svc.peer_apply(self.home, action=action, task_slug=self.ident, **options)

    def test_missing_sandbox_can_close_only_its_record_and_release_the_name(self):
        self.start()
        archived = self.box.rename(self.root / "archived")
        listing = self.act("list")
        self.assertEqual(listing["tasks"][0]["next_action"], "discard_missing")
        self.assertIn("隔离副本已丢失", render_review(listing))
        preview = self.act("preview")
        self.assertFalse(preview["can_apply"])
        self.assertTrue(preview["sandbox_missing"])
        self.assertNotIn("review_token", preview)
        self.assertIn("只关闭", render_review(preview))
        with self.assertRaisesRegex(ValueError, "隔离副本"):
            self.act("apply", force=True)
        with patch.object(self.svc.ledger, "update_exchange_status", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):
                self.act("discard")
        self.assertEqual(self.svc.ledger.get(self.ident)["status"], "ready")
        self.assertTrue(list(self.box.parent.glob(".*.seal")))
        with patch("threadline.service.remove_isolated_sandbox", side_effect=AssertionError("unexpected deletion")):
            result = self.act("discard")
        self.assertTrue(result["discarded"] and result["sandbox_missing"])
        self.assertFalse(list(self.box.parent.glob(".*.seal")))
        self.assertEqual(self.svc.ledger.get(self.ident)["status"], "discarded")
        self.assertEqual((archived / "file").read_text(), "edited")
        self.assertEqual(self.path.read_text(), "original")
        self.start()
        self.assertTrue(self.act("preview")["can_apply"])

    def test_replaced_directories_and_symlinks_are_never_deleted_or_followed(self):
        self.start()
        parked = self.box.rename(self.root / "parked")
        self.box.symlink_to(self.home, target_is_directory=True)
        self.assertEqual(self.act("list")["tasks"][0]["next_action"], "inspect_sandbox")
        with self.assertRaises(ValueError):
            self.act("discard")
        self.box.unlink()
        self.box.mkdir()
        protected = self.box / "manual"
        protected.write_text("keep")
        for action in ("discard", "apply"):
            with self.assertRaises(ValueError):
                self.act(action)
        self.assertEqual(protected.read_text(), "keep")
        self.assertEqual(self.svc.ledger.get(self.ident)["status"], "ready")
        self.assertEqual((parked / "file").read_text(), "edited")

    def test_legacy_missing_worktree_can_close_from_original_entry_point(self):
        _init_git_repo(self.home)
        ticket = self.svc.peer_try_in_worktree(self.home, "edit", target_runtime="codex")
        moved = Path(ticket["worktree_path"]).rename(self.root / "archived")
        self.ident = ticket["exchange_id"]
        self.assertTrue(self.act("preview")["sandbox_missing"])
        result = self.svc.peer_try_in_worktree(self.home, action="discard", exchange_id=self.ident)
        self.assertTrue(result["discarded"])
        self.assertTrue(result["sandbox_missing"])
        self.assertEqual((moved / "file").read_text(), "edited")
        self.assertEqual(self.path.read_text(), "original")

    def test_a_replacement_during_close_is_retained_and_reported(self):
        self.start()
        self.assert_replacement_is_kept()

    def test_pre_upgrade_ticket_binds_identity_when_opened(self):
        self.start()
        snap = self.svc.ledger.get(self.ident)["snapshot"]
        snap.pop("sandbox_identity")
        with sqlite3.connect(self.paths.ledger_db) as db:
            db.execute("UPDATE exchanges SET snapshot_json=? WHERE id=?", (json.dumps(snap), self.ident))
        self.assert_replacement_is_kept()

    def assert_replacement_is_kept(self):
        update = self.svc.ledger.update_exchange_status

        def move_after_status_change(*args, **kwargs):
            done = update(*args, **kwargs)
            self.box.rename(self.root / "parked")
            self.box.mkdir()
            (self.box / "manual").write_text("keep")
            return done

        with patch.object(self.svc.ledger, "update_exchange_status", side_effect=move_after_status_change):
            result = self.act("discard")
        self.assertTrue(result["discarded"])
        self.assertFalse(result["sandbox_cleaned"])
        self.assertTrue(result["cleanup_warnings"])
        self.assertEqual((self.box / "manual").read_text(), "keep")

    def test_linked_project_cards_keep_the_right_workspace_in_text_and_compact_mcp(self):
        self.start()
        other = self.root / "other"
        other.mkdir()
        self.svc.ledger.link_workspaces(other, [self.home])
        listing = self.svc.peer_apply(other)
        [task] = listing["tasks"]
        self.assertEqual(task["workspace"], str(self.home))
        self.assertEqual(task["next_action"], "switch_workspace")
        self.assertIn("--workspace", render_review(listing))
        self.assertIn(str(self.home), render_review(listing))
        task["summary_evidence"] = "x" * 40000
        [compact] = json.loads(tool_text(listing))["tasks"]
        self.assertEqual(compact["workspace"], str(self.home))
        self.assertEqual(compact["next_action"], "switch_workspace")
        with self.assertRaisesRegex(ValueError, "工作区"):
            self.svc.peer_apply(other, action="apply", task_slug=self.ident)
        self.assertEqual(self.path.read_text(), "original")
        self.assertTrue(self.act("preview")["can_apply"])

    def test_a_task_name_cannot_look_like_an_exchange_id(self):
        self.start()
        with self.assertRaisesRegex(ValueError, "exchange_id"):
            self.svc.peer_delegate(self.home, "another", task_slug=self.ident.upper())
        self.assertEqual(len(self.driver.calls), 1)
