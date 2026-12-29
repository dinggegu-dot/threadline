"""同一项工作从前台、异步和 MCP 查询时，都要给出可继续处理的状态。"""
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_universal_mesh import _StatefulMockDriver
from threadline.config import BridgePaths
from threadline.drivers import DriverInvocationError
from threadline.mcp_server import McpSession
from threadline.service import BridgeService
from threadline.tools import operation_failed
from threadline.worker import finish_job


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.ws = self.root / "work"
        self.ws.mkdir()
        self.secret = "sk-proj-" + "x" * 32
        fail = _StatefulMockDriver("codex", "Codex", [],
                                   fail_with=DriverInvocationError("provider_error", self.secret))
        self.service = BridgeService(paths=BridgePaths.detect(home=self.root), codex_driver=fail)
        self.ledger = self.service.ledger

    def test_no_panel_report_is_a_failure_and_redacts_errors(self):
        result = McpSession(self.service)._call_tool({
            "name": "peer_panel",
            "arguments": {"workspace": str(self.ws), "task": "check", "target_runtimes": ["codex"]},
        })
        self.assertTrue(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["status"], "failed")
        self.assertIsNone(payload["synthesis"]["verdict_agreement"])
        self.assertEqual(payload["synthesis"]["succeeded_runtimes"], [])
        self.assertNotIn(self.secret, str(payload))
        self.assertNotIn(self.secret, str(self.ledger.get(payload["panel_exchange_id"])))

    def test_failed_background_report_keeps_identity_and_reason(self):
        ticket = self.service.peer_panel(self.ws, "check", target_runtimes=["codex"], async_mode=True)
        result = self.service.peer_jobs(self.ws, action="get", job_id=ticket["job_id"], wait_sec=5)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result_exchange_id"], result["result"]["panel_exchange_id"])
        self.assertEqual(result["result"]["synthesis"]["failed_runtimes"][0]["code"], "provider_error")

    def test_gate_failure_is_actionable_and_a_blocked_preview_is_valid(self):
        job = self.ledger.create_job(workspace=self.ws, kind="delegate", source_runtime="antigravity",
                                     target_runtime="codex", task="example")
        result = {"status": "needs_revision", "exchange_id": "ex-example", "gate_report": {"passed": False}}
        self.assertTrue(operation_failed(result))
        self.assertFalse(operation_failed(dict(result, action="preview", can_apply=False)))
        self.assertEqual(finish_job(self.ledger, job, result, 1), 1)
        stored = self.service.peer_jobs(self.ws, action="get", job_id=job["job_id"])
        self.assertEqual(stored["stage"], "needs_revision")
        self.assertEqual(stored["result"], result)
        self.assertTrue(operation_failed(stored))
        self.assertIn("待返工", self.service.peer_sync_context(self.ws)["inbox_messages"][0]["subject_evidence"])

    def test_notification_failure_cannot_change_completed_result(self):
        job = self.ledger.create_job(workspace=self.ws, kind="panel", source_runtime="antigravity",
                                     target_runtime="codex", task="example")
        result = {"status": "partial", "panel_exchange_id": "ex-example"}
        with patch.object(self.ledger, "post_message", side_effect=sqlite3.OperationalError("busy")):
            self.assertEqual(finish_job(self.ledger, job, result, 3), 0)
        stored = self.ledger.get_job(job["job_id"])
        self.assertEqual(stored["status"], "completed")
        self.assertEqual(stored["stage"], "partial")
        self.assertFalse(operation_failed(stored))
