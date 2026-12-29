"""即使执行方自行提交，项目的索引、提交对象和引用也不应被试改污染。"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_git_truth import _init_git_repo
from test_v5_supervised_delegation import _ScriptedSandboxDriver
from threadline.config import BridgePaths
from threadline.git_truth import create_isolated_worktree, remove_isolated_worktree
from threadline.service import BridgeService


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True).stdout


def snapshot(root):
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino)
            for p in root.rglob("*") if p.is_file() and not p.is_symlink()}


class GitIsolationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "仓库 with spaces"
        env = patch.dict(os.environ, {"HOME": str(self.root), "THREADLINE_HOME": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        _init_git_repo(self.repo)
        self.paths = BridgePaths.detect(home=self.root, ledger_dir=self.root / "state")

    def test_dirty_snapshot_and_peer_commit_leave_no_trace_in_source_even_during_dispatch(self):
        (self.repo / ".git/info/exclude").write_text("local-cache\n")
        (self.repo / "local-cache").write_text("not for dispatch")
        (self.repo / "app.py").write_text("staged\n")
        git(self.repo, "add", "app.py")
        (self.repo / "app.py").write_text("newer unstaged\n")
        (self.repo / "extra").write_text("untracked")
        before = snapshot(self.repo)

        def change(cwd, _):
            self.assertEqual(snapshot(self.repo), before)
            self.assertEqual(git(cwd, "remote"), b"")
            self.assertEqual(git(cwd, "status", "--porcelain"), b"")
            self.assertFalse((cwd / "local-cache").exists())
            self.assertEqual((cwd / "app.py").read_text(), "newer unstaged\n")
            self.assertEqual((cwd / "extra").read_text(), "untracked")
            (cwd / "local-cache").write_text("created by verification")
            (cwd / "app.py").write_text("review me\n")
            git(cwd, "add", "-A")
            git(cwd, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "peer")
            git(cwd, "branch", "only-in-the-sandbox")
            return {}

        service = BridgeService(paths=self.paths, codex_driver=_ScriptedSandboxDriver("codex", [change]))
        ticket = service.peer_delegate(self.repo, "test", touch_files=["app.py"])
        self.assertEqual(snapshot(self.repo), before)
        self.assertEqual(ticket["status"], "ready")
        review = service.peer_apply(self.repo, action="preview")
        self.assertEqual(review["modified"], ["app.py"])
        self.assertEqual(snapshot(self.repo), before)
        self.assertTrue(service.peer_apply(self.repo, action="discard")["sandbox_cleaned"])
        self.assertEqual(snapshot(self.repo), before)
        self.assertFalse(list(self.paths.worktrees_dir.iterdir()))

    def test_linked_source_with_detached_head_supports_apply_and_undo(self):
        linked = self.root / "other"
        git(self.repo, "worktree", "add", "--quiet", "--detach", str(linked), "HEAD")
        before = snapshot(self.repo), (linked / ".git").read_bytes()

        def change(cwd, _):
            (cwd / "app.py").write_text("edited\n")
            return {}

        service = BridgeService(paths=self.paths, codex_driver=_ScriptedSandboxDriver("codex", [change]))
        service.peer_delegate(linked, "edit")
        review = service.peer_apply(linked, action="preview")
        self.assertTrue(service.peer_apply(linked, action="apply", review_token=review["review_token"])["applied"])
        self.assertEqual((linked / "app.py").read_text(), "edited\n")
        service.peer_apply(linked, action="undo")
        self.assertEqual((linked / "app.py").read_bytes(), (self.repo / "app.py").read_bytes())
        self.assertEqual((snapshot(self.repo), (linked / ".git").read_bytes()), before)

    def test_committing_a_staged_blob_does_not_retimestamp_source_objects(self):
        # 对象借用会让 git add 刷新原仓已有对象的时间，特别是有重复内容和已暂存文件时。
        (self.repo / "same.py").write_bytes((self.repo / "app.py").read_bytes())
        git(self.repo, "add", "same.py")
        git(self.repo, "commit", "-qm", "duplicate")
        (self.repo / "app.py").write_text("local staged contents\n")
        git(self.repo, "add", "app.py")
        for obj in (self.repo / ".git/objects").glob("??/*"):
            if obj.is_file():
                os.utime(obj, (1000, 1000))
        before = snapshot(self.repo)
        private, _ = create_isolated_worktree(self.repo, self.root / "task", include_dirty=True)
        self.assertEqual((private / "app.py").read_text(), "local staged contents\n")
        self.assertEqual(before, snapshot(self.repo))
        self.assertFalse((private / ".git/objects/info/alternates").exists())
        remove_isolated_worktree(self.repo, private)
        self.assertEqual(before, snapshot(self.repo))

    def test_checkout_can_read_its_baseline_while_original_is_unavailable(self):
        parent = git(self.repo, "rev-parse", "HEAD").strip()
        (self.repo / "other").write_text("another commit")
        git(self.repo, "add", "other")
        git(self.repo, "commit", "-qm", "second")
        before = snapshot(self.repo)
        private, base = create_isolated_worktree(self.repo, self.root / "task", ref=parent.decode())
        moved = self.repo.rename(self.root / "relocated")
        self.assertEqual(git(private, "show", base + ":app.py"), (moved / "app.py").read_bytes())
        self.assertEqual(git(private, "remote"), b"")
        self.assertEqual(git(private, "rev-list", "--count", "HEAD").strip(), b"1")
        moved.rename(self.repo)
        remove_isolated_worktree(self.repo, private)
        self.assertEqual(snapshot(self.repo), before)

    def test_checkout_cleans_up_if_local_git_transport_is_disabled(self):
        before = snapshot(self.repo)
        dest = self.root / "no-local-transport"
        with patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": ""}):
            with self.assertRaisesRegex(ValueError, "Git 策略"):
                create_isolated_worktree(self.repo, dest)
        self.assertFalse(dest.exists())
        self.assertEqual(snapshot(self.repo), before)

    def test_no_dirty_excludes_uncommitted_source_from_prompt_and_focus_attachments(self):
        for kind in ("delegate", "elevate", "try_worktree"):
            with self.subTest(kind=kind):
                (self.repo / "app.py").write_text("print('synthetic_in_progress')\n")
                (self.repo / "AGENTS.md").write_text("synthetic_local_draft")

                def change(cwd, request):
                    self.assertIn("print('v1')", (cwd / "app.py").read_text())
                    (cwd / "app.py").write_text("done\n")
                    return {}

                driver = _ScriptedSandboxDriver("codex", [change])
                service = BridgeService(paths=self.paths, codex_driver=driver)
                options = dict(include_dirty=False, target_runtime="codex")
                if kind == "delegate":
                    ticket = service.peer_delegate(self.repo, "edit", touch_files=["app.py"],
                                                   focus_files=[str(self.repo / "app.py")], **options)
                elif kind == "elevate":
                    ticket = service.peer_elevate(self.repo, "edit", frontend_files=["app.py"],
                                                  visual_check=False, **options)
                else:
                    ticket = service.peer_try_in_worktree(self.repo, "edit", **options)
                call = driver.calls[0]
                service.peer_apply(self.repo, action="discard", task_slug=ticket["exchange_id"])
                self.assertNotIn("synthetic_in_progress", call["prompt"])
                self.assertNotIn("synthetic_local_draft", call["prompt"])
                self.assertNotIn(self.repo / "app.py", call.get("extra_read_paths", ()))
                if kind != "try_worktree":
                    self.assertIn("print('v1')", call["prompt"])

    def test_no_dirty_never_falls_back_to_an_untracked_attachment(self):
        extra = self.repo / "draft.md"
        extra.write_text("only a draft")
        driver = _ScriptedSandboxDriver("codex", [lambda *_: {}])
        service = BridgeService(paths=self.paths, codex_driver=driver)
        with self.assertRaisesRegex(ValueError, "--no-dirty"):
            service.peer_delegate(self.repo, "edit", focus_files=[str(extra)], include_dirty=False)
        self.assertEqual(len(driver.calls), 0)
        self.assertFalse(list(self.paths.worktrees_dir.iterdir()))
        self.assertEqual(extra.read_text(), "only a draft")

    def test_standalone_repository_is_not_a_disposable_checkout(self):
        other = self.root / "other"
        _init_git_repo(other)
        before = snapshot(other)
        with self.assertRaises(ValueError):
            remove_isolated_worktree(self.repo, other)
        self.assertEqual(before, snapshot(other))

    def test_private_checkout_keeps_local_line_endings(self):
        git(self.repo, "config", "--local", "core.autocrlf", "true")
        checkout, _ = create_isolated_worktree(self.repo, self.root / "copy")
        self.assertTrue((checkout / "app.py").read_bytes().endswith(b"\r\n"))
        self.assertEqual(git(checkout, "status", "--porcelain"), b"")
        remove_isolated_worktree(self.repo, checkout)

    def test_crlf_baseline_preview_apply_and_undo_are_byte_exact(self):
        git(self.repo, "config", "--local", "core.autocrlf", "true")
        path = self.repo / "app.py"
        path.rename(self.root / "lf")
        git(self.repo, "checkout", "--", "app.py")
        before = path.read_bytes()
        self.assertEqual(before, b"print('v1')\r\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), b"")

        def change(cwd, _):
            (cwd / "app.py").write_bytes(b"print('edited')\r\n")
            return {}

        driver = _ScriptedSandboxDriver("codex", [change, change])
        service = BridgeService(paths=self.paths, codex_driver=driver)
        service.peer_delegate(self.repo, "edit")
        review = service.peer_apply(self.repo, action="preview")
        self.assertTrue(review["can_apply"])
        service.peer_apply(self.repo, action="apply", review_token=review["review_token"])
        self.assertEqual(path.read_bytes(), b"print('edited')\r\n")
        service.peer_apply(self.repo, action="undo")
        self.assertEqual(path.read_bytes(), before)
        legacy = service.peer_try_in_worktree(self.repo, "edit", target_runtime="codex")
        service.peer_try_in_worktree(self.repo, action="apply", exchange_id=legacy["exchange_id"])
        self.assertEqual(path.read_bytes(), b"print('edited')\r\n")

    def test_cannot_mask_an_uncommitted_end_of_line_change_as_a_conversion(self):
        git(self.repo, "config", "--local", "core.autocrlf", "false")
        path = self.repo / "app.py"
        path.write_bytes(b"print('v1')\r\n")
        self.assertTrue(git(self.repo, "status", "--porcelain"))

        def change(cwd, _):
            (cwd / "app.py").write_bytes(b"new\n")
            return {}

        service = BridgeService(paths=self.paths, codex_driver=_ScriptedSandboxDriver("codex", [change]))
        service.peer_delegate(self.repo, "edit", include_dirty=False)
        with self.assertRaisesRegex(ValueError, "隔离基线"):
            service.peer_apply(self.repo, action="preview")
        self.assertEqual(path.read_bytes(), b"print('v1')\r\n")

    def test_failed_dispatch_cleans_only_the_private_checkout(self):
        (self.repo / "app.py").write_text("local\n")
        before = snapshot(self.repo)
        with self.assertRaises((ValueError, RuntimeError, subprocess.CalledProcessError)):
            create_isolated_worktree(self.repo, self.root / "failed", ref="missing-branch")
        self.assertFalse((self.root / "failed").exists())
        self.assertEqual(snapshot(self.repo), before)

    def test_old_linked_checkout_can_still_be_removed(self):
        old = self.root / "old"
        git(self.repo, "worktree", "add", "--quiet", "--detach", str(old), "HEAD")
        remove_isolated_worktree(self.repo, old)
        self.assertFalse(old.exists())
        self.assertNotIn(os.fsencode(old), git(self.repo, "worktree", "list", "--porcelain"))
