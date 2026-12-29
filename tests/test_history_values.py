"""从真实 SQLite 区分 JSON 传输表示与可见的回复值。"""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from threadline.history_match import LiteralQuery
from threadline.ledger import BridgeLedger


class HistoryValueTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.workspace = Path(root.name).resolve()
        self.ledger = BridgeLedger(self.workspace / "state" / "ledger.sqlite3")

    def record(self, response, **kw):
        return self.ledger.record(
            workspace=self.workspace, kind="audit", source_runtime="codex", target_runtime="antigravity",
            task="fixture task", response=response, **kw,
        )["id"]

    def search(self, query, **kw):
        return [row["id"] for row in self.ledger.search(self.workspace, query, summary_only=True, **kw)]

    def test_values_filtered_before_limit_with_ascii_fast_path(self):
        wanted = self.record({"items": [{"body": "fixture unique label"}]})
        for _ in range(10):
            self.record({"fixture unique label": "contains no match"})
        self.assertEqual(self.search("FIXTURE UNIQUE LABEL", limit=1), [wanted])

    def test_old_ascii_escaped_unicode_json_decodes_before_matching(self):
        wanted = self.record({})
        wrong = self.record({})
        marker = {"include": {"detail": "核查 Straße 特征值"}}
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            conn.executemany(
                "UPDATE exchanges SET response_json=?, response_ascii_fold=0 WHERE id=?",
                [(json.dumps(marker), wanted), (json.dumps({"特征值": "name only"}), wrong)],
            )
        for needle in ("特征值", "strasse"):
            self.assertEqual(self.search(needle), [wanted])

    def test_ascii_negative_prefilter_skips_response_parser(self):
        self.record({"body": "plain response"})
        with patch.object(LiteralQuery, "matches_response", side_effect=AssertionError("read response")):
            self.assertEqual(self.search("absent"), [])

    def test_malformed_response_keeps_plain_text_location(self):
        wanted = self.record({})
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            conn.execute("UPDATE exchanges SET response_json=?, response_ascii_fold=0 WHERE id=?",
                         ('{"body": "part of an old text"', wanted))
        self.assertEqual(self.search("old text"), [wanted])
        [full] = self.ledger.search(self.workspace, "old text")
        self.assertEqual((full["id"], full["response"]), (wanted, {}))
