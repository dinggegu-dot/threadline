"""撤回选择的回归，使用真实文件和账本及离线替身。"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver
from threadline.config import BridgePaths
from threadline.service import BridgeService


class UndoSelectionTest(unittest.TestCase):
    def test_default_undo_refuses_multiple_applied_heads_even_in_reverse_apply_order(self):
        with tempfile.TemporaryDirectory(prefix="threadline-undo-selection-") as scratch:
            root = Path(scratch).resolve()
            home = root / "home"
            workspace = root / "project"
            home.mkdir()
            workspace.mkdir()
            first, second = workspace / "first.txt", workspace / "second.txt"
            for file in (first, second):
                file.write_text("before")

            def edit(name):
                def change(sandbox, _options):
                    (sandbox / name).write_text("after")
                    return {}
                return change

            with patch.dict(os.environ, {"HOME": str(home), "THREADLINE_HOME": str(home), "TMPDIR": str(root)}):
                driver = _ScriptedSandboxDriver("codex", [edit(first.name), edit(second.name)])
                paths = BridgePaths.detect(home=home, ledger_dir=root / "state")
                service = BridgeService(paths=paths, codex_driver=driver, host_runtime="antigravity")
                older = service.peer_delegate(workspace, "First", target_runtime="codex",
                                              task_slug="first", touch_files=[first.name])
                newer = service.peer_delegate(workspace, "Second", target_runtime="codex",
                                              task_slug="second", touch_files=[second.name])
                for ticket in (newer, older):
                    ident = ticket["exchange_id"]
                    preview = service.peer_apply(workspace, action="preview", task_slug=ident)
                    self.assertTrue(service.peer_apply(workspace, action="apply", task_slug=ident,
                                                       review_token=preview["review_token"])["applied"])

                with self.assertRaisesRegex(ValueError, "2 张工单可撤回.*exchange_id") as blocked:
                    service.peer_apply(workspace, action="undo")
                self.assertIn(older["exchange_id"], str(blocked.exception))
                self.assertIn(newer["exchange_id"], str(blocked.exception))
                self.assertEqual((first.read_text(), second.read_text()), ("after", "after"))

                undo = service.peer_apply(workspace, action="undo", task_slug=older["exchange_id"])
                self.assertEqual(undo["exchange_id"], older["exchange_id"])
                self.assertEqual((first.read_text(), second.read_text()), ("before", "after"))
                undo = service.peer_apply(workspace, action="undo")
                self.assertEqual(undo["exchange_id"], newer["exchange_id"])
                self.assertEqual((first.read_text(), second.read_text()), ("before", "before"))
