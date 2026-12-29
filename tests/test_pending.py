"""首轮仍在运行时的跨窗口派单保护。使用真实锁、隔离区和临时 SQLite。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver, _init_git_repo
from threadline.config import BridgePaths
from threadline.service import BridgeService


class PendingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.ws = self.root / "project"
        self.ws.mkdir()
        self.paths = BridgePaths.detect(home=self.root)
        self.driver = _ScriptedSandboxDriver("codex", [self.update])
        self.service = BridgeService(paths=self.paths, codex_driver=self.driver)

    @staticmethod
    def update(root, _kwargs):
        (root / "note.md").write_text("edited")
        return {}

    def test_pending_work_is_visible_across_clients_and_releases_after_failure(self):
        started, release = Event(), Event()

        def first(_root, _kwargs):
            started.set()
            if not release.wait(10):
                raise TimeoutError("fixture stalled")
            raise RuntimeError("offline failure")

        other = BridgeService(paths=self.paths, codex_driver=_ScriptedSandboxDriver("codex", [first]))
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(other.peer_delegate, self.ws, "first", task_slug="open", touch_files=["src/*.py"])
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaisesRegex(ValueError, "同名"):
                    self.service.peer_delegate(self.ws, "repeat", task_slug="open", allow_overlap=True)
                with self.assertRaisesRegex(ValueError, "重叠"):
                    self.service.peer_delegate(self.ws, "same file", task_slug="next", touch_files=["src/calc.py"])
                self.assertFalse(self.driver.calls)
                result = self.service.peer_delegate(self.ws, "docs", task_slug="docs", touch_files=["note.md"])
                self.assertEqual(result["status"], "ready")
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, "offline failure"):
                future.result(timeout=5)
        self.assertEqual(list(self.paths.runs_dir.glob("*.claim")), [])
        self.service.peer_apply(self.ws, action="discard", task_slug="docs")
        self.assertEqual(self.service.peer_delegate(self.ws, "retry", task_slug="open")["status"], "ready")

    def test_process_crash_leaves_no_permanent_reservation(self):
        src = """import os, sys
from pathlib import Path
from threadline.pending import reserve_work
with reserve_work(Path(sys.argv[1]), {'workspace': sys.argv[2], 'task_slug': 'open'}, lambda _: None):
    os._exit(2)
"""
        result = subprocess.run([sys.executable, "-B", "-c", src, str(self.paths.runs_dir), str(self.ws)],
                                cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 2, result.stderr)
        [abandoned] = self.paths.runs_dir.glob("*.claim")
        self.assertEqual(abandoned.stat().st_mode & 0o777, 0o600)
        self.service.peer_delegate(self.ws, "retry", task_slug="open")
        self.assertFalse(abandoned.exists())

    def test_nested_project_and_repository_relative_snapshot_dont_double_prefix(self):
        _init_git_repo(self.ws)
        child = self.ws / "pkg"
        child.mkdir()
        (child / "note.md").write_text("original")
        first = self.service.peer_delegate(child, "nested", task_slug="child", touch_files=["."])
        self.assertEqual(first["status"], "ready")
        with self.assertRaisesRegex(ValueError, "重叠"):
            self.service.peer_delegate(self.ws, "also nested", task_slug="parent", touch_files=["pkg/note.md"])
        second = self.service.peer_delegate(self.ws, "root", task_slug="root", touch_files=["note.md"])
        self.assertEqual(second["status"], "ready")

    def test_reusing_a_name_cannot_retarget_a_queued_iteration_or_stack(self):
        old = self.service.peer_delegate(self.ws, "base", task_slug="reuse", touch_files=["note.md"])
        with patch.object(self.service, "_dispatch_async", side_effect=lambda **kwargs: kwargs):
            queued = self.service.peer_iterate(self.ws, "update", task_slug="reuse", background=True)
            stack = self.service.peer_delegate(self.ws, "more", task_slug="second", stack_on=old["exchange_id"],
                                               touch_files=["note.md"], background=True)
        self.assertEqual(queued["method_kwargs"]["task_slug"], old["exchange_id"])
        self.assertEqual(stack["method_kwargs"]["stack_on"], old["exchange_id"])
        self.service.peer_apply(self.ws, action="discard", task_slug=old["exchange_id"])
        replacement = self.service.peer_delegate(self.ws, "new", task_slug="reuse")
        for pending in (queued, stack):
            with self.assertRaisesRegex(ValueError, "不可执行"):
                pending["fn"]()
        self.assertTrue(Path(replacement["sandbox_root"]).is_dir())
        self.assertEqual(len(self.driver.calls), 2)

    @unittest.skipUnless(sys.platform == "darwin", "Darwin 卷名规则")
    def test_dispatch_rejects_case_aliases_on_an_insensitive_volume(self):
        with patch("os.pathconf", return_value=0):
            self.service.peer_delegate(self.ws, "first", task_slug="first", touch_files=["Docs/*.md"],
                                       output_mode="prose", auto_fix_rounds=0)
            with self.assertRaisesRegex(ValueError, "重叠"):
                self.service.peer_delegate(self.ws, "second", task_slug="second", touch_files=["docs/readme.MD"])
        self.assertEqual(len(self.driver.calls), 1)

    def test_reject_invalid_scope_before_calling_driver(self):
        for key in ("touch_files", "forbidden_files"):
            with self.assertRaises(ValueError):
                self.service.peer_delegate(self.ws, "bad", **{key: [str(self.root / "outside")]})
        self.assertFalse(self.driver.calls)
        self.assertFalse(list(self.paths.worktrees_dir.glob("*")))
