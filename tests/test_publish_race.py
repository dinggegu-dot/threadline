"""在最后一次常规检查和原生发布之间注入真实磁盘写入。"""
import errno
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver
from threadline import atomic_publish
from threadline.config import BridgePaths
from threadline.file_transaction import RecoveryRequired
from threadline.service import BridgeService


class PublishRaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        fixture_home = patch.dict(os.environ, {"HOME": str(self.root)})
        fixture_home.start()
        self.addCleanup(fixture_home.stop)
        self.ws = self.root / "project"
        self.ws.mkdir()
        self.note = self.ws / "note"
        self.note.write_text("initial")
        self.paths = BridgePaths.detect(home=self.root, ledger_dir=self.root / "state")

    def prepare(self, *, delete=False, add=False):
        def writer(cwd, _kw):
            if delete:
                (cwd / "note").unlink()
            else:
                (cwd / "note").write_text("reviewed")
            if add:
                (cwd / "added").write_text("new")
            return {}

        self.service = BridgeService(paths=self.paths, codex_driver=_ScriptedSandboxDriver("codex", [writer]))
        ticket = self.service.peer_delegate(self.ws, "offline only", task_slug="note")
        self.exchange = ticket["exchange_id"]
        self.assertEqual(ticket["status"], "ready")

    def assert_no_staging(self):
        self.assertFalse(list(self.ws.glob(".tl-*")))

    def apply(self, action="apply"):
        return self.service.peer_apply(self.ws, action=action, task_slug=self.exchange)

    def test_in_place_edit_after_last_check_stays_on_original_path(self):
        self.prepare()
        real = atomic_publish.exchange
        injected = []

        def edit_then_exchange(parent, a, b):
            if b == "note" and not injected:
                self.note.write_text("latest human edit")
                injected.append(True)
            return real(parent, a, b)

        with patch.object(atomic_publish, "exchange", side_effect=edit_then_exchange):
            with self.assertRaisesRegex(ValueError, "并发改动"):
                self.apply()
        self.assertTrue(injected)
        self.assertEqual(self.note.read_text(), "latest human edit")
        self.assertFalse(list(self.paths.backups_dir.glob("undo-*")))
        self.assert_no_staging()

    def test_same_name_new_inode_is_preserved_even_with_identical_bytes_and_mode(self):
        self.prepare()
        real = atomic_publish.exchange
        replacement_inode = []

        def edit_then_exchange(parent, a, b):
            if b == "note" and not replacement_inode:
                newcomer = self.ws / "new-inode"
                newcomer.write_bytes(self.note.read_bytes())
                newcomer.chmod(self.note.stat().st_mode & 0o777)
                replacement_inode.append(newcomer.stat().st_ino)
                newcomer.replace(self.note)
            return real(parent, a, b)

        with patch.object(atomic_publish, "exchange", side_effect=edit_then_exchange):
            with self.assertRaisesRegex(ValueError, "并发改动"):
                self.apply()
        self.assertEqual(self.note.stat().st_ino, replacement_inode[0])
        self.assertEqual(self.note.read_text(), "initial")
        self.assert_no_staging()

    def test_delete_preserves_a_late_edit_instead_of_unlinking_it(self):
        self.prepare(delete=True)
        real = atomic_publish.move_exclusive

        def edit_then_move(parent, source, target):
            if source == "note":
                self.note.write_text("saved by user")
            return real(parent, source, target)

        with patch.object(atomic_publish, "move_exclusive", side_effect=edit_then_move):
            with self.assertRaisesRegex(ValueError, "并发改动"):
                self.apply()
        self.assertEqual(self.note.read_text(), "saved by user")
        self.assert_no_staging()

    def test_undo_protects_post_apply_edits_and_preserves_original_bundle(self):
        self.prepare()
        result = self.apply()
        real = atomic_publish.exchange
        injected = []

        def edit_then_exchange(parent, a, b):
            if b == "note" and not injected:
                self.note.write_text("human change after apply")
                injected.append(True)
            return real(parent, a, b)

        with patch.object(atomic_publish, "exchange", side_effect=edit_then_exchange):
            with self.assertRaisesRegex(ValueError, "并发改动"):
                self.apply("undo")
        self.assertEqual(self.note.read_text(), "human change after apply")
        self.assertEqual((Path(result["undo_bundle_path"]) / "files" / "note").read_text(), "initial")
        self.assert_no_staging()

    def test_concurrent_edit_on_both_sides_keeps_both_and_recovery_marker(self):
        self.prepare()
        real = atomic_publish.exchange

        def edit_both_sides(parent, a, b):
            if b != "note":
                return real(parent, a, b)
            self.note.write_text("edit before swap")
            real(parent, a, b)
            self.note.write_text("edit after swap")

        with patch.object(atomic_publish, "exchange", side_effect=edit_both_sides):
            with self.assertRaises(RecoveryRequired) as exc:
                self.apply()
        self.assertEqual(self.note.read_text(), "edit after swap")
        [displaced] = self.ws.glob(".tl-write-*")
        self.assertEqual(displaced.read_text(), "edit before swap")
        self.assertIn(str(displaced), str(exc.exception))
        [bundle] = self.paths.backups_dir.glob("undo-*")
        self.assertTrue((bundle / ".recovery-required").exists())
        self.assertEqual((bundle / "files" / "note").read_text(), "initial")

    def test_concurrent_recreate_after_delete_keeps_both(self):
        self.prepare(delete=True)
        real = atomic_publish.move_exclusive

        def recreate(parent, source, target):
            real(parent, source, target)
            if source == "note":
                self.note.write_text("new human inode")

        with patch.object(atomic_publish, "move_exclusive", side_effect=recreate):
            with self.assertRaises(RecoveryRequired):
                self.apply()
        self.assertEqual(self.note.read_text(), "new human inode")
        [displaced] = self.ws.glob(".tl-write-*")
        self.assertEqual(displaced.read_text(), "initial")
        [bundle] = self.paths.backups_dir.glob("undo-*")
        self.assertTrue((bundle / ".recovery-required").exists())

    def test_process_exit_at_native_exchange_preserves_displaced_version(self):
        self.prepare()
        interrupt = textwrap.dedent("""\
            import os
            from pathlib import Path
            import sys
            from threadline import atomic_publish
            from threadline.config import BridgePaths
            from threadline.service import BridgeService

            root = Path(sys.argv[1])
            workspace = root / "project"
            svc = BridgeService(paths=BridgePaths.detect(home=root, ledger_dir=root / "state"))
            real = atomic_publish.exchange

            def interrupt(parent, source, target):
                if target == "note":
                    (workspace / "note").write_text("hand edit just before exchange")
                    real(parent, source, target)
                    os._exit(95)
                real(parent, source, target)

            atomic_publish.exchange = interrupt
            svc.peer_apply(workspace, action="apply", task_slug=sys.argv[2])
        """)
        root = Path(__file__).resolve().parents[1]
        process = subprocess.run(
            [sys.executable, "-B", "-c", interrupt, str(self.root), self.exchange],
            cwd=root, env={**os.environ, "HOME": str(self.root), "PYTHONPATH": str(root)}, timeout=15,
        )
        self.assertEqual(process.returncode, 95)
        self.assertEqual(self.note.read_text(), "reviewed")
        [displaced] = self.ws.glob(".tl-write-*")
        self.assertEqual(displaced.read_text(), "hand edit just before exchange")
        [bundle] = self.paths.backups_dir.glob("undo-*")
        self.assertEqual((bundle / "files" / "note").read_text(), "initial")
        self.assertTrue((bundle / ".recovery-required").exists())

    def test_unsupported_volume_stops_before_publishing_new_or_existing_targets(self):
        self.prepare(add=True)
        with patch.object(atomic_publish, "exchange", side_effect=OSError(errno.ENOTSUP, "fixture")):
            with self.assertRaisesRegex(ValueError, "目标文件系统不支持"):
                self.apply()
        self.assertEqual(self.note.read_text(), "initial")
        self.assertFalse((self.ws / "added").exists())
        self.assertFalse(list(self.paths.backups_dir.glob("undo-*")))
        self.assert_no_staging()

    def test_unsupported_volume_also_stops_new_only_operation_before_creating_directories(self):
        def writer(cwd, _kw):
            (cwd / "new-dir").mkdir()
            (cwd / "new-dir" / "note").write_text("new")
            return {}

        self.service = BridgeService(paths=self.paths, codex_driver=_ScriptedSandboxDriver("codex", [writer]))
        ticket = self.service.peer_delegate(self.ws, "offline only", task_slug="note")
        self.exchange = ticket["exchange_id"]
        with patch.object(atomic_publish, "move_exclusive", side_effect=OSError(errno.ENOTSUP, "fixture")):
            with self.assertRaisesRegex(ValueError, "目标文件系统不支持"):
                self.apply()
        self.assertFalse((self.ws / "new-dir").exists())
        self.assert_no_staging()
