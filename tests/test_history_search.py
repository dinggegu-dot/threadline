"""用同一组字面查询核对账本、置顶与仿真会话库。"""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_readers import _build_fake_codex_dbs
from threadline.config import BridgePaths
from threadline.ledger import BridgeLedger
from threadline.mcp_server import McpSession
from threadline.tool_output import sync_text
from threadline.service import BridgeService


class HistorySearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.ws = self.home / "project"
        self.other = self.home / "other"
        self.ws.mkdir()
        self.other.mkdir()
        self.paths = BridgePaths.detect(home=self.home, ledger_dir=self.home / "state")
        self.svc = BridgeService(paths=self.paths)
        self.ledger = self.svc.ledger

    def record(self, task, *, workspace=None, **kw):
        return self.ledger.record(
            workspace=workspace or self.ws, kind="audit", task=task, source_runtime="codex",
            target_runtime="antigravity", summary=kw.pop("summary", ""), response=kw.pop("response", {}), **kw,
        )

    def search(self, query, **kw):
        return self.svc.peer_search_history(self.ws, query, runtime="codex", **kw)

    def test_latest_filters_before_limiting(self):
        target = self.record("main task")
        for _ in range(21):
            self.record("separate project", workspace=self.other)
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            conn.execute("UPDATE exchanges SET project_key = ?", (target["project_key"],))
        self.assertEqual(self.ledger.latest_replyable_exchange(self.ws)["id"], target["id"])
        self.assertEqual(self.ledger.recent_for_workspace(self.ws, limit=0), [])

    def sync(self, **kwargs):
        result = McpSession(self.svc)._call_tool({
            "name": "peer_sync_context", "arguments": {"workspace": str(self.ws), **kwargs},
        })
        self.assertFalse(result["isError"])
        text = result["content"][0]["text"]
        self.assertLessEqual(len(text.encode()), 32768)
        return json.loads(text)

    def post(self, body):
        return self.ledger.post_message(self.ws, from_runtime="codex", to_runtime="antigravity",
                                        subject="handoff", body=body)["id"]

    def test_only_complete_messages_are_read_and_pulse_counts_all(self):
        ids = {self.post("甲" * 1000 + str(i) + "END") for i in range(12)}
        self.ledger.post_message(self.other, from_runtime="codex", to_runtime="antigravity",
                                 subject="private", body="other")
        self.sync(mark_inbox_read=False)
        while ids:
            pulse = self.ledger.unread_inbox_pulse(self.ws, "antigravity")
            self.assertEqual(pulse["unread_count"], len(ids))
            messages = self.sync()["inbox_messages"]
            self.assertTrue(messages)
            for row in messages:
                self.assertIn("END", row["body_evidence"])
                ids.remove(row["id"])
        self.assertFalse(self.ledger.unread_inbox_pulse(self.ws, "antigravity"))

    def test_new_arrival_during_render_stays_unread(self):
        old = self.post("old")

        def render(payload):
            self.post("new")
            return sync_text(payload)

        with patch("threadline.mcp_server.sync_text", side_effect=render):
            self.assertEqual(self.sync()["inbox_messages"][0]["id"], old)
        rows = self.sync()["inbox_messages"]
        self.assertEqual(len(rows), 1)
        self.assertIn("new", rows[0]["body_evidence"])

    def test_oversized_message_stays_available_to_unbounded_sync(self):
        small = self.post("small")
        large = self.post("甲" * 12000 + "END")
        data = self.sync()
        self.assertTrue(data["truncated"])
        self.assertIn("sync", data["inbox_hint"])
        self.assertEqual([m["id"] for m in data["inbox_messages"]], [small])
        rows = self.svc.peer_sync_context(self.ws)["inbox_messages"]
        self.assertEqual([m["id"] for m in rows], [large])
        self.assertIn("END", rows[0]["body_evidence"])

    def test_literal_hits_survive_more_recent_wildcard_and_unauthorized_rows(self):
        target = self.record(r"old_flag 100% Straße \路径")
        for i in range(32):
            self.record(f"oldXflag 1000 {i}")
            self.record("old_flag 100% Straße", workspace=self.other)
        # 偏旧的项目键不应让外部记录遮掉已授权的结果。
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            conn.execute("UPDATE exchanges SET project_key = ?", (target["project_key"],))
        for q in ("old_flag", "100%", "STRASSE", r"\路径"):
            with self.subTest(q=q):
                results = self.search(q, limit=1)["exchange_hits"]
                self.assertEqual([r["id"] for r in results], [target["id"]])
                self.assertEqual(results[0]["matched_field"], "task")
        self.assertEqual(self.ledger.search(self.ws, "old_flag", limit=0), [])
        self.assertEqual(self.ledger.search(self.ws, "old_flag")[0]["response"], {})

    def test_match_source_and_id_without_loading_model_or_internals(self):
        target = self.record("normal", response={"text": "回答中命中 unique_answer", "internal": "private-note"},
                             task_slug="job_slug", dissatisfaction="feedback", summary="short")
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            conn.execute("UPDATE exchanges SET evidence_json = 'malformed'")
        with patch.object(self.ledger, "_row_to_dict", side_effect=AssertionError("decoded full model")):
            for q, field in ((target["id"], "id"), ("job_slug", "task_slug"), ("unique_answer", "response"),
                             ("Feedback", "dissatisfaction"), ("short", "summary")):
                with self.subTest(q=q):
                    hits = self.search(q)["exchange_hits"]
                    self.assertEqual([r["matched_field"] for r in hits], [field])
                    self.assertNotIn("private-note", str(hits))

    def test_pin_search_checks_first_then_caps_and_respects_visibility_and_ttl(self):
        def pin(title, workspace=None, **kw):
            return self.ledger.add_pin(workspace or self.ws, title=title, content="document", author_runtime="codex", **kw)

        older = pin("legacy_needle", category="note")
        newer = pin("legacy_needle global", scope="global", workspace=self.other)
        pin("legacy_needle foreign", workspace=self.other)
        with patch("threadline.ledger.time.time", return_value=1.0):
            pin("legacy_needle expired", ttl_hours=1.0)
        for i in range(34):
            pin(f"new {i}", category="constraint")
        self.assertEqual([p["id"] for p in self.search("legacy_needle")["pin_hits"]], [newer["id"], older["id"]])
        self.assertEqual(len(self.search("new", limit=1)["pin_hits"]), 1)
        self.assertEqual(self.search("  ")["pin_hits"], [])

    def test_response_fast_path_and_unicode_fallback_agree_on_literal_queries(self):
        plain = self.record("plain", response={"body": "release!_100% 外部文本 " + "字" * 5000})
        folded = self.record("second", response={"body": "Straße release!_100% résumé"})
        self.record("decoy", response={"body": "release!X1000"})
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            self.assertEqual(dict(conn.execute("SELECT id, response_ascii_fold FROM exchanges WHERE task != 'decoy'")),
                             {plain["id"]: 1, folded["id"]: 0})
        for q, expected in (("RELEASE!_100%", [folded, plain]), ("STRASSE", [folded]),
                            ("外部", [plain]), ("RÉSUMÉ", [folded]), ("字" * 5000, [plain])):
            with self.subTest(q=q):
                hits = self.search(q)["exchange_hits"]
                self.assertEqual([r["id"] for r in hits], [row["id"] for row in expected])

    def test_recent_hit_stops_before_loading_old_responses(self):
        from threadline.history_match import LiteralQuery
        self.record("old", response={"text": "do not visit"})
        newest = self.record("top result")
        original = LiteralQuery.matches

        def check(needle, text):
            self.assertNotEqual(text, "old")
            return original(needle, text)

        with patch.object(LiteralQuery, "matches", check):
            self.assertEqual(self.search("top result", limit=1)["exchange_hits"][0]["id"], newest["id"])

    def test_literal_json_escapes_match_original_response_values_only(self):
        target = self.record("answer", response={"lines": [
            {"value": '"夹引号"'}, r"C:\work\file", "上一行\n下一行",
        ]})
        self.record("decoy", response={"夹引号": "夹引号", "quote": r"上一行\n下一行"})
        for query in ('"夹引号"', r"C:\work\file", "上一行\n下一行"):
            with self.subTest(q=query):
                hits = self.search(query)["exchange_hits"]
                self.assertEqual([r["id"] for r in hits], [target["id"]])

    def test_codex_irrelevant_and_malformed_rows_do_not_hide_an_older_hit(self):
        _build_fake_codex_dbs(self.paths.codex_dir, self.ws, self.other)
        db = self.paths.codex_dir / "thread_history_1.sqlite"
        with sqlite3.connect(str(db)) as conn:
            def message(text, **extra):
                return json.dumps({"type": "agentMessage", "text": text, **extra})
            messages = [message("old_flag 100% Straße 代码检查"), message("old_flag private", phase="commentary")]
            messages += [message("oldXflag 1000", metadata="old_flag 100%") for _ in range(130)]
            messages += ['["old_flag"]', '{"type":"userMessage","content":["old_flag"]}']
            conn.executemany("INSERT INTO thread_items VALUES ('t-match','agentMessage',?,?,?)",
                             [(entry, i, i) for i, entry in enumerate(messages)])
        for q in ("old_flag", "100%", "STRASSE", "代码检查"):
            with self.subTest(q=q):
                result = self.search(q)
                self.assertEqual(result["search_scope"]["recent_sessions_per_runtime"], 20)
                self.assertEqual([h["session_id"] for h in result["session_hits"]], ["t-match"])
                snippets = result["session_hits"][0]["snippets_evidence"]
                self.assertEqual(len(snippets), 1)
                self.assertIn("old_flag 100%", snippets[0])
                self.assertNotIn("private", snippets[0])

    def test_query_is_redacted_and_task_is_sanitized_before_truncation(self):
        secret = "sk-" + "proj-" + "A" * 36
        self.record("found " + "a" * 180 + " " + secret)
        self.assertNotIn(secret, json.dumps(self.search(secret)))
        self.assertNotIn(secret[:11], str(self.search("found")))

    def test_bad_session_path_or_date_and_expanding_casefold_leave_good_snippets(self):
        _build_fake_codex_dbs(self.paths.codex_dir, self.ws, self.other)
        with sqlite3.connect(str(self.paths.codex_dir / "state_5.sqlite")) as conn:
            conn.executemany("INSERT INTO threads VALUES (?, 'bad', '', ?, ?, 0, 'user')",
                             [("null", "dir\0path", 123), ("date", str(self.ws), float("inf"))])
        db = self.paths.codex_dir / "thread_history_1.sqlite"
        with sqlite3.connect(str(db)) as conn:
            conn.executemany("INSERT INTO thread_items VALUES ('t-match','agentMessage',?,?,?)", [
                (json.dumps({"type": "agentMessage", "text": text}), i, i)
                for i, text in enumerate(["ß" * 800 + "HITEND", "HITEND \ud800"])
            ])
        hits = self.search("hitend")["session_hits"]
        self.assertEqual([h["session_id"] for h in hits], ["t-match"])
        snippets = hits[0]["snippets_evidence"]
        self.assertEqual(len(snippets), 2)
        self.assertTrue(all("HITEND" in s for s in snippets))
        self.assertIn("\ufffd", snippets[0])
        json.dumps(hits, ensure_ascii=False, allow_nan=False).encode("utf-8")

    def test_malformed_record_workspace_is_never_authorized(self):
        original = self.record("original")
        for path in ("", ".", "invalid\0path"):
            bad = self.record("original")
            with sqlite3.connect(str(self.ledger.db_path)) as conn:
                conn.execute("UPDATE exchanges SET workspace=? WHERE id=?", (path, bad["id"]))
        self.assertEqual([r["id"] for r in self.search("original")["exchange_hits"]], [original["id"]])

    def test_does_not_create_or_overwrite_a_legacy_fulltext_index(self):
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='ledger_fts'").fetchone())
            conn.execute("CREATE TABLE ledger_fts (content TEXT)")
            conn.execute("INSERT INTO ledger_fts VALUES ('prior')")
        reopened = BridgeLedger(self.ledger.db_path)
        self.record("searchable")
        self.assertEqual(len(reopened.search(self.ws, "searchable")), 1)
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM ledger_fts").fetchall(), [("prior",)])
