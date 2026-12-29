"""文件发布的并发、继承元数据和旧工作树授权回归。"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver, _init_git_repo
from threadline import atomic_publish, file_transaction
from threadline.config import BridgePaths
from threadline.git_truth import apply_worktree_changeset, compute_worktree_changeset, create_isolated_worktree
from threadline.service import BridgeService


class PublishTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="threadline-publish-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        local_env = patch.dict(os.environ, {"HOME": str(self.home), "THREADLINE_HOME": str(self.home),
                                            "TMPDIR": str(self.root)})
        local_env.start()
        self.addCleanup(local_env.stop)
        self.project = self.root / "project"
        self.project.mkdir()
        self.paths = BridgePaths.detect(home=self.home, ledger_dir=self.root / "state")

    def delegate(self, edit):
        driver = _ScriptedSandboxDriver("codex", [edit])
        service = BridgeService(paths=self.paths, codex_driver=driver, host_runtime="antigravity")
        ticket = service.peer_delegate(self.project, "fixture", target_runtime="codex", auto_fix_rounds=0)
        ident = ticket["exchange_id"]
        preview = service.peer_apply(self.project, action="preview", task_slug=ident)
        self.assertTrue(preview["can_apply"])
        return service, ident, preview["review_token"]

    def test_concurrent_create_fails_exclusively_and_rolls_back_earlier_file(self):
        original = self.project / "a.txt"
        original.write_text("owner original")

        def edit(workspace, _options):
            (workspace / "a.txt").write_text("assistant update")
            (workspace / "z.txt").write_text("assistant addition")
            return {}

        service, ident, token = self.delegate(edit)
        real_move = atomic_publish.move_exclusive

        def owner_creates_target(parent, src, dst):
            if dst == "z.txt":
                (self.project / dst).write_text("owner wrote just before publication")
            return real_move(parent, src, dst)

        with patch.object(atomic_publish, "move_exclusive", side_effect=owner_creates_target):
            with self.assertRaisesRegex(ValueError, "文件已变化"):
                service.peer_apply(self.project, action="apply", task_slug=ident, review_token=token)
        self.assertEqual(original.read_text(), "owner original")
        self.assertEqual((self.project / "z.txt").read_text(), "owner wrote just before publication")
        self.assertEqual(service.ledger.get(ident)["status"], "ready")
        self.assertFalse(list(self.project.rglob(".tl-write-*")))

    def test_creation_in_a_renamed_directory_is_never_recorded_as_success(self):
        folder = self.project / "folder"
        folder.mkdir()
        (folder / "sibling").write_text("existing")
        retired = self.project / "retired"

        def edit(workspace, _options):
            (workspace / "folder/new").write_text("new")
            return {}

        service, ident, token = self.delegate(edit)
        real_move = atomic_publish.move_exclusive

        def move_folder(parent, src, dst):
            if dst == "new":
                folder.rename(retired)
                folder.mkdir()
                (folder / "new").write_text("owner")
            return real_move(parent, src, dst)

        with patch.object(atomic_publish, "move_exclusive", side_effect=move_folder):
            with self.assertRaisesRegex(file_transaction.RecoveryRequired, "retired/new"):
                service.peer_apply(self.project, action="apply", task_slug=ident, review_token=token)
        self.assertEqual((folder / "new").read_text(), "owner")
        self.assertEqual((retired / "new").read_text(), "new")
        self.assertEqual(service.ledger.get(ident)["status"], "ready")
        self.assertTrue(service.peer_apply(self.project)["tasks"][0]["recovery_required"])

    @unittest.skipUnless(sys.platform == "darwin", "需要 Darwin 文件 ACL")
    def test_apply_rejects_acl_inherited_by_staged_file(self):
        nested = self.project / "nested"
        nested.mkdir()
        original = nested / "note"
        original.write_text("owner original")

        def edit(workspace, _options):
            (workspace / "nested/note").write_text("assistant update")
            return {}

        service, ident, token = self.delegate(edit)
        subprocess.run(["/bin/chmod", "+a", "everyone allow read,file_inherit", nested],
                       check=True, capture_output=True)
        with self.assertRaisesRegex(ValueError, "ACL"):
            service.peer_apply(self.project, action="apply", task_slug=ident, review_token=token)
        self.assertEqual(original.read_text(), "owner original")
        self.assertEqual(service.ledger.get(ident)["status"], "ready")
        self.assertFalse(list(nested.glob(".tl-write-*")))

    @unittest.skipUnless(sys.platform == "darwin", "需要 Darwin 文件 ACL")
    def test_undo_rejects_acl_inheritance_and_keeps_recovery_available(self):
        nested = self.project / "nested"
        nested.mkdir()
        original = nested / "note"
        original.write_text("owner original")

        def edit(workspace, _options):
            (workspace / "nested/note").write_text("assistant update")
            return {}

        service, ident, token = self.delegate(edit)
        applied = service.peer_apply(self.project, action="apply", task_slug=ident, review_token=token)
        subprocess.run(["/bin/chmod", "+a", "everyone allow read,file_inherit", nested],
                       check=True, capture_output=True)
        with self.assertRaisesRegex(ValueError, "ACL"):
            service.peer_apply(self.project, action="undo", task_slug=ident)
        self.assertEqual(original.read_text(), "assistant update")
        self.assertEqual(service.ledger.get(ident)["status"], "applied")
        self.assertTrue(Path(applied["undo_bundle_path"]).is_dir())
        self.assertFalse(list(nested.glob(".tl-write-*")))
        subprocess.run(["/bin/chmod", "-N", nested], check=True, capture_output=True)
        self.assertTrue(service.peer_apply(self.project, action="undo", task_slug=ident)["undone"])
        self.assertEqual(original.read_text(), "owner original")

    @unittest.skipUnless(sys.platform == "darwin", "需要 Darwin 扩展属性")
    def test_xattr_on_staged_inode_blocks_publication(self):
        original = self.project / "note"
        original.write_text("owner original")

        def edit(workspace, _options):
            (workspace / "note").write_text("assistant update")
            return {}

        service, ident, token = self.delegate(edit)
        real_fchmod = os.fchmod

        def label_staging_file(fd, mode):
            real_fchmod(fd, mode)
            for staged in self.project.glob(".tl-write-*"):
                if staged.stat().st_ino == os.fstat(fd).st_ino:
                    subprocess.run(["/usr/bin/xattr", "-w", "user.threadline-fixture", "unexpected", staged],
                                   check=True, capture_output=True)

        with patch.object(file_transaction.os, "fchmod", side_effect=label_staging_file):
            with self.assertRaisesRegex(ValueError, "xattr"):
                service.peer_apply(self.project, action="apply", task_slug=ident, review_token=token)
        self.assertEqual(original.read_text(), "owner original")
        self.assertEqual(service.ledger.get(ident)["status"], "ready")
        self.assertFalse(list(self.project.glob(".tl-write-*")))

    def test_legacy_rejects_sensitive_targets_even_when_forced(self):
        self.project = self.home
        _init_git_repo(self.project)
        synthetic = self.home / ".ssh" / "sample.txt"
        synthetic.parent.mkdir()
        synthetic.write_text("temporary placeholder")
        subprocess.run(["git", "add", "."], cwd=self.project, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-qm", "synthetic fixture"], cwd=self.project,
                       check=True, capture_output=True)
        box, base = create_isolated_worktree(self.project, self.root / "box", home=self.home)
        (box / ".ssh/sample.txt").write_text("changed synthetic placeholder")
        with self.assertRaisesRegex(ValueError, "敏感路径"):
            apply_worktree_changeset(self.project, box, base_sha=base, backups_dir=self.paths.backups_dir,
                                     exchange_id="ex-fixture", home=self.home, force=True)
        self.assertEqual(synthetic.read_text(), "temporary placeholder")
        self.assertFalse(self.paths.backups_dir.exists())

    def test_legacy_rechecks_reviewed_digest_inside_apply(self):
        _init_git_repo(self.project)
        target = self.project / "service_mod.py"
        original = target.read_bytes()
        box, base = create_isolated_worktree(self.project, self.root / "box", home=self.home)
        modified = box / target.name
        modified.write_bytes(original + b"\n# inspected change\n")
        digest = compute_worktree_changeset(box, base_sha=base)["digest"]
        modified.write_bytes(original + b"\n# different change\n")
        with self.assertRaisesRegex(ValueError, "隔离试改内容已变化"):
            apply_worktree_changeset(self.project, box, base_sha=base, backups_dir=self.paths.backups_dir,
                                     exchange_id="ex-fixture", expected_worktree_digest=digest, home=self.home)
        self.assertEqual(target.read_bytes(), original)
        self.assertFalse(self.paths.backups_dir.exists())
