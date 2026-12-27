"""后台资源、配置保全与状态收敛回归。仅操作临时目录。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from scripts.install_local_mcp import install_all
from threadline import drivers, worker
from threadline.config import BridgePaths
from threadline.ledger import BridgeLedger


class RuntimeBoundsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.paths = BridgePaths.detect(home=self.root)
        self.job = dict(workspace=self.root, kind="delegate", source_runtime="codex",
                        target_runtime="antigravity", task="fixture")

    def test_slots_release_and_never_retry_business_error(self):
        with patch.dict(os.environ, {"THREADLINE_MAX_CONCURRENT_RW": "12"}):
            self.assertEqual(worker._max_rw_slots(), 2)
            with self.assertRaisesRegex(BlockingIOError, "downstream"):
                with worker._acquire_rw_slot(self.paths.runs_dir):
                    raise BlockingIOError("downstream")
            with worker._acquire_rw_slot(self.paths.runs_dir) as slot:
                self.assertEqual(slot, 0)

    def test_spawn_failure_cleans_private_spec_and_redacts_log(self):
        with patch("threadline.worker.subprocess.Popen", side_effect=OSError("spawn")):
            with self.assertRaises(OSError):
                worker.spawn_detached_job(self.paths, job_id="job-fake", host_runtime="codex",
                                          method_name="peer_delegate", method_kwargs={})
        self.assertFalse(list(self.paths.runs_dir.glob("*.spec.json")))
        log = self.paths.runs_dir / "job-fake.jsonl"
        key = "sk-proj-" + "A" * 32
        worker.append_run_event(log, "failed", key)
        self.assertNotIn(key, log.read_text())
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(worker.read_recent_run_events(log, limit=1)[0]["stage"], "failed")

    def test_delayed_spawn_and_stale_orphan_cannot_clobber_completion(self):
        ledger = BridgeLedger(self.paths.ledger_db)
        stale = ledger.create_job(**self.job, worker_pid=999991)
        jid = stale["job_id"]
        ledger.update_job(jid, status="completed", stage="completed")
        ledger.update_job(jid, status="running", stage="spawned")
        self.assertEqual(ledger._reconcile_job_row_if_dead(stale)["status"], "completed")
        self.assertEqual(ledger.get_job(jid)["stage"], "completed")

    def test_reused_pid_does_not_count_as_detached_worker(self):
        ledger = BridgeLedger(self.paths.ledger_db)
        job = ledger.create_job(**self.job, worker_pid=321)
        other = subprocess.CompletedProcess([], 0, b"S unrelated")
        with patch("os.kill"), patch("os.getsid", return_value=321), patch("subprocess.run", return_value=other):
            self.assertEqual(ledger.count_jobs(self.root), 0)
            self.assertEqual(ledger.get_job(job["job_id"])["stage"], "terminated")

    def test_gc_skips_busy_writer_and_respects_reused_slug(self):
        ledger = BridgeLedger(self.paths.ledger_db)
        old = ledger.record(**self.job, task_slug="same", response={}, worktree_path="a")
        ledger.record(**self.job, task_slug="same", response={}, worktree_path="b")
        ledger.update_exchange_status(old["id"], "undone", task_slug="same", project_key=old["project_key"])
        self.assertEqual(ledger.active_sandbox_paths(), {"b"})
        ledger.create_job(**self.job, status="completed")
        lock = ledger._connect()
        try:
            lock.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            self.assertEqual(ledger.compact_and_checkpoint(max_finished_jobs=0)["pruned_jobs"], 0)
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            lock.close()
        self.assertEqual(ledger.compact_and_checkpoint(max_finished_jobs=0)["pruned_jobs"], 1)

    def test_concurrent_cache_updates_and_untrusted_workspace(self):
        cache = self.paths.probe_cache_file
        start = threading.Barrier(4)
        def save(i):
            start.wait(timeout=2)
            drivers._save_disk_probe_cache(cache, lambda data: data.update({str(i): i}))
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(save, range(4)))
        self.assertEqual(len(json.loads(cache.read_text())), 4)
        (self.root / ".threadline-sandbox.json").write_text('{"tmp_dir":"/tmp"}')
        self.assertEqual(drivers._load_sandbox_runtime_overrides(self.root, self.paths), ([], [], None, None))

    def test_installer_all_hosts_idempotent_and_preserves_sibling_sections(self):
        for name in (".codex", ".claude", ".gemini", ".dsh/profiles/desktop"):
            (self.root / name).mkdir(parents=True)
        toml = self.root / ".codex/config.toml"
        custom = '[mcp_servers.threadline_other]\ncommand="other"\n  [custom]\nfoo=1\n'
        toml.write_text('[mcp_servers.threadline]\ncommand="old"\n' + custom)
        (self.root / ".dsh/profiles/desktop/cordis.patch.yml").write_text("[]\n")
        extra = toml.with_name("config.toml.backup-threadline-personal")
        extra.write_text("keep")
        self.assertEqual(len(install_all(home=self.root)["registered"]), 4)
        self.assertEqual(install_all(home=self.root)["changed_files"], [])
        self.assertIn(custom, toml.read_text())
        self.assertEqual(extra.read_text(), "keep")
        backups = list(toml.parent.glob("config.toml.backup-threadline-2*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)
