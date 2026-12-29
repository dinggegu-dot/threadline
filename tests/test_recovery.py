"""真实进程在替换文件后、SQLite 提交前退出，验证重启后的可恢复性。"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver
from threadline import file_transaction
from threadline.config import BridgePaths
from threadline.file_transaction import RecoveryRequired
from threadline.review_view import render_review
from threadline.service import BridgeService
from threadline.sandbox import prune_threadline_storage


_INTERRUPT = """
import os, sys
from pathlib import Path
from threadline.config import BridgePaths
from threadline.service import BridgeService

root = Path(sys.argv[1])
paths = BridgePaths.detect(home=root, ledger_dir=root / "state")
svc = BridgeService(paths=paths)
update = svc.ledger.update_exchange_status
def interrupt(*args, **kwargs):
    if sys.argv[4] == "after":
        assert update(*args, **kwargs)
    os._exit(90)
svc.ledger.update_exchange_status = interrupt
svc.peer_apply(root / "project", action=sys.argv[2], task_slug=sys.argv[3])
"""


class InterruptedWriteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.ws = self.root / "project"
        self.ws.mkdir()
        self.path = self.ws / "note"
        self.path.write_text("original")
        self.paths = BridgePaths.detect(home=self.root, ledger_dir=self.root / "state")

        def edit(cwd, _):
            (cwd / "note").write_text("edited")
            return {}

        driver = _ScriptedSandboxDriver("codex", [edit])
        self.svc = BridgeService(paths=self.paths, codex_driver=driver)
        ticket = self.svc.peer_delegate(self.ws, "edit", task_slug="note")
        self.box = Path(ticket["sandbox_root"])
        self.ident = ticket["exchange_id"]

    def interrupt(self, action, phase="before"):
        child = subprocess.run(
            [sys.executable, "-B", "-c", _INTERRUPT, str(self.root), action, self.ident, phase],
            cwd=Path(__file__).resolve().parents[1], timeout=20, capture_output=True,
            env={**os.environ, "HOME": str(self.root), "THREADLINE_HOME": str(self.root)},
        )
        self.assertEqual(child.returncode, 90, child.stderr)
        [bundle] = self.paths.backups_dir.glob("undo-*")
        marker = bundle / ".recovery-required"
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(marker.read_text())["operation"], action)
        stats = prune_threadline_storage(
            worktrees_dir=self.paths.worktrees_dir, backups_dir=self.paths.backups_dir,
            runs_dir=self.paths.runs_dir, max_undo_per_project=0, max_undo_age_hours=0,
        )
        self.assertEqual(stats["removed_backups"], 0)
        self.assertEqual((bundle / "files/note").read_text(), "original")
        listing = self.svc.peer_apply(self.ws)
        [task] = listing["tasks"]
        self.assertFalse(task["can_undo"])
        self.assertEqual(task["next_action"], "inspect_recovery")
        self.assertEqual(task["recovery_path"], str(bundle))
        self.assertIn(str(bundle), render_review(listing))
        self.assertIn("人工核对", render_review(listing))
        return bundle

    def test_interrupted_apply_survives_rotation_and_blocks_retry(self):
        bundle = self.interrupt("apply")
        self.assertEqual(self.path.read_text(), "edited")
        preview = self.svc.peer_apply(self.ws, action="preview")
        self.assertFalse(preview["can_apply"])
        self.assertEqual(preview["recovery_path"], str(bundle))
        self.assertNotIn("review_token", preview)
        (bundle / "manifest.json").write_text("{")
        for action in ("apply", "discard"):
            with self.assertRaisesRegex(ValueError, "人工核对"):
                self.svc.peer_apply(self.ws, action=action, force=True)
        with self.assertRaisesRegex(ValueError, "人工核对"):
            self.svc.peer_iterate(self.ws, "retry")
        self.assertTrue(self.box.exists())

    def test_interrupted_undo_protects_both_versions(self):
        self.svc.peer_apply(self.ws, action="apply")
        bundle = self.interrupt("undo")
        self.assertEqual(self.path.read_text(), "original")
        [prior] = bundle.glob(".rollback-*/note")
        self.assertEqual(prior.read_text(), "edited")
        with self.assertRaisesRegex(ValueError, "人工核对"):
            self.svc.peer_apply(self.ws, action="undo", force=True)
        self.assertTrue(prior.is_file())

    def test_lost_receipt_after_sqlite_commit_does_not_reverse_the_files(self):
        ledger = self.svc.ledger
        update = ledger.update_exchange_status

        def interrupt_after_commit(*args, **kwargs):
            self.assertTrue(update(*args, **kwargs))
            raise KeyboardInterrupt()

        with patch.object(ledger, "update_exchange_status", side_effect=interrupt_after_commit):
            applied = self.svc.peer_apply(self.ws, action="apply")
            self.assertTrue(applied["applied"])
            self.assertEqual(self.path.read_text(), "edited")
            self.assertEqual(ledger.get(self.ident)["status"], "applied")
            bundle = Path(applied["undo_bundle_path"])
            self.assertEqual((bundle / "files/note").read_text(), "original")
            self.assertTrue(self.svc.peer_apply(self.ws, action="undo")["undone"])
            self.assertEqual(ledger.get(self.ident)["status"], "undone")
            self.assertEqual(self.path.read_text(), "original")
            self.assertFalse(bundle.exists())

    def test_interruption_at_the_return_from_publication_keeps_the_only_original(self):
        publish = file_transaction.replace_file

        def publish_and_interrupt(*args, **kwargs):
            publish(*args, **kwargs)
            raise KeyboardInterrupt()

        with patch.object(file_transaction, "replace_file", side_effect=publish_and_interrupt):
            with self.assertRaises(RecoveryRequired):
                self.svc.peer_apply(self.ws, action="apply")
        self.assertEqual(self.path.read_text(), "edited")
        task = self.svc.peer_apply(self.ws)["tasks"][0]
        self.assertEqual(task["next_action"], "inspect_recovery")
        self.assertEqual((Path(task["recovery_path"]) / "files/note").read_text(), "original")

    def test_unreadable_commit_outcome_retains_both_versions(self):
        ledger = self.svc.ledger
        with patch.object(ledger, "update_exchange_status", side_effect=sqlite3.OperationalError("write")), \
                patch.object(ledger, "get", side_effect=sqlite3.OperationalError("read")):
            with self.assertRaisesRegex(RecoveryRequired, "账本"):
                self.svc.peer_apply(self.ws, action="apply")
        self.assertEqual(self.path.read_text(), "edited")
        self.assertEqual(ledger.get(self.ident)["status"], "ready")
        task = self.svc.peer_apply(self.ws)["tasks"][0]
        self.assertEqual(task["next_action"], "inspect_recovery")
        self.assertEqual((Path(task["recovery_path"]) / "files/note").read_text(), "original")

    def test_explicit_retention_renews_the_orphan_cleanup_window(self):
        old = time.time() - 13 * 3600
        os.utime(self.box, (old, old))
        result = self.svc.peer_apply(self.ws, action="apply", cleanup=False)
        self.assertTrue(result["applied"])
        self.assertFalse(result["sandbox_cleaned"])
        self.assertTrue(self.box.is_dir())
        self.svc.peer_apply(self.ws, action="gc")
        self.assertTrue(self.box.is_dir())
        os.utime(self.box, (old, old))
        self.svc.peer_apply(self.ws, action="gc")
        self.assertFalse(self.box.exists())
        self.assertTrue(self.svc.peer_apply(self.ws, action="undo")["undone"])
        self.assertEqual(self.path.read_text(), "original")

    def test_interruption_after_commit_protects_the_proposal_from_global_gc(self):
        self.interrupt("apply", "after")
        self.assertEqual(self.svc.ledger.get(self.ident)["status"], "applied")
        self.path.write_text("subsequent edits")
        old = time.time() - 13 * 3600
        os.utime(self.box, (old, old))
        other = self.root / "another-project"
        other.mkdir()
        self.svc.peer_apply(other, action="gc")
        self.assertEqual((self.box / "note").read_text(), "edited")
        self.assertEqual(self.path.read_text(), "subsequent edits")
        with self.assertRaisesRegex(ValueError, "人工核对"):
            self.svc.peer_apply(self.ws, action="undo")
