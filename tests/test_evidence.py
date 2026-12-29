"""合成审阅证据校验，以及切片预算的行号边界。"""
from pathlib import Path
import tempfile
import unittest

from threadline.ast_slicer import build_smart_context_slices, slice_single_file_smart
from threadline.evidence import verify_findings_evidence


class FindingsEvidenceTests(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.workspace = Path(box.name).resolve()

    def audit(self, locations, *, reads=(), manifest=(), git_root=None, workspace=None, diff=""):
        return verify_findings_evidence(
            [{"location": loc} for loc in locations],
            run_evidence=list(reads), inlined_manifest=list(manifest),
            workspace=workspace or self.workspace, git_root=git_root, diff_excerpt=diff,
        )

    def test_path_matching_uses_explicit_read_records_and_exact_identity(self):
        actual = self.workspace / "module" / "api.py"
        result = self.audit(
            ["module/api.py", str(actual) + ":12", "api.py:12", "another/api.py:12",
             "module/api.py:13", "module/api.py:11-13", "other.py", "missing.py"],
            reads=[
                {"type": "file_read", "detail": str(actual), "start_line": 11, "end_line": 12},
                {"type": "command_execution", "detail": "cat other.py", "exit_code": 0},
                {"tool": "read_file", "path": "missing.py", "exit_code": 1},
            ],
        )
        self.assertEqual(result["verified_findings"], 2)
        self.assertEqual(result["line_verified_findings"], 1)
        self.assertEqual(result["path_only_findings"], 3)
        self.assertEqual(result["unverified_locations"], [
            "api.py:12", "another/api.py:12", "module/api.py:13",
            "module/api.py:11-13", "other.py", "missing.py",
        ])

    def test_diff_counts_only_visible_new_rows_of_exact_matching_file(self):
        diff = """diff --git a/pkg/actual.txt b/pkg/actual.txt
--- a/pkg/actual.txt
+++ b/pkg/actual.txt
@@ -16,2 +16,3 @@
 unchanged
-removed
+first
+cut off
...[diff 已截断，共 220 字符]..."""
        result = self.audit(
            ["pkg/actual.txt:16-17", "pkg/actual.txt:18", "pkg/actual.txt:19",
             "other/actual.txt:16", "actual.txt:16", "dirty_but_not_sent.py:8"],
            git_root=self.workspace, diff=diff,
        )
        self.assertEqual(result["verified_findings"], 1)
        self.assertEqual(result["path_only_findings"], 2)
        self.assertEqual(result["unverified_findings"], 5)

    def test_diff_paths_follow_git_root_from_nested_workspace(self):
        diff = """diff --git a/child/a.py b/child/a.py
--- a/child/a.py
+++ b/child/a.py
@@ -1 +1 @@
-old
+new
diff --git a/removed.py b/removed.py
--- a/removed.py
+++ /dev/null
@@ -1 +0,0 @@
-deleted"""
        child = self.workspace / "child"
        result = self.audit(
            ["a.py:1", str(self.workspace / "removed.py") + ":1", "child/a.py:1"],
            workspace=child, git_root=self.workspace, diff=diff,
        )
        self.assertEqual(result["verified_findings"], 1)
        self.assertEqual(result["unverified_findings"], 2)

    def test_full_slice_records_real_source_lines(self):
        source = self.workspace / "core.py"
        source.write_text("def calc(x):\n    return x + 2\n", encoding="utf-8")
        _, manifest = build_smart_context_slices(self.workspace, focus_files=[source], home=self.workspace)
        result = self.audit(["core.py:2", "core.py:3"], manifest=manifest)
        self.assertEqual(result["inlined_files"], ["core.py"])
        self.assertEqual(result["line_verified_findings"], 1)
        self.assertEqual(result["unverified_locations"], ["core.py:3"])

    def test_truncated_slice_records_only_complete_rows_within_budget(self):
        source = self.workspace / "long.txt"
        source.write_text("".join(f"content {i:03d} " + "x" * 35 + "\n" for i in range(1, 350)),
                          encoding="utf-8")
        block, info, _ = slice_single_file_smart(source, label="long.txt", max_chars=420)
        self.assertEqual(info["mode"], "ast_smart_slice")
        self.assertLessEqual(len(block), 420)
        [(first, last)] = info["line_ranges"]
        self.assertEqual(first, 1)
        self.assertLess(last, 40)
        self.assertIn(f"{last}: content {last:03d} " + "x" * 35, block)
        self.assertNotIn(f"\n{last + 1}: ", block)
        result = self.audit([f"long.txt:{last}", f"long.txt:{last + 1}"], manifest=[info])
        self.assertEqual(result["line_verified_findings"], 1)
        self.assertEqual(result["unverified_locations"], [f"long.txt:{last + 1}"])

    def test_multiline_redaction_does_not_claim_shifted_source_lines(self):
        source = self.workspace / "fixture.txt"
        source.write_text(
            "first\n-----BEGIN PRIVATE KEY-----\nsynthetic\n-----END PRIVATE KEY-----\nlast\n",
            encoding="utf-8",
        )
        block, item, _ = slice_single_file_smart(source, label="fixture.txt")
        self.assertNotIn("synthetic", block)
        self.assertEqual(item["line_ranges"], [])
        result = self.audit(["fixture.txt:3", "fixture.txt"], manifest=[item])
        self.assertEqual(result["verified_findings"], 1)
        self.assertEqual(result["unverified_locations"], ["fixture.txt:3"])
