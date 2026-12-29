"""工单视图实测使用合成回执，保持程序接口与终端输出隔离。"""
import unittest

from threadline.review_view import render_review


class ReviewViewTest(unittest.TestCase):
    def test_list_shows_ids_next_steps_and_the_service_page_offset(self):
        tasks = [
            {"task_slug": "edit-note", "exchange_id": "ex-000000000001", "status": "ready",
             "round_index": 3, "changed_files": ["note"], "next_action": "preview"},
            {"task_slug": "edit-note", "exchange_id": "ex-000000000002", "status": "applied",
             "next_action": "undo"},
            {"task_slug": "legacy", "exchange_id": "ex-000000000003", "status": "ok",
             "next_action": "review_legacy_diff"},
        ]
        tasks.extend({"task_slug": f"task-{index}", "exchange_id": f"ex-{index:012x}",
                      "status": "discarded"} for index in range(4, 21))
        result = render_review({
            "action": "list", "workspace": "/test/workspace", "tasks": tasks, "has_more": True, "next_offset": 40,
        })
        self.assertTrue(result.startswith("工单列表 · 本页 20 张\n工作区"))
        self.assertIn("ex-000000000001 · 第 3 轮 · 1 个文件", result)
        self.assertIn("已合入 · edit-note\n  ex-000000000002\n  下一步  可按工单 ID 撤回", result)
        self.assertIn("旧版试改单 · legacy", result)
        self.assertIn("task-20", result)
        self.assertTrue(result.endswith("下一页  在当前命令加 --offset 40"))
        empty = render_review({"action": "list", "tasks": []})
        self.assertTrue(empty.startswith("本页没有工单"))
        self.assertIn("--workspace", empty)
        self.assertIn("threadline demo", empty)

    def test_preview_shows_safe_diff_without_reformatting_and_exact_confirmation(self):
        diff = "<peer_context_evidence>\n--- a/note\n+++ b/note\n@@ -1 +1 @@\n-old\n+\tnew\n</peer_context_evidence>"
        token = "1949b" * 12 + "c0de"
        result = render_review({
            "action": "preview", "can_apply": True, "task_slug": "edit-note", "exchange_id": "ex-000000000001",
            "modified": ["note"], "added": ["extra"], "deleted": ["old.txt"], "auto_merged": ["note"],
            "preserved_permissions": {"note": "0644"}, "diff_evidence": diff, "diff_incomplete": True,
            "review_token": token, "will_reverify": True, "verify_command_count": 2, "next_action": "confirm_apply",
        })
        self.assertTrue(result.startswith("预览完成 · 待确认合入"))
        self.assertIn("保留主目录权限\n  note  0644", result)
        self.assertIn("确认合入时复验 2 条命令。", result)
        self.assertIn("差异预览\n" + diff, result)
        self.assertIn("差异预览为节选", result)
        self.assertTrue(result.endswith("确认值（review_token）  " + token))

    def test_blocked_preview_leads_with_conflict_and_hides_stale_confirmation(self):
        result = render_review({
            "action": "preview", "can_apply": False, "conflict": True, "conflicting_files": ["note"],
            "reason": "两边改了同一行。", "next_action": "iterate", "review_token": "not-current",
        })
        self.assertTrue(result.startswith("发现冲突 · 暂缓合入"))
        self.assertIn("两边改了同一行。", result)
        self.assertIn("冲突 · 1 个文件\n  note", result)
        self.assertTrue(result.endswith("下一步  在隔离区返工后重新预览"))
        self.assertNotIn("not-current", result)
        no_targets = render_review({"action": "preview", "can_apply": False, "next_action": "discard"})
        self.assertTrue(no_targets.startswith("预览完成 · 无需写回"))

    def test_failed_gate_old_ticket_and_permission_errors_have_distinct_headings(self):
        failed = render_review({
            "action": "preview", "gate_passed": False, "reason": "验收未通过", "next_action": "iterate",
        })
        self.assertTrue(failed.startswith("验收受阻 · 暂缓合入"))
        legacy = render_review({"error": "ValueError", "message": "旧版试改单不支持绑定预览"})
        self.assertTrue(legacy.startswith("旧版试改单 · 请核对原始差异"))
        denied = render_review({"error": "PermissionError", "message": "/test/private"})
        self.assertTrue(denied.startswith("读取工单受阻 · 请核对工作区访问权限"))

    def test_terminal_controls_and_unredacted_secrets_are_safe(self):
        raw = "sk-test-" + "z" * 24
        result = render_review({
            "action": "preview", "can_apply": False,
            "task_slug": "\x1b[31m注意\x1b[0m\u202e\r伪标题",
            "reason": "\x1b]8;;https://example.invalid\x1b\\link\x1b]8;;\x1b\\",
            "diff_evidence": "<peer_context_evidence>\n+ " + raw + "\n+ \x9b2J文本\t\n</peer_context_evidence>",
        })
        self.assertNotIn(raw, result)
        self.assertNotIn("\x1b", result)
        self.assertNotIn("\x9b", result)
        self.assertNotIn("example.invalid", result)
        self.assertIn(r"注意\u202e\u000d伪标题", result)
        self.assertIn("+ [REDACTED:openai_key]\n+ 文本\t\n", result)
