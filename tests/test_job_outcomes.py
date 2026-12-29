"""后台启动回执竞态与已保存交付的回执恢复。"""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from threadline.config import BridgePaths, atomic_write_private_json
from threadline.service import BridgeService
from threadline.worker import finish_job


class JobOutcomesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.workspace = root / "project"
        self.workspace.mkdir()
        self.paths = BridgePaths.detect(home=root, ledger_dir=root / "state")
        self.svc = BridgeService(paths=self.paths)

    def dispatch(self, **kw):
        return self.svc._dispatch_async(
            ws=self.workspace, kind="delegate", target_runtime="codex", task="fixture",
            method_name="peer_delegate", **kw,
        )

    def job(self, job_id):
        return self.svc.peer_jobs(self.workspace, action="get", job_id=job_id)

    def record(self):
        return self.svc.ledger.record(
            workspace=self.workspace, kind="delegate", source_runtime="antigravity",
            target_runtime="codex", task="fixture", response={}, status="ready",
        )["id"]

    def reject_completed_write(self):
        with sqlite3.connect(self.paths.ledger_db) as conn:
            conn.execute(
                "CREATE TRIGGER reject_completed BEFORE UPDATE OF status ON async_jobs "
                "WHEN NEW.status='completed' BEGIN SELECT RAISE(ABORT,'fixture write refusal'); END"
            )

    def test_late_parent_acknowledgement_returns_actual_expired_state(self):
        with patch("threadline.ledger.time.time", return_value=100) as clock:
            def late_start(*args, **kwargs):
                clock.return_value = 140
                return 123, self.paths.runs_dir / "fixture.jsonl"

            with patch("threadline.service.spawn_detached_job", side_effect=late_start):
                receipt = self.dispatch()
            polled = self.job(receipt["job_id"])
            self.assertEqual((receipt["status"], receipt["stage"], receipt["worker_pid"]),
                             ("failed", "terminated", 0))
            self.assertEqual(receipt["error"], polled["error"])
            self.assertEqual(receipt["error"]["code"], "spawn_timeout")
            self.assertFalse(self.svc.ledger.claim_job(receipt["job_id"], worker_pid=123, run_log_path=""))

    def test_worker_that_already_completed_keeps_its_terminal_state_in_dispatch_receipt(self):
        def quick_start(_paths, *, job_id, **kwargs):
            log = self.paths.runs_dir / f"{job_id}.jsonl"
            self.assertTrue(self.svc.ledger.claim_job(job_id, worker_pid=os.getpid(), run_log_path=str(log)))
            job = self.svc.ledger.get_job(job_id)
            with self.svc.ledger.track_job_exchange(job_id):
                exchange_id = self.record()
            finish_job(self.svc.ledger, job, {"exchange_id": exchange_id, "status": "ready"}, 2)
            return os.getpid(), log

        with patch("threadline.service.spawn_detached_job", side_effect=quick_start):
            receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["stage"]), ("completed", "completed"))
        self.assertEqual(receipt["result_exchange_id"], self.job(receipt["job_id"])["result_exchange_id"])

    def test_failed_parent_acknowledgement_keeps_the_queued_job_addressable(self):
        with sqlite3.connect(self.paths.ledger_db) as conn:
            conn.execute(
                "CREATE TRIGGER reject_spawned BEFORE UPDATE OF stage ON async_jobs "
                "WHEN NEW.stage='spawned' BEGIN SELECT RAISE(ABORT,'fixture write refusal'); END"
            )
        with patch("threadline.service.spawn_detached_job",
                   return_value=(123, self.paths.runs_dir / "fixture.jsonl")):
            receipt = self.dispatch()
        self.assertEqual((receipt["status"], receipt["stage"], receipt["worker_pid"]),
                         ("queued", "spawning", 0))
        self.assertEqual(self.job(receipt["job_id"])["status"], "queued")

    def test_detached_worker_recovers_ready_exchange_when_terminal_update_is_refused(self):
        self.reject_completed_write()
        job = self.svc.ledger.create_job(
            workspace=self.workspace, kind="delegate", source_runtime="antigravity",
            target_runtime="codex", task="fixture", status="queued", stage="spawning",
        )
        job_id = job["job_id"]
        spec = self.paths.runs_dir / f"{job_id}.spec.json"
        atomic_write_private_json(spec, {
            "job_id": job_id, "host_runtime": "antigravity", "home": str(self.paths.home),
            "ledger_dir": str(self.paths.ledger_dir),
            "method_name": "peer_delegate", "method_kwargs": {"workspace": str(self.workspace)},
        })
        script = textwrap.dedent("""\
            from pathlib import Path
            import sys
            from unittest.mock import patch
            from threadline import service, worker
            from threadline.ledger import BridgeLedger

            class OfflineService:
                def __init__(self, *, host_runtime, paths):
                    self.ledger = BridgeLedger(paths.ledger_db)

                def peer_delegate(self, workspace, _progress_cb):
                    saved = self.ledger.record(
                        workspace=Path(workspace), kind="delegate", source_runtime="antigravity",
                        target_runtime="codex", task="fixture", response={}, status="ready",
                    )
                    return {"exchange_id": saved["id"], "status": "ready"}

            with patch.object(service, "BridgeService", OfflineService):
                raise SystemExit(worker.run_worker_from_spec(Path(sys.argv[1])))
        """)
        root = Path(__file__).resolve().parents[1]
        child = subprocess.run(
            [sys.executable, "-B", "-c", script, str(spec)], cwd=root, start_new_session=True, timeout=10,
            env={**os.environ, "HOME": str(self.paths.home), "THREADLINE_HOME": str(self.paths.home),
                 "PYTHONPATH": str(root)},
        )
        self.assertEqual(child.returncode, 0)
        self.assertFalse(spec.exists())
        for _ in range(2):
            recovered = self.job(job_id)
            self.assertEqual((recovered["status"], recovered["stage"]), ("completed", "result_recovered"))
            self.assertTrue(recovered["result"]["recovered"])
            self.assertEqual(self.svc.ledger.get(recovered["result_exchange_id"])["status"], "ready")

    def test_in_process_interruption_after_exchange_is_recoverable_before_host_exit(self):
        def interrupted():
            self.record()
            raise OSError("fixture after exchange")

        self.svc._has_custom_driver_overrides = True
        receipt = self.dispatch(fn=interrupted)
        self.svc._job_pool.shutdown(wait=True)
        recovered = self.job(receipt["job_id"])
        self.assertEqual((recovered["status"], recovered["stage"]), ("completed", "result_recovered"))
        self.assertTrue(recovered["result"]["recovered"])
