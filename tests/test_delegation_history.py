"""工单链头与清理回归，仅使用临时 SQLite 和合成工作区。"""
from pathlib import Path
import sqlite3
import tempfile
import unittest

from threadline.config import clear_git_root_cache
from threadline.ledger import BridgeLedger


class DelegationHistoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(clear_git_root_cache)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        (self.workspace / ".git").mkdir()
        self.ledger = BridgeLedger(self.root / "private" / "ledger.db")

    def record(self, path, slug="same", *, workspace=None, **fields):
        return self.ledger.record(
            workspace=workspace or self.workspace,
            source_runtime="codex",
            target_runtime="antigravity",
            kind=fields.pop("kind", "delegate"),
            task="synthetic history",
            response={},
            worktree_path=path,
            task_slug=slug,
            **fields,
        )

    def test_old_head_survives_closed_history_and_empty_paths_do_not_block_latest(self):
        original = self.record("old")
        current = self.record("old", kind="iterate", parent_exchange_id=original["id"], round_index=2)
        for i in range(170):
            self.record(f"closed-{i}", status="discarded")
        empty = self.record("")
        self.assertEqual(self.ledger.list_delegation_heads(self.workspace, limit=None)[0]["id"], current["id"])
        self.assertEqual(
            [row["id"] for row in self.ledger.list_delegation_heads(
                self.workspace, include_closed=True, limit=2, active_first=True,
            )][0],
            current["id"],
        )
        self.assertEqual(len(self.ledger.list_delegation_heads(
            self.workspace, include_closed=True, limit=None,
        )), 171)
        for identifier in (original["id"], current["id"], "SAME", "latest"):
            self.assertEqual(self.ledger.resolve_delegation_head(self.workspace, identifier)["id"], current["id"])
        with self.assertRaisesRegex(ValueError, "未找到本项目组的工单"):
            self.ledger.resolve_delegation_head(self.workspace, empty["id"])

    def test_same_name_and_more_than_forty_active_heads_remain_distinct(self):
        old = self.record("old")
        for i in range(42):
            self.record(f"active-{i}", f"task-{i}")
        newer = self.record("new")
        with self.assertRaisesRegex(ValueError, "44 张活跃隔离施工单"):
            self.ledger.resolve_delegation_head(self.workspace)
        with self.assertRaisesRegex(ValueError, "同名工单"):
            self.ledger.resolve_delegation_head(self.workspace, "same")
        self.assertEqual(len(self.ledger.list_delegation_heads(self.workspace, limit=None)), 44)
        self.assertEqual(self.ledger.resolve_delegation_head(self.workspace, old["id"])["id"], old["id"])
        self.assertEqual(self.ledger.resolve_delegation_head(self.workspace, newer["id"])["id"], newer["id"])
        self.ledger.update_exchange_status(old["id"], "discarded", task_slug="same", project_key=old["project_key"])
        with self.assertRaisesRegex(ValueError, "该工单不可执行"):
            self.ledger.resolve_delegation_head(self.workspace, old["id"])
        self.assertEqual(self.ledger.resolve_delegation_head(self.workspace, "same")["id"], newer["id"])

    def test_retry_closure_undo_and_gc_use_the_current_head(self):
        old = self.record("retry")
        self.record("retry", kind="iterate", round_index=2, status="needs_revision")
        final = self.record("retry", kind="iterate", round_index=3, status="ready")
        bundle = self.root / "synthetic-undo"
        bundle.mkdir()
        (bundle / "manifest.json").write_text("{}")
        # 兼容无路由字段的状态写入。旧轮保持原状态，不能重新成为活跃链头。
        self.ledger.update_exchange_status(final["id"], "applied", undo_bundle_path=str(bundle))
        self.assertEqual(self.ledger.get(old["id"])["status"], "ok")
        self.assertEqual(self.ledger.active_sandbox_paths(), set())
        self.assertEqual(self.ledger.list_delegation_heads(self.workspace), [])
        for i in range(45):
            self.record(f"later-{i}", status="applied", undo_bundle_path=str(self.root / "missing-bundle"))
        for identifier in ("latest", old["id"], "same"):
            self.assertEqual(
                self.ledger.resolve_delegation_head(self.workspace, identifier, target_state="applied")["id"],
                final["id"],
            )
        self.ledger.update_exchange_status(final["id"], "undone", task_slug="same", project_key=final["project_key"])
        self.assertEqual(self.ledger.get(old["id"])["status"], "undone")
        self.assertEqual(self.ledger.active_sandbox_paths(), set())
        with self.assertRaisesRegex(ValueError, "该工单不可执行"):
            self.ledger.resolve_delegation_head(self.workspace, old["id"], target_state="applied")

    def test_linked_projects_separate_identical_paths_and_recheck_record_workspace(self):
        peer = self.root / "linked"
        peer.mkdir()
        nested = self.workspace / "independent-repo"
        nested.mkdir()
        (nested / ".git").mkdir()
        own = self.record("shared")
        linked = self.record("shared", workspace=peer)
        unlinked = self.record("shared", workspace=nested, status="discarded")
        non_delegation = self.record("shared", kind="audit")
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            # 项目键不能代替对原始工作区的授权。
            conn.execute("UPDATE exchanges SET project_key = ? WHERE id = ?", (own["project_key"], unlinked["id"]))
        for denied in (unlinked["id"], linked["id"], non_delegation["id"]):
            with self.assertRaisesRegex(ValueError, "未找到本项目组的工单"):
                self.ledger.resolve_delegation_head(self.workspace, denied)
        self.assertEqual(self.ledger.resolve_delegation_head(self.workspace)["id"], own["id"])
        self.assertEqual(self.ledger.active_sandbox_paths(), {"shared"})
        self.ledger.link_workspaces(self.workspace, [peer])
        with self.assertRaisesRegex(ValueError, "同名工单"):
            self.ledger.resolve_delegation_head(self.workspace, "same")
        self.assertEqual(self.ledger.resolve_delegation_head(self.workspace, own["id"])["id"], own["id"])
        self.assertEqual(self.ledger.resolve_delegation_head(self.workspace, linked["id"])["id"], linked["id"])

    def test_skips_json_for_superseded_and_unselected_rows(self):
        first = self.record("same-path")
        other = self.record("other-path", status="discarded")
        current = self.record("same-path", kind="iterate", round_index=2)
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            conn.executemany("UPDATE exchanges SET response_json = 'broken' WHERE id = ?",
                             [(first["id"],), (other["id"],)])
        self.assertEqual(self.ledger.resolve_delegation_head(self.workspace, first["id"])["id"], current["id"])
        self.assertEqual(self.ledger.resolve_delegation_head(self.workspace)["id"], current["id"])
        self.assertEqual(self.ledger.list_delegation_heads(self.workspace)[0]["id"], current["id"])

    def test_paginated_cards_do_not_load_response_and_counts_are_not_capped(self):
        ids = [self.record(f"path-{i}", f"task-{i}")["id"] for i in range(32)]
        closed = [self.record(f"closed-{i}", status="discarded")["id"] for i in range(16)]
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            conn.execute("UPDATE exchanges SET response_json = 'invalid'")
        count, recent = self.ledger.active_delegation_summary(self.workspace, limit=6)
        self.assertEqual(count, 32)
        self.assertEqual([r["id"] for r in recent], ids[::-1][:6])
        collected = []
        for offset in (0, 20, 40):
            page = self.ledger.list_delegation_heads(
                self.workspace, include_closed=True, active_first=True, limit=20, offset=offset, summary_only=True,
            )
            collected.extend(r["id"] for r in page)
        self.assertEqual(collected, ids[::-1] + closed[::-1])
