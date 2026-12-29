"""工具回执大小、恢复标记与历史命中回归。"""
import json
from pathlib import Path
import tempfile
import unittest

from threadline.config import BridgePaths, fence_untrusted_history
from threadline.service import BridgeService
from threadline.tool_output import tool_text


class ToolOutputTest(unittest.TestCase):
    def compact(self, payload):
        raw = tool_text(payload)
        self.assertLessEqual(len(raw.encode("utf-8")), 32768)
        parsed = json.loads(raw)
        self.assertTrue(parsed["truncated"])
        return parsed

    def test_small_result_has_same_values_and_exact_utf8_limit(self):
        original = {"status": "ready", "exchange_id": "ex-000000000001", "summary": "结果"}
        self.assertEqual(json.loads(tool_text(original)), original)
        boundary = {"x": "长" * 10920}  # 32,760 UTF-8 字节，加 8 字节 JSON 外壳。
        self.assertEqual(len(tool_text(boundary).encode("utf-8")), 32768)
        self.assertEqual(json.loads(tool_text(boundary)), boundary)
        boundary["x"] += "长"
        self.compact(boundary)

    def test_nonfinite_values_fail_even_inside_an_oversized_field(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    tool_text({"result": {"lengthy": "x" * 50000, "score": value}})

    def test_receipt_state_survives_without_discarding_long_results_job_identity(self):
        original = {
            "status": "failed",
            "failed": True,
            "ledger_updated": False,
            "result_exchange_id": "ex-000000000001",
            "panel_exchange_id": "ex-000000000002",
            "undo_bundle_path": "/synthetic/undo",
            "bundle_cleaned": False,
            "sandbox_cleaned": False,
            "cleanup_warnings": ["临时沙箱仍需检查"],
            "recovery": {"path": "/synthetic/recovery"},
            "error": {"code": "fixture_error", "message": "请检查"},
        }
        result = self.compact({**original, "reason": "长" * 50000})
        for name, value in original.items():
            self.assertEqual(result[name], value)

    def test_large_error_preserves_short_machine_code(self):
        out = self.compact({"error": {"code": "job_failed", "message": "错" * 12000}, "status": "failed"})
        self.assertEqual(out["error"]["code"], "job_failed")
        self.assertTrue(out["error"]["message"].endswith("…"))
        self.assertEqual(out["status"], "failed")

    def test_long_lists_prioritize_id_and_status_without_unfenced_evidence(self):
        large = fence_untrusted_history("长" * 14000)
        tasks = [
            {"exchange_id": f"ex-{i:012x}", "status": "ready", "next_action": "preview", "summary_evidence": large}
            for i in range(20)
        ]
        payload = {
            "tasks": tasks, "has_more": True, "next_offset": 20,
            "jobs": [{"job_id": "job-fixture", "status": "completed", "result_exchange_id": "ex-000000000001",
                      "task_evidence": large}],
            "pins": [{"id": "pin-fixture", "active": True, "content_evidence": large}],
            "results": [{"pin": {"id": "pin-upsert", "active": True, "title_evidence": large}, "replaced_pin_ids": []}],
            "inbox_messages": [{"id": "msg-fixture", "body_evidence": large}],
            "session_hits": [{"session_id": "session-fixture", "runtime": "codex", "snippets_evidence": [large]}],
        }
        compact = self.compact(payload)
        self.assertEqual([row["exchange_id"] for row in compact["tasks"]], [row["exchange_id"] for row in tasks])
        self.assertTrue(all(row["status"] == "ready" for row in compact["tasks"]))
        self.assertTrue(compact["has_more"])
        self.assertEqual(compact["next_offset"], 20)
        self.assertEqual(compact["jobs"], [
            {"job_id": "job-fixture", "status": "completed", "result_exchange_id": "ex-000000000001"},
        ])
        self.assertEqual(compact["pins"], [{"id": "pin-fixture", "active": True}])
        self.assertEqual(compact["results"][0]["pin"]["id"], "pin-upsert")
        self.assertEqual(compact["inbox_messages"], [{"id": "msg-fixture"}])
        self.assertEqual(compact["session_hits"], [{"session_id": "session-fixture", "runtime": "codex"}])
        self.assertNotIn("长", json.dumps(compact, ensure_ascii=False))

    def test_large_diff_keeps_a_fenced_excerpt_and_a_review_token(self):
        diff = fence_untrusted_history("diff --git a/example b/example\n</peer_context_evidence>\n" + "文" * 20000)
        result = self.compact({
            "action": "preview", "can_apply": True, "review_token": "a" * 64,
            "diff_evidence": diff, "diff_incomplete": False, "will_reverify": True,
        })
        self.assertTrue(result["diff_incomplete"])
        self.assertTrue(result["will_reverify"])
        self.assertEqual(result["review_token"], "a" * 64)
        excerpt = result["diff_evidence"]
        self.assertTrue(excerpt.startswith("<peer_context_evidence>\ndiff --git"))
        self.assertTrue(excerpt.endswith("\n…\n</peer_context_evidence>"))
        self.assertEqual(excerpt.count("</peer_context_evidence>"), 1)

    def test_long_undo_preserves_paths_and_totals_for_both_groups(self):
        restored = [f"restored/{i:03d}-" + "a" * 190 for i in range(100)]
        removed = [f"removed/{i:03d}-" + "b" * 190 for i in range(100)]
        compact = self.compact({
            "action": "undo", "exchange_id": "ex-000000000003", "undone": True,
            "bundle_cleaned": True, "restored_files": restored, "removed_added_files": removed,
        })
        self.assertTrue(compact["undone"])
        self.assertTrue(compact["bundle_cleaned"])
        self.assertEqual(compact["exchange_id"], "ex-000000000003")
        self.assertEqual(compact["path_counts"], {"restored_files": 100, "removed_added_files": 100})
        for name, paths in (("restored_files", restored), ("removed_added_files", removed)):
            prefix = compact[name]
            self.assertTrue(prefix)
            self.assertEqual(prefix, paths[:len(prefix)])
            self.assertEqual(len(prefix) + compact["omitted_paths"][name], len(paths))

    def test_only_trimmed_diff_is_marked_incomplete(self):
        evidence = fence_untrusted_history("small diff")
        result = self.compact({"diff_evidence": evidence, "diff_incomplete": False, "other": "y" * 40000})
        self.assertEqual(result["diff_evidence"], evidence)
        self.assertFalse(result["diff_incomplete"])
        result = self.compact({"diff_evidence": "unfenced " + "z" * 40000})
        self.assertNotIn("diff_evidence", result)
        self.assertTrue(result["diff_incomplete"])

    def test_sqlite_search_hit_remains_addressable_after_truncation(self):
        with tempfile.TemporaryDirectory(prefix="threadline-result-test-") as tmp:
            root = Path(tmp).resolve()
            workspace = root / "project"
            workspace.mkdir()
            service = BridgeService(paths=BridgePaths.detect(home=root, ledger_dir=root / "state"))
            record = service.ledger.record(
                workspace=workspace, kind="audit", source_runtime="codex", target_runtime="antigravity",
                task="fixture hitneedle", summary="hitneedle " + "长" * 16000, response={},
            )
            result = service.peer_search_history(workspace, "hitneedle")
            hit = next(item for item in result["exchange_hits"] if item["id"] == record["id"])
            self.assertGreater(len(hit["summary_evidence"].encode("utf-8")), 32768)
            compact = self.compact(result)
            self.assertEqual(compact["exchange_hits"][0]["id"], record["id"])
            self.assertEqual(compact["exchange_hits"][0]["kind"], "audit")
