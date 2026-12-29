"""临时状态目录中的真实 SQLite、已退出的子进程和独立任务回执。"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
import unittest
from unittest.mock import patch

from threadline.config import BridgePaths, atomic_write_private_json
from threadline.ledger import BridgeLedger
from threadline.worker import finish_job, read_recent_run_events


class JobRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.project = root / "project"
        self.other = root / "other"
        self.project.mkdir()
        self.other.mkdir()
        self.paths = BridgePaths.detect(home=root, ledger_dir=root / "state")
        self.ledger = BridgeLedger(self.paths.ledger_db)

    def job(self, **options):
        return self.ledger.create_job(
            workspace=self.project, kind="delegate", source_runtime="antigravity", target_runtime="codex",
            task="offline fixture", task_slug="fixture", **options,
        )

    def exchange(self, *, status="ready", workspace=None, kind="delegate"):
        return self.ledger.record(
            workspace=workspace or self.project, kind=kind, source_runtime="antigravity",
            target_runtime="codex", task="offline fixture", response={}, status=status, task_slug="fixture",
        )["id"]

    def read_recorded_status(self, job):
        with sqlite3.connect(str(self.ledger.db_path)) as conn:
            return conn.execute(
                "SELECT status, stage, result_exchange_id FROM async_jobs WHERE id=?", (job["job_id"],),
            ).fetchone()

    def exited_pid(self):
        process = subprocess.Popen([sys.executable, "-B", "-c", "pass"])
        with process:
            process.wait()
        return process.pid

    def test_access_denied_before_reconciliation_and_queries_are_read_only(self):
        job = self.job(worker_pid=self.exited_pid(), status="running", stage="spawned")
        with patch.object(self.ledger, "_worker_alive", side_effect=AssertionError("unauthorized reconciliation")):
            with self.assertRaisesRegex(ValueError, "拒绝跨项目访问后台任务"):
                self.ledger.get_job(job["job_id"], workspace=self.other)
        response = self.ledger.get_job(job["job_id"], workspace=self.project)
        self.assertEqual(response["error"]["code"], "worker_terminated")
        self.assertEqual(self.read_recorded_status(job), ("running", "spawned", ""))

    def test_interrupted_spawn_expires_after_grace_and_is_recovered_by_gc(self):
        with patch("threadline.ledger.time.time", return_value=100):
            job = self.job(status="queued", stage="spawning")
            self.assertEqual(self.ledger.get_job(job["job_id"])["status"], "queued")
            self.assertEqual(self.ledger.count_jobs(self.project), 1)
        with patch("threadline.ledger.time.time", return_value=140):
            self.assertEqual(self.ledger.count_jobs(self.project), 0)
            self.assertEqual(self.ledger.get_job(job["job_id"])["error"]["code"], "spawn_timeout")
            self.assertEqual(self.read_recorded_status(job), ("queued", "spawning", ""))
            self.assertFalse(self.ledger.update_job(job["job_id"], status="running", stage="spawned", worker_pid=876))
            self.assertFalse(self.ledger.claim_job(job["job_id"], worker_pid=123, run_log_path=""))
            self.ledger.compact_and_checkpoint()
        self.assertEqual(self.read_recorded_status(job), ("failed", "terminated", ""))
        self.assertFalse(self.ledger.claim_job(job["job_id"], worker_pid=123, run_log_path=""))

    def test_completed_exchange_recovers_after_worker_exits_before_job_finish(self):
        for status, expected in (("ready", "completed"), ("needs_revision", "failed")):
            with self.subTest(status=status), patch("threadline.ledger.time.time", return_value=100):
                job = self.job(worker_pid=self.exited_pid(), status="running", stage="spawned")
                with self.ledger.track_job_exchange(job["job_id"]):
                    self.exchange(workspace=self.other)
                    self.exchange(kind="audit")
                    exchange_id = self.exchange(status=status)
                self.assertEqual(self.read_recorded_status(job), ("running", "spawned", exchange_id))
                recovered = self.ledger.get_job(job["job_id"])
                self.assertEqual((recovered["status"], recovered["stage"]), (expected, "result_recovered"))
                self.assertEqual(recovered["result"]["exchange_id"], exchange_id)
                self.assertTrue(recovered["result"]["recovered"])
                self.assertEqual(self.read_recorded_status(job), ("running", "spawned", exchange_id))
            with patch("threadline.ledger.time.time", return_value=140):
                self.ledger.compact_and_checkpoint()
            self.assertEqual(self.read_recorded_status(job), (expected, "result_recovered", exchange_id))

    def test_detached_worker_die_after_exchange_before_finishing_job(self):
        job = self.job(status="queued", stage="spawning")
        spec = self.paths.runs_dir / f"{job['job_id']}.spec.json"
        atomic_write_private_json(spec, {
            "job_id": job["job_id"], "host_runtime": "antigravity",
            "home": str(self.paths.home), "ledger_dir": str(self.paths.ledger_dir),
            "method_name": "peer_delegate", "method_kwargs": {"workspace": str(self.project)},
        })
        script = textwrap.dedent("""\
            import os
            from pathlib import Path
            import sys
            from unittest.mock import patch
            from threadline import service, worker
            from threadline.ledger import BridgeLedger

            class OfflineService:
                def __init__(self, *, host_runtime, paths):
                    self.ledger = BridgeLedger(paths.ledger_db)

                def peer_delegate(self, workspace, _progress_cb):
                    _progress_cb("tested", "fixture")
                    exchange = self.ledger.record(
                        workspace=Path(workspace), kind="delegate", source_runtime="antigravity",
                        target_runtime="codex", task="offline fixture", response={}, status="ready",
                    )
                    return {"exchange_id": exchange["id"]}

            with patch.object(service, "BridgeService", OfflineService), patch.object(
                worker, "finish_job", side_effect=lambda *a, **kw: os._exit(74),
            ):
                worker.run_worker_from_spec(Path(sys.argv[1]))
        """)
        source = Path(__file__).resolve().parents[1]
        worker = subprocess.run(
            [sys.executable, "-B", "-c", script, str(spec)], start_new_session=True,
            cwd=source, env={**os.environ, "HOME": str(self.paths.home), "PYTHONPATH": str(source)}, timeout=10,
        )
        self.assertEqual(worker.returncode, 74)
        self.assertFalse(spec.exists())
        recovered = self.ledger.get_job(job["job_id"], workspace=self.project)
        self.assertEqual((recovered["status"], recovered["stage"]), ("completed", "result_recovered"))
        self.assertEqual(self.ledger.get(recovered["result_exchange_id"])["status"], "ready")
        self.assertIn("tested", [row["stage"] for row in read_recent_run_events(recovered["run_log_path"])])

    def test_claim_and_delayed_finish_cannot_be_repeated(self):
        job = self.job(status="queued", stage="spawning")
        self.assertTrue(self.ledger.claim_job(job["job_id"], worker_pid=123, run_log_path=""))
        self.assertFalse(self.ledger.claim_job(job["job_id"], worker_pid=123, run_log_path=""))
        self.assertFalse(self.ledger.update_job(job["job_id"], status="running", stage="spawned", worker_pid=876))
        with self.ledger.track_job_exchange(job["job_id"]):
            exchange_id = self.exchange()
        with patch.object(self.ledger, "post_message") as notify:
            self.assertEqual(finish_job(self.ledger, job, {"exchange_id": exchange_id, "status": "ready"}, 2), 0)
            self.assertEqual(finish_job(self.ledger, job, {"status": "failed"}, 2), 0)
            notify.assert_called_once()
        self.assertEqual(self.read_recorded_status(job), ("completed", "completed", exchange_id))
