"""同一仓库里的不同窗口必须执行第一次派单时的范围约定。"""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver, _init_git_repo
from threadline.config import BridgePaths
from threadline.service import BridgeService


class WorkspaceContractTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repo = root / "project"
        self.origin = self.repo / "original"
        self.other = self.repo / "other"
        for directory in (self.origin, self.other):
            directory.mkdir(parents=True)
            (directory / "note.md").write_text("original")
        _init_git_repo(self.repo)
        self.paths = BridgePaths.detect(home=root)
        self.driver = _ScriptedSandboxDriver("codex", [lambda *_: {}])
        self.service = BridgeService(paths=self.paths, codex_driver=self.driver)

    def start(self, **options):
        return self.service.peer_delegate(self.origin, "draft", output_mode="prose",
                                          task_slug="draft", auto_fix_rounds=0, **options)

    @staticmethod
    def edit_neighbor(cwd, _):
        (cwd.parent / "other" / "note.md").write_text("outside")
        return {}

    @staticmethod
    def edit_original(cwd, _):
        (cwd / "note.md").write_text("edited")
        return {}

    def test_iteration_from_sibling_uses_original_scope_and_reservation(self):
        ticket = self.start(touch_files=["note.md", "reserved.md"])
        self.driver.step_handlers = [self.edit_neighbor]
        bad = self.service.peer_iterate(self.other, "revise", task_slug=ticket["exchange_id"])
        self.assertEqual(bad["status"], "needs_revision")
        self.assertEqual(bad["gate_report"]["scope_and_locks"]["out_of_scope_hits"], ["other/note.md"])
        self.assertEqual(self.service.ledger.get(bad["exchange_id"])["workspace"], str(self.origin))
        with self.assertRaisesRegex(ValueError, "重叠"):
            self.service.peer_delegate(self.origin, "another", touch_files=["reserved.md"])
        with self.assertRaises(ValueError):
            self.service.peer_apply(self.repo, action="apply", force=True)
        self.assertEqual((self.other / "note.md").read_text(), "original")

    def test_background_uses_original_root_and_can_still_apply_from_sibling(self):
        ticket = self.start(touch_files=["note.md"])
        self.driver.step_handlers = [self.edit_original]
        with patch.object(self.service, "_dispatch_async", side_effect=lambda **kwargs: kwargs):
            queued = self.service.peer_iterate(self.other, "revise", task_slug=ticket["exchange_id"], background=True)
        self.assertEqual(queued["method_kwargs"]["workspace"], str(self.origin))
        self.assertEqual(queued["ws"], self.origin)
        ok = queued["fn"]()
        self.assertEqual(ok["status"], "ready")
        plan = self.service.peer_apply(self.other, action="preview", task_slug=ok["exchange_id"])
        self.assertEqual(plan["modified"], ["original/note.md"])
        self.service.peer_apply(self.repo, action="apply", task_slug=plan["exchange_id"],
                                review_token=plan["review_token"])
        self.assertEqual((self.origin / "note.md").read_text(), "edited")
        self.assertEqual((self.other / "note.md").read_text(), "original")

    def test_old_ready_verdict_cannot_bypass_scope_or_exclusions(self):
        self.driver.step_handlers = [self.edit_neighbor]
        ticket = self.start()
        self.assertEqual(ticket["status"], "ready")
        head = self.service.ledger.get(ticket["exchange_id"])
        for rules, key in (({"touch_files": ["note.md"]}, "out_of_scope_hits"),
                           ({"forbidden_files": [str(self.other / "note.md")]}, "forbidden_hits")):
            # 模拟旧版本曾给越界结果签出 ready，内容指纹及已通过的验收记录均有效。
            with sqlite3.connect(self.service.ledger.db_path) as db:
                db.execute("UPDATE exchanges SET spec_json=?, workspace=? WHERE id=?",
                           (json.dumps({**head["spec"], **rules}), str(self.other), head["id"]))
            plan = self.service.peer_apply(self.other, action="preview")
            self.assertFalse(plan["can_apply"])
            self.assertEqual(plan[key], ["other/note.md"])
            self.assertNotIn("review_token", plan)
            with self.assertRaisesRegex(ValueError, "原始契约"):
                self.service.peer_delegate(self.other, "extend", stack_on=ticket["exchange_id"])
            for force in (False, True):
                result = self.service.peer_apply(self.other, action="apply", force=force)
                self.assertFalse(result["applied"])
                self.assertEqual(result[key], plan[key])
            self.assertFalse(list(self.paths.backups_dir.iterdir()))
            self.assertEqual((self.other / "note.md").read_text(), "original")

    def test_original_workspace_cannot_be_retargeted_by_a_symlink(self):
        self.start(touch_files=["note.md"])
        self.origin.rename(self.repo / "archive")
        self.origin.symlink_to(self.other, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "原始工作目录"):
            self.service.peer_iterate(self.other, "revise")
        with self.assertRaisesRegex(ValueError, "原始工作目录"):
            self.service.peer_apply(self.other, action="preview")
        self.assertEqual(len(self.driver.calls), 1)
        self.assertTrue(self.service.peer_apply(self.other, action="discard")["discarded"])

    def test_empty_git_directory_is_created_in_the_copy_instead_of_editing_the_root(self):
        self.origin = self.repo / "empty"
        self.origin.mkdir()
        self.driver.step_handlers = [self.edit_original]
        ticket = self.start(touch_files=["note.md"])
        self.assertEqual(ticket["status"], "ready")
        self.assertEqual(self.service.peer_apply(self.other, action="preview")["added"], ["empty/note.md"])

    def test_empty_entries_and_unreadable_contract_do_not_authorize_unbounded_writes(self):
        for key in ("touch_files", "forbidden_files"):
            with self.assertRaises(ValueError):
                self.start(**{key: ["  "]})
        self.assertFalse(self.driver.calls)
        self.driver.step_handlers = [self.edit_original]
        ticket = self.start(touch_files=["note.md"])
        with sqlite3.connect(self.service.ledger.db_path) as db:
            db.execute("UPDATE exchanges SET spec_json='{' WHERE id=?", (ticket["exchange_id"],))
        for action in ("preview", "apply"):
            with self.assertRaisesRegex(ValueError, "工单契约"):
                self.service.peer_apply(self.origin, action=action)
        with self.assertRaisesRegex(ValueError, "工单契约"):
            self.service.peer_iterate(self.origin, "revise")
        self.assertEqual((self.origin / "note.md").read_text(), "original")
