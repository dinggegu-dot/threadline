"""本地隔离目录中的故障注入、权限和残留回归。"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from threadline import file_transaction as tx, sandbox as sb
from threadline.ast_slicer import build_smart_context_slices


class StorageBounds(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ws = self.root / "project"
        self.box = self.root / "worktrees" / "job"
        self.bak = self.root / "backups"
        self.ws.mkdir()
        for name in ("a", "b"):
            (self.ws / name).write_bytes(b"before")
        (self.ws / "empty").mkdir()

    def prepare(self):
        sb.create_isolated_sandbox(self.ws, self.box, home=self.root)
        for name in ("a", "b"):
            (self.box / name).write_bytes(b"after")

    def apply(self, **kwargs):
        return sb.pre_rebase_and_apply_sandbox(self.box, backups_dir=self.bak, home=self.root,
                                               task_slug="abc", exchange_id="ex", **kwargs)

    def gc(self):
        return sb.prune_threadline_storage(worktrees_dir=self.box.parent, backups_dir=self.bak,
                                           runs_dir=self.root / "runs", active_sandbox_paths={str(self.box)})

    def test_metadata_tamper_cannot_redirect_writes_or_cleanup(self):
        self.prepare()
        link = self.ws / "link"
        link.symlink_to(self.ws / "a")
        meta = self.box / sb.SANDBOX_META_FILENAME
        raw = json.loads(meta.read_text())
        raw.update(primary_root=str(self.root), hydrated_links=[{"rel_path": str(link)}])
        meta.write_text(json.dumps(raw))
        with self.assertRaises(ValueError):
            self.apply(force=True)
        sb.remove_isolated_sandbox(self.ws, self.box)
        self.assertTrue(link.is_symlink())
        self.assertEqual(list(self.box.parent.iterdir()), [])

    def test_excludes_heavy_dirs_and_outside_slices(self):
        for part in ("a1/.venv3", "node_modules", "__pycache__", "nested/.git"):
            dep = self.ws / part
            dep.mkdir(parents=True)
            (dep / "payload").write_text("noise")
        self.prepare()
        self.assertEqual(set(sb.load_sandbox_metadata(self.box)["main_baseline_hashes"]), {"a", "b"})
        outside = self.root / "outside.py"
        outside.write_text("def private_data(): pass")
        self.assertEqual(build_smart_context_slices(self.ws, must_reuse=["../outside.py"]), ("", []))
        self.assertEqual(sb._normalize_scope_pattern(".env", self.ws, self.ws), ".env")

    def test_reject_symlink_parent_and_protect_hardlinks(self):
        self.prepare()
        (self.box / "sub").mkdir()
        (self.box / "sub/new").write_text("x")
        (self.ws / "sub").symlink_to(self.root)
        with self.assertRaises(ValueError):
            self.apply(force=True)
        self.assertFalse((self.root / "new").exists())
        (self.ws / "sub").unlink()
        os.link(self.ws / "a", self.root / "alias")
        with self.assertRaisesRegex(ValueError, "硬链接"):
            self.apply()
        self.assertEqual((self.root / "alias").read_bytes(), b"before")
        self.assertTrue((self.ws / "a").samefile(self.root / "alias"))

    def test_mid_apply_and_undo_failure_restore_files_and_clean_temps(self):
        self.prepare()
        from threadline import atomic_publish
        real = atomic_publish.exchange

        def fail_b(parent, src, dst):
            if dst == "b":
                raise OSError("injected second write failure")
            real(parent, src, dst)

        with patch.object(atomic_publish, "exchange", side_effect=fail_b), self.assertRaises(OSError):
            self.apply()
        self.assertEqual((self.ws / "a").read_bytes(), b"before")
        self.assertEqual(list(self.bak.iterdir()), [])
        (self.box / "empty").mkdir()
        (self.box / "empty/new").write_text("test")
        bundle = Path(self.apply()["undo_bundle_path"])
        with patch.object(atomic_publish, "exchange", side_effect=fail_b), self.assertRaises(OSError):
            sb.undo_applied_bundle(self.ws, bundle)
        self.assertEqual((self.ws / "a").read_bytes(), b"after")
        self.assertFalse(list(self.ws.rglob(".tl-*")))
        sb.undo_applied_bundle(self.ws, bundle)
        self.assertTrue((self.ws / "empty").is_dir())
        self.assertEqual(list(self.bak.iterdir()), [])

    def test_corrupt_backup_refused_before_any_undo_write(self):
        self.prepare()
        bundle = Path(self.apply()["undo_bundle_path"])
        self.assertEqual((bundle / "files/a").stat().st_mode & 0o777, 0o600)
        (bundle / "files/b").write_bytes(b"corrupt")
        with self.assertRaises(ValueError):
            sb.undo_applied_bundle(self.ws, bundle, force=True)
        self.assertEqual((self.ws / "a").read_bytes(), b"after")

    def test_seal_and_directory_cleaned_on_creation_error(self):
        with patch.object(sb, "_copy_entry_cow", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.prepare()
        self.assertFalse(list(self.box.parent.iterdir()))

    def test_gc_skips_active_and_cannot_race_undo(self):
        self.prepare()
        os.utime(self.box, (1, 1))
        bundle = Path(self.apply()["undo_bundle_path"])
        with tx.storage_lock(self.bak), self.assertRaises(BlockingIOError):
            sb.undo_applied_bundle(self.ws, bundle)
        runs = self.root / "runs"
        runs.mkdir()
        for i in range(20):
            (runs / f"{i}.jsonl").touch()
        self.gc()
        self.assertTrue(self.box.is_dir())
        self.assertEqual(len(list(runs.iterdir())), 15)
        self.assertTrue(bundle.is_dir())

    def test_concurrent_main_edit_during_verify_is_preserved(self):
        self.prepare()
        (self.ws / "extra").write_text("drift")

        def verify(*args, **kwargs):
            (self.ws / "a").write_text("manual")
            return {"passed": True}

        with patch.object(sb, "run_isolated_verify_cmds", side_effect=verify), self.assertRaises(ValueError):
            self.apply(verify_cmds=["true"])
        self.assertEqual((self.ws / "a").read_text(), "manual")

    def test_unittest_duration_does_not_change_failure_signature(self):
        self.prepare()

        def verify(elapsed, assertion):
            output = (
                f"AssertionError: {assertion}\n" + "-" * 70
                + f"\nRan 1 test in {elapsed}s\n\nFAILED (failures=1)\n"
            )
            with patch.object(sb, "_run_bounded", return_value=(1, output)):
                report = sb.run_isolated_verify_cmds(self.box, ["python3 -B -m unittest"], home=self.root)
            self.assertIn(f"in {elapsed}s", report["results"][0]["output_tail"])
            return report["error_signature"]

        first = verify("0.000", "-1 != 6")
        self.assertEqual(first, verify("0.001", "-1 != 6"))
        self.assertNotEqual(first, verify("0.001", "5 != 6"))

    def test_missing_seatbelt_fails_closed_and_output_is_bounded(self):
        self.prepare()
        with patch.object(sb, "_SANDBOX_EXEC", self.root / "missing"), self.assertRaises(RuntimeError):
            sb.run_isolated_verify_cmds(self.box, ["false"], home=self.root)
        start = time.monotonic()
        report = sb.run_isolated_verify_cmds(self.box, ["sleep 5 & wait"], home=self.root,
                                             timeout_sec=0.2, use_seatbelt=False)
        self.assertTrue(report["results"][0]["timed_out"])
        self.assertLess(time.monotonic() - start, 3)
        rc, tail = sb._run_bounded(["/usr/bin/head", "-c", "131072", "/dev/zero"], self.box, os.environ, 3)
        self.assertEqual((rc, len(tail)), (0, 16384))

    def test_dirty_file_omitted_from_git_baseline_is_not_overwritten(self):
        from threadline.git_truth import _snapshot_main_dirty_digest

        def git(*args):
            subprocess.run(["git", *args], cwd=self.ws, check=True, capture_output=True)

        git("init", "-q")
        git("add", "a", "b")
        git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
        (self.ws / "a").write_text("unsaved")
        untracked = self.ws / "notes"
        untracked.write_text("one")
        original = _snapshot_main_dirty_digest(self.ws)
        untracked.write_text("two")
        self.assertNotEqual(original, _snapshot_main_dirty_digest(self.ws))
        sb.create_isolated_sandbox(self.ws, self.box, include_dirty=False, home=self.root)
        try:
            (self.box / "a").write_text("edit")
            with self.assertRaises(ValueError):
                self.apply()
            self.assertEqual((self.ws / "a").read_text(), "unsaved")
        finally:
            sb.remove_isolated_sandbox(self.ws, self.box)
        self.assertFalse(list(self.box.parent.iterdir()))

    def test_expired_bundle_and_log_gc_preserve_unrelated_files(self):
        self.prepare()
        bundle = Path(self.apply()["undo_bundle_path"])
        manifest = bundle / "manifest.json"
        data = json.loads(manifest.read_text())
        data["created_at"] = time.time() - 25 * 3600
        manifest.write_text(json.dumps(data))
        keep = self.bak / "unrelated.txt"
        keep.touch()
        os.utime(keep, (1, 1))
        self.gc()
        self.assertFalse(bundle.exists())
        self.assertTrue(keep.exists())

    def test_apply_preserves_private_mode_and_git_deletion(self):
        from threadline.git_truth import apply_worktree_changeset
        (self.ws / "a").chmod(0o600)
        self.prepare()
        (self.box / "a").chmod(0o644)
        self.apply()
        self.assertEqual((self.ws / "a").stat().st_mode & 0o777, 0o600)
        sb.remove_isolated_sandbox(self.ws, self.box)
        for args in (["init", "-q"], ["add", "b"],
                     ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base"]):
            subprocess.run(["git", *args], cwd=self.ws, check=True, capture_output=True)
        (self.ws / "b").unlink()
        meta = sb.create_isolated_sandbox(self.ws, self.box, include_dirty=False, home=self.root)
        try:
            (self.box / "b").write_text("revived")
            with self.assertRaises(ValueError):
                self.apply()
            (self.box / "a").write_text("overwrite")
            with self.assertRaises(ValueError):
                apply_worktree_changeset(self.ws, self.box, base_sha=meta["base_sha"], backups_dir=self.bak,
                                         exchange_id="test", force=True)
            self.assertFalse((self.ws / "b").exists())
            self.assertEqual((self.ws / "a").read_text(), "after")
        finally:
            sb.remove_isolated_sandbox(self.ws, self.box)
