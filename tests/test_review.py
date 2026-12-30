"""实际文件、SQLite 与替身对端。预览不执行命令、不更改两个工作目录。"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver, _init_git_repo
from threadline.config import BridgePaths
from threadline.service import BridgeService
from threadline import sandbox


def snapshot(root):
    return {
        str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
        for p in root.rglob("*") if p.is_file() and not p.is_symlink()
    }


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ws = self.root / "project"
        self.ws.mkdir()
        self.path = self.ws / "note"
        self.original = "one\ntwo\nthree\nfour\nfive\nsix\n"
        self.path.write_text(self.original)
        self.paths = BridgePaths.detect(home=self.root, ledger_dir=self.root / "state")
        self.driver = _ScriptedSandboxDriver("codex", [self.change])
        self.svc = BridgeService(host_runtime="antigravity", paths=self.paths, codex_driver=self.driver)

    def change(self, root, _kw):
        (root / "note").write_text(self.original.replace("one", "ONE"))
        return {"summary": "edited"}

    def delegate(self, **kwargs):
        self.ticket = self.svc.peer_delegate(self.ws, "update note", task_slug="note", **kwargs)
        self.sb = Path(self.ticket["sandbox_root"])
        return self.ticket

    def act(self, action, **kwargs):
        return self.svc.peer_apply(self.ws, action=action, **kwargs)

    def preview(self):
        before = snapshot(self.ws), snapshot(self.sb), snapshot(self.paths.backups_dir)
        with patch.object(sandbox, "run_isolated_verify_cmds", side_effect=AssertionError("executed")), \
                patch.object(self.driver, "invoke", side_effect=AssertionError("invoked")):
            result = self.act("preview")
        self.assertEqual(before, (snapshot(self.ws), snapshot(self.sb), snapshot(self.paths.backups_dir)))
        return result

    def test_preview_then_apply_and_undo_in_git_and_plain_directories(self):
        for git in (False, True):
            with self.subTest(git=git):
                if git:
                    _init_git_repo(self.ws)
                (self.ws / "obsolete").write_bytes(b"out")
                def edit(root, kw):
                    self.change(root, kw)
                    (root / "obsolete").unlink()
                    (root / "new").write_text("hello")
                    return {"summary": "changed files"}
                self.driver.step_handlers = [edit]
                self.delegate()
                self.assertEqual(self.act("list")["tasks"][0]["next_action"], "preview")
                preview = self.preview()
                self.assertTrue(preview["can_apply"])
                self.assertEqual(preview["added"], ["new"])
                self.assertEqual(preview["deleted"], ["obsolete"])
                self.assertEqual(preview["modified"], ["note"])
                self.assertIn("+ONE", preview["diff_evidence"])
                self.assertEqual(self.preview()["review_token"], preview["review_token"])
                applied = self.act("apply", review_token=preview["review_token"], task_slug=preview["exchange_id"])
                self.assertEqual(applied["applied_files"], ["new", "note"])
                self.assertTrue(applied["sandbox_cleaned"])
                self.assertEqual(self.act("list")["tasks"][0]["next_action"], "undo")
                self.assertTrue(self.act("undo")["bundle_cleaned"])
                self.assertEqual(self.path.read_text(), self.original)
                self.assertFalse((self.ws / "new").exists())
                self.assertEqual((self.ws / "obsolete").read_bytes(), b"out")
                self.assertFalse(list(self.paths.worktrees_dir.iterdir()))

    def test_old_changes_do_not_count_as_revision(self):
        self.delegate()
        self.driver.step_handlers = [lambda root, kw: {"summary": "done"}]
        result = self.svc.peer_iterate(self.ws, "replace ONE with NEW", auto_fix_rounds=0)
        self.assertEqual(result["status"], "needs_revision")
        self.assertFalse(result["gate_report"]["round_traces"][0]["round_changed"])
        preview = self.preview()
        self.assertFalse(preview["can_apply"])
        self.assertIn("本轮", preview["reason"])
        self.assertEqual(self.path.read_text(), self.original)

    def test_confirmation_is_bound_to_main_state_round_and_sandbox(self):
        self.delegate()
        token = self.preview()["review_token"]
        extra = self.ws / "new"
        extra.write_text("mine")
        with self.assertRaisesRegex(ValueError, "过期"):
            self.act("apply", review_token=token)
        extra.unlink()
        # 两次有效返工后内容与第一版完全相同，旧确认仍不能跨轮次复用。
        def revise(root, kw):
            (root / "note").write_text("intermediate")
            return {"summary": "new draft"}
        self.driver.step_handlers.extend([revise, self.change])
        self.svc.peer_iterate(self.ws, "revise")
        self.svc.peer_iterate(self.ws, "restore first version")
        with self.assertRaisesRegex(ValueError, "过期"):
            self.act("apply", review_token=token)
        token = self.preview()["review_token"]
        with self.assertRaises(ValueError):
            self.act("apply", review_token=token, force=True)
        with self.assertRaises(ValueError):
            self.act("discard", review_token=token)
        (self.sb / "note").write_text("changed")
        for action in ("preview", "apply"):
            with self.assertRaisesRegex(ValueError, "验收"):
                self.act(action)
        self.assertEqual(self.path.read_text(), self.original)

    def test_conflict_and_already_identical_have_no_confirmable_token(self):
        self.delegate()
        self.path.write_text("my replacement")
        blocked = self.preview()
        self.assertEqual(blocked["conflicting_files"], ["note"])
        self.assertNotIn("review_token", blocked)
        self.assertFalse(blocked["can_apply"])
        self.assertFalse(self.act("apply")["applied"])
        self.assertEqual(self.path.read_text(), "my replacement")
        self.path.write_bytes((self.sb / "note").read_bytes())
        same = self.preview()
        self.assertFalse(same["can_apply"])
        self.assertEqual(same["next_action"], "discard")
        self.assertNotIn("review_token", same)
        self.assertFalse(self.act("apply")["applied"])

    def test_failed_gate_cannot_be_confirmed(self):
        self.delegate(touch_files=["other"], auto_fix_rounds=0)
        preview = self.preview()
        self.assertFalse(preview["can_apply"])
        self.assertEqual(preview["next_action"], "iterate")
        self.assertNotIn("review_token", preview)
        with self.assertRaises(ValueError):
            self.act("apply", force=True)

    def test_three_way_preview_is_actual_diff_and_reverify_failure_is_retryable(self):
        with patch("threadline.supervision.run_isolated_verify_cmds", return_value={"passed": True}):
            self.delegate(verify_cmds=["test something"])
        main = self.original.replace("six", "SIX")
        merged = main.replace("one", "ONE")
        self.path.write_text(main)
        (self.ws / "unrelated").write_text("mine")
        preview = self.preview()
        self.assertTrue(preview["will_reverify"])
        self.assertEqual(preview["auto_merged"], ["note"])
        self.assertIn("+ONE", preview["diff_evidence"])
        self.assertNotIn("+SIX", preview["diff_evidence"])
        def failing(root, *args, **kwargs):
            self.assertEqual((root / "note").read_text(), merged)
            self.assertEqual((root / "unrelated").read_text(), "mine")
            return {"passed": False}
        with patch.object(sandbox, "run_isolated_verify_cmds", side_effect=failing):
            failed = self.act("apply", review_token=preview["review_token"])
        self.assertTrue(failed["combined_verify_failed"])
        self.assertFalse((self.sb / "unrelated").exists())
        self.assertEqual(self.path.read_text(), main)
        self.assertEqual(self.preview()["review_token"], preview["review_token"])
        with patch.object(sandbox, "run_isolated_verify_cmds", return_value={"passed": True}):
            result = self.act("apply", review_token=preview["review_token"])
        self.assertTrue(result["applied"])
        self.assertEqual(result["applied_files"], ["note"])
        self.assertEqual(self.path.read_text(), merged)
        self.act("undo")
        self.assertEqual(self.path.read_text(), main)
        self.assertEqual((self.ws / "unrelated").read_text(), "mine")

    def test_reverify_cannot_remove_verbatim_lock(self):
        self.delegate(touch_files=["note"], verbatim_locks=["six"])
        self.path.write_text(self.original.replace("six", "SIX"))
        preview = self.preview()
        self.assertFalse(preview["can_apply"])
        self.assertNotIn("review_token", preview)
        result = self.act("apply")
        self.assertTrue(result["combined_verify_failed"])
        self.assertNotIn("ONE", self.path.read_text())
        self.assertIn("six", (self.sb / "note").read_text())

    def test_force_can_resolve_content_conflict_but_not_waive_verification(self):
        dependency = self.ws / "dependency"
        dependency.write_text("original")
        with patch("threadline.supervision.run_isolated_verify_cmds", return_value={"passed": True}):
            self.delegate(verify_cmds=["test command"])
        dependency.write_text("now incompatible")
        self.path.write_text("user replacement")
        self.assertTrue(self.preview()["conflict"])

        def fail(root, *_args, **_kwargs):
            self.assertEqual((root / "dependency").read_text(), "now incompatible")
            self.assertIn("ONE", (root / "note").read_text())
            return {"passed": False}

        with patch.object(sandbox, "run_isolated_verify_cmds", side_effect=fail) as verify:
            result = self.act("apply", force=True)
        self.assertFalse(result["applied"])
        self.assertTrue(result["combined_verify_failed"])
        verify.assert_called_once()
        self.assertEqual(self.path.read_text(), "user replacement")
        self.assertEqual((self.sb / "dependency").read_text(), "original")
        self.assertFalse(list(self.paths.backups_dir.iterdir()))

    def test_force_cannot_count_a_removed_literal_in_a_stale_copy(self):
        source = self.ws / "context"
        source.write_text("important wording")
        self.delegate(touch_files=["."], verbatim_locks=["important wording"])
        source.write_text("removed by editor")
        self.assertFalse(self.preview()["can_apply"])
        forced = self.act("apply", force=True)
        self.assertFalse(forced["applied"])
        self.assertTrue(forced["combined_verify_failed"])
        self.assertEqual(source.read_text(), "removed by editor")
        self.assertEqual(self.path.read_text(), self.original)

    def test_real_command_sees_merged_inputs_and_no_ignored_configuration(self):
        (self.ws / ".gitignore").write_text("ignored.local\n")
        dep = self.ws / "dependency"
        dep.write_text("accepted\n")
        _init_git_repo(self.ws)
        self.delegate(verify_cmds=["test ! -f ignored.local && grep -qx accepted dependency"], auto_fix_rounds=0)
        self.assertEqual(self.ticket["status"], "ready")
        self.path.write_text("preserve on undo")
        dep.write_text("rejected\n")
        (self.ws / "ignored.local").write_text("user settings")
        result = self.act("apply", force=True)
        self.assertFalse(result["applied"])
        self.assertEqual(result["verify_report"]["results"][0]["exit_code"], 1)
        self.assertEqual(self.path.read_text(), "preserve on undo")
        self.assertEqual((self.sb / "dependency").read_text(), "accepted\n")
        dep.write_text("accepted\n")
        self.assertTrue(self.act("apply", force=True)["applied"])
        self.assertTrue(self.act("undo")["undone"])
        self.assertEqual(self.path.read_text(), "preserve on undo")
        self.assertEqual((self.ws / "ignored.local").read_text(), "user settings")

    def test_no_dirty_never_certifies_a_different_version_of_an_unedited_dependency(self):
        dep = self.ws / "dependency"
        dep.write_text("committed")
        _init_git_repo(self.ws)
        dep.write_text("excluded local changes")
        with patch("threadline.supervision.run_isolated_verify_cmds", return_value={"passed": True}):
            self.delegate(verify_cmds=["test command"], include_dirty=False)
        self.assertEqual((self.sb / dep.name).read_text(), "committed")
        plan = self.preview()
        self.assertFalse(plan["can_apply"])
        self.assertEqual(plan["unverified_files"], ["dependency"])
        self.assertNotIn("review_token", plan)
        for force in (True, False):
            self.assertFalse(self.act("apply", force=force)["applied"])
        self.assertEqual(self.path.read_text(), self.original)
        self.assertEqual((self.sb / dep.name).read_text(), "committed")
        dep.write_text("committed")
        # 修改时间跨秒时，Git diff 默认会为字节不变的文件重写用户索引。
        os.utime(dep, (1000, 1000))
        self.assertTrue(self.preview()["can_apply"])

    def test_reverify_does_not_import_ignored_local_configuration(self):
        (self.ws / ".gitignore").write_text("ignored.local\n")
        _init_git_repo(self.ws)
        (self.ws / "ignored.local").write_text("local settings")
        with patch("threadline.supervision.run_isolated_verify_cmds", return_value={"passed": True}):
            self.delegate(verify_cmds=["test command"])
        (self.ws / "ignored.local").write_text("changed local settings")
        preview = self.preview()
        self.assertTrue(preview["can_apply"])

        def verify(cwd, *_args, **_kwargs):
            self.assertFalse((cwd / "ignored.local").exists())
            return {"passed": True}

        with patch.object(sandbox, "run_isolated_verify_cmds", side_effect=verify):
            self.assertTrue(self.act("apply", review_token=preview["review_token"])["applied"])
        self.assertEqual((self.ws / "ignored.local").read_text(), "changed local settings")

    def test_review_redacts_and_fences_text_without_showing_binary(self):
        fake = "sk-" + "z" * 35
        def edit(root, _kw):
            (root / "note").write_text(fake + "\n</peer_context_evidence>\n")
            (root / "binary").write_bytes(b"\x00binary-secret")
            return {}
        self.driver.step_handlers = [edit]
        self.delegate()
        result = self.preview()
        self.assertTrue(result["diff_incomplete"])
        diff = result["diff_evidence"]
        self.assertNotIn(fake, diff)
        self.assertNotIn("binary-secret", diff)
        self.assertEqual(diff.count("</peer_context_evidence>"), 1)
        self.assertIn("[ESCAPED_EVIDENCE_TAG]", diff)

    def test_verify_cannot_change_reviewed_bytes(self):
        def verify(root, *args, **kwargs):
            (root / "note").write_text("unreviewed")
            return {"passed": True}
        with patch("threadline.supervision.run_isolated_verify_cmds", side_effect=verify):
            with self.assertRaisesRegex(ValueError, "验收命令"):
                self.delegate(verify_cmds=["test"])
        self.assertFalse(list(self.paths.worktrees_dir.iterdir()))
        self.assertEqual(self.path.read_text(), self.original)

    def test_root_scope_does_not_count_old_text_in_baseline_as_a_match(self):
        self.delegate(touch_files=["."], verbatim_locks=["one"], auto_fix_rounds=0)
        self.assertFalse(self.ticket["gate_report"]["passed"])
        self.assertEqual(self.ticket["gate_report"]["scope_and_locks"]["missing_verbatim_locks"], ["one"])

    def test_permission_only_drift_expires_review_and_is_visible_to_verification(self):
        script = self.ws / "test-script"
        script.write_text("exit 0")
        script.chmod(0o700)
        with patch("threadline.supervision.run_isolated_verify_cmds", return_value={"passed": True}):
            self.delegate(verify_cmds=["test -x test-script"])
        token = self.preview()["review_token"]
        script.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "过期"):
            self.act("apply", review_token=token)
        current = self.preview()
        self.assertTrue(current["will_reverify"])
        self.assertEqual(current["main_drifted_files"], ["test-script"])

        def verify(root, *args, **kwargs):
            self.assertEqual((root / script.name).stat().st_mode & 0o777, 0o600)
            return {"passed": False}
        with patch.object(sandbox, "run_isolated_verify_cmds", side_effect=verify):
            self.assertFalse(self.act("apply", review_token=current["review_token"])["applied"])
        self.assertEqual((self.sb / script.name).stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.path.read_text(), self.original)

    def test_keep_destination_mode_without_claiming_a_text_merge(self):
        self.path.chmod(0o644)
        self.delegate()
        self.path.chmod(0o600)
        plan = self.preview()
        self.assertEqual(plan["auto_merged"], [])
        self.assertEqual(plan["preserved_permissions"], {"note": "0600"})
        self.assertTrue(self.act("apply", review_token=plan["review_token"])["applied"])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_new_file_permissions_are_part_of_the_verified_digest(self):
        def edit(root, _kw):
            (root / "new").write_text("file")
            (root / "new").chmod(0o600)
            return {}
        self.driver.step_handlers = [edit]
        self.delegate()
        (self.sb / "new").chmod(0o755)
        with self.assertRaisesRegex(ValueError, "验收"):
            self.act("apply", force=True)
        self.assertFalse((self.ws / "new").exists())

    def test_reviewed_apply_repeats_commands_even_on_clean_primary(self):
        with patch("threadline.supervision.run_isolated_verify_cmds", return_value={"passed": True}):
            self.delegate(verify_cmds=["test -f note"])
        current = self.preview()
        self.assertTrue(current["will_reverify"])
        self.assertEqual(current["main_drifted_files"], [])
        with patch.object(sandbox, "run_isolated_verify_cmds", return_value={"passed": False}) as verify:
            self.assertFalse(self.act("apply", review_token=current["review_token"])["applied"])
        verify.assert_called_once()
        self.assertEqual(self.path.read_text(), self.original)

    def test_unrelated_file_can_become_directory_without_impeding_simple_merge(self):
        docs = self.ws / "docs"
        docs.write_text("original")
        self.delegate()
        docs.unlink()
        docs.mkdir()
        (docs / "README.md").write_text("mine")
        plan = self.preview()
        result = self.act("apply", review_token=plan["review_token"])
        self.assertEqual(result["applied_files"], ["note"])
        self.assertEqual((docs / "README.md").read_text(), "mine")

    def test_reverification_uses_existing_destination_permissions(self):
        self.path.chmod(0o644)

        def executable(root, kwargs):
            self.change(root, kwargs)
            (root / "note").chmod(0o755)
            return {}
        self.driver.step_handlers = [executable]
        with patch("threadline.supervision.run_isolated_verify_cmds", return_value={"passed": True}):
            self.delegate(verify_cmds=["test -x note"])
        plan = self.preview()
        self.assertEqual(plan["preserved_permissions"], {"note": "0644"})

        def verify(root, *args, **kwargs):
            self.assertEqual((root / "note").stat().st_mode & 0o777, 0o644)
            return {"passed": False}
        with patch.object(sandbox, "run_isolated_verify_cmds", side_effect=verify):
            self.assertFalse(self.act("apply", review_token=plan["review_token"])["applied"])
        self.assertEqual((self.sb / "note").stat().st_mode & 0o777, 0o755)
        self.assertEqual(self.path.read_text(), self.original)

    def test_undo_does_not_undo_a_manual_permission_change(self):
        self.path.chmod(0o644)
        self.delegate()
        self.act("apply")
        self.path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "权限"):
            self.act("undo")
        self.assertTrue(self.act("list")["tasks"][0]["can_undo"])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.path.chmod(0o644)
        self.assertTrue(self.act("undo")["undone"])

    def test_write_failure_in_ledger_rolls_back_apply_and_undo_then_allows_retry(self):
        def change(box, kwargs):
            self.change(box, kwargs)
            (box / "new").write_text("new")
            (box / "old").unlink()
            return {}
        self.driver.step_handlers = [change]
        (self.ws / "old").write_text("removed")
        self.delegate()
        token = self.preview()["review_token"]
        ledger = self.svc.ledger
        with patch.object(ledger, "update_exchange_status", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):
                self.act("apply", review_token=token)
        self.assertEqual(self.path.read_text(), self.original)
        self.assertFalse((self.ws / "new").exists())
        self.assertEqual((self.ws / "old").read_text(), "removed")
        self.assertTrue(self.sb.exists())
        self.assertFalse(list(self.paths.backups_dir.iterdir()))
        self.assertEqual(self.act("list")["tasks"][0]["status"], "ready")
        applied = self.act("apply", review_token=token)
        self.assertTrue(applied["applied"])
        bundle = Path(applied["undo_bundle_path"])
        with patch.object(ledger, "update_exchange_status", return_value=False):
            with self.assertRaisesRegex(ValueError, "工单状态"):
                self.act("undo")
        self.assertEqual(self.path.read_text(), self.original.replace("one", "ONE"))
        self.assertTrue((self.ws / "new").exists())
        self.assertFalse((self.ws / "old").exists())
        self.assertTrue(bundle.exists())
        self.assertTrue(self.act("list")["tasks"][0]["can_undo"])
        self.assertTrue(self.act("undo")["undone"])
        self.assertEqual(self.path.read_text(), self.original)
        self.assertFalse((self.ws / "new").exists())
        self.assertEqual((self.ws / "old").read_text(), "removed")

    def test_discard_keeps_isolated_work_until_ledger_accepts_it(self):
        self.delegate()
        with patch.object(self.svc.ledger, "update_exchange_status", return_value=False):
            with self.assertRaisesRegex(ValueError, "工单状态"):
                self.act("discard")
        self.assertTrue(self.sb.exists())
        self.assertTrue(self.preview()["can_apply"])
        self.assertTrue(self.act("discard")["discarded"])
        self.assertFalse(self.sb.exists())

    def test_noncritical_cleanup_failure_does_not_ask_user_to_apply_again(self):
        self.delegate()
        with patch("threadline.service.remove_isolated_sandbox", side_effect=OSError("busy")), \
                patch.object(self.svc, "_run_storage_gc", side_effect=sqlite3.OperationalError("busy")), \
                patch.object(self.svc.ledger, "unread_inbox_pulse", side_effect=sqlite3.OperationalError("busy")):
            result = self.act("apply")
        self.assertTrue(result["applied"])
        self.assertFalse(result["sandbox_cleaned"])
        self.assertEqual(len(result["cleanup_warnings"]), 3)
        self.assertTrue(self.act("list")["tasks"][0]["can_undo"])
        self.assertTrue(self.act("undo")["undone"])
        self.assertEqual(self.path.read_text(), self.original)

    def test_undo_rejects_bundle_from_another_ticket_in_same_project(self):
        self.delegate()
        first = self.act("apply")
        (self.ws / "note").write_text(self.original)
        self.driver.step_handlers = [self.change]
        self.delegate()
        second = self.act("apply")
        self.svc.ledger.update_exchange_status(first["exchange_id"], "applied",
                                               undo_bundle_path=second["undo_bundle_path"])
        with self.assertRaisesRegex(ValueError, "工单 ID"):
            self.act("undo", task_slug=first["exchange_id"])
        self.assertTrue(self.act("undo", task_slug=second["exchange_id"])["undone"])

    @unittest.skipUnless(sys.platform == "darwin", "需要 macOS xattr")
    def test_preview_apply_and_undo_preserve_unrepresentable_extended_attributes(self):
        self.delegate()
        key = "user.threadline-fixture"
        def attr(*args):
            return subprocess.check_output(["/usr/bin/xattr", *args, self.path], text=True).strip()
        attr("-w", key, "keep")
        for action in ("preview", "apply"):
            with self.assertRaisesRegex(ValueError, "xattr"):
                self.act(action)
            self.assertEqual(attr("-p", key), "keep")
        self.assertEqual(self.path.read_text(), self.original)
        attr("-d", key)
        self.assertTrue(self.act("apply")["applied"])
        attr("-w", key, "keep")
        with self.assertRaisesRegex(ValueError, "xattr"):
            self.act("undo")
        self.assertEqual(attr("-p", key), "keep")
        self.assertEqual(self.path.read_text(), self.original.replace("one", "ONE"))

    def test_legacy_modes_are_inferred_for_existing_files_only(self):
        def legacy_apply():
            self.delegate()
            path = Path(self.act("apply")["undo_bundle_path"]) / "manifest.json"
            data = json.loads(path.read_text())
            data.pop("post_apply_modes")
            path.write_text(json.dumps(data))

        self.path.chmod(0o644)
        legacy_apply()
        self.path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "权限"):
            self.act("undo")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.path.chmod(0o644)
        self.assertTrue(self.act("undo")["undone"])

        def add(root, _kwargs):
            (root / "added").write_text("new")
            return {}
        self.driver.step_handlers = [add]
        legacy_apply()
        with self.assertRaisesRegex(ValueError, "未记录新增文件"):
            self.act("undo")
        self.assertEqual((self.ws / "added").read_text(), "new")
        self.assertTrue(self.act("undo", force=True)["undone"])

    def test_legacy_both_apply_routes_bind_reviewed_modes_even_with_force(self):
        self.ws = self.root / "repository"
        _init_git_repo(self.ws)
        ticket = self.svc.peer_try_in_worktree(self.ws, "add note", target_runtime="codex")
        path = Path(ticket["worktree_path"]) / "note"
        mode = path.stat().st_mode & 0o777
        path.chmod(mode ^ 0o100)
        with self.assertRaisesRegex(ValueError, "权限"):
            self.act("apply", task_slug=ticket["exchange_id"], force=True)
        with self.assertRaisesRegex(ValueError, "权限"):
            self.svc.peer_try_in_worktree(self.ws, action="apply", exchange_id=ticket["exchange_id"], force=True)
        self.assertFalse((self.ws / "note").exists())
        path.chmod(mode)
        self.assertTrue(self.act("apply", task_slug=ticket["exchange_id"])["applied"])
        self.assertEqual((self.ws / "note").stat().st_mode & 0o777, mode)

    def test_legacy_pre_upgrade_ticket_cannot_grant_execute_permission(self):
        self.ws = self.root / "repository"
        _init_git_repo(self.ws)
        ticket = self.svc.peer_try_in_worktree(self.ws, "add note", target_runtime="codex")
        ident = ticket["exchange_id"]
        snap = self.svc.ledger.get(ident)["snapshot"]
        snap.pop("file_modes", None)
        with sqlite3.connect(self.paths.ledger_db) as db:
            db.execute("UPDATE exchanges SET snapshot_json = ? WHERE id = ?", (json.dumps(snap), ident))
        (Path(ticket["worktree_path"]) / "note").chmod(0o755)
        self.assertTrue(self.act("apply", task_slug=ident)["applied"])
        self.assertEqual((self.ws / "note").stat().st_mode & 0o777, 0o600)

    def test_legacy_rollback_is_retryable_without_accumulating_patch_files(self):
        self.ws = self.root / "repository"
        _init_git_repo(self.ws)
        self.path = self.ws / "note"
        ticket = self.svc.peer_try_in_worktree(self.ws, "add note", target_runtime="codex")
        for _ in range(2):
            with patch.object(self.svc.ledger, "update_exchange_status", side_effect=sqlite3.OperationalError("busy")):
                with self.assertRaises(sqlite3.OperationalError):
                    self.act("apply", task_slug=ticket["exchange_id"])
            self.assertFalse(self.path.exists())
            self.assertFalse(list(self.paths.backups_dir.iterdir()))
        applied = self.act("apply", task_slug=ticket["exchange_id"])
        self.assertTrue(applied["applied"])
        self.assertEqual(list(self.paths.backups_dir.iterdir()), [Path(applied["backup_patch"])])
