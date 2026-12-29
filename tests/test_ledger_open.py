"""首次打开共享账本、旧版升级及失败后的重试。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from threadline import ledger_schema as schema
from threadline.ledger import BridgeLedger


class LedgerOpeningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.db = self.home / "private" / "ledger.sqlite"

    def test_eight_clients_can_create_the_same_ledger_and_record(self):
        start = threading.Barrier(8, timeout=10)

        def open_and_record(i):
            start.wait()
            db = BridgeLedger(self.db)
            return db.record(workspace=self.home, kind="audit", task=str(i),
                             source_runtime="codex", target_runtime="antigravity",
                             summary="ok", response={})["id"]

        with ThreadPoolExecutor(max_workers=8) as workers:
            ids = list(workers.map(open_and_record, range(8)))
        self.assertEqual(len(set(ids)), 8)
        with closing(sqlite3.connect(str(self.db))) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            self.assertEqual({row[0] for row in conn.execute("SELECT id FROM exchanges")}, set(ids))

    def test_upgrade_failure_rolls_back_ddl_and_keeps_old_rows(self):
        self.db.parent.mkdir()
        with closing(sqlite3.connect(str(self.db))) as conn:
            conn.executescript(schema._SCHEMA_SQL)
            conn.execute("""INSERT INTO exchanges
                            (id,created_at,created_iso,workspace,kind,source_runtime,target_runtime,task,response_json)
                            VALUES ('older',1,'old',?,'audit','codex','antigravity','old_task','{}')""", (str(self.home),))
            conn.commit()

        migrations = (*schema._EXCHANGE_MIGRATIONS, ("invalid", "INTEGER NOT NULL"))
        with patch.object(schema, "_EXCHANGE_MIGRATIONS", migrations), self.assertRaises(sqlite3.OperationalError):
            BridgeLedger(self.db)
        with closing(sqlite3.connect(str(self.db))) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(exchanges)")]
            self.assertNotIn("task_slug", columns)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT task FROM exchanges").fetchall(), [("old_task",)])
        recovered = BridgeLedger(self.db)
        self.assertEqual(recovered.search(self.home, "old_task")[0]["id"], "older")

    def test_current_ledger_can_open_during_a_write_without_running_ddl(self):
        db = BridgeLedger(self.db)
        with closing(db._connect()) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with patch.object(schema, "_migrate_table", side_effect=AssertionError("redundant migration")):
                self.assertEqual(BridgeLedger(self.db).search(self.home, "missing"), [])
            writer.rollback()

    def test_future_revision_is_not_downgraded(self):
        db = BridgeLedger(self.db)
        with closing(db._connect()) as conn:
            conn.execute("PRAGMA user_version = 99999")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "更高版本"):
            BridgeLedger(self.db)
        with closing(sqlite3.connect(str(self.db))) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 99999)

    def test_wal_transition_retries_only_lock_contention_within_budget(self):
        conn = Mock()
        locked = sqlite3.OperationalError("database is locked")
        conn.execute.side_effect = [locked, Mock()]
        with patch("threadline.ledger_schema.time.sleep") as pause:
            schema._enable_wal(conn)
            self.assertEqual(pause.call_count, 1)
        conn.execute.side_effect = sqlite3.OperationalError("disk full")
        with self.assertRaisesRegex(sqlite3.OperationalError, "disk full"):
            schema._enable_wal(conn)
        conn.execute.side_effect = locked
        with patch("threadline.ledger_schema.time.monotonic", side_effect=[0, 10]):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                schema._enable_wal(conn)
