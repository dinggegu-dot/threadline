"""Chrome 探针边界测试，无需浏览器、模型或外部网络。"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from threadline import visual_probe as probe


class ProbeBoundsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.work = self.root / "workspace"
        self.work.mkdir()

    def connection(self):
        client, server = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(server.close)
        with mock.patch.object(socket, "create_connection", return_value=client), \
                mock.patch.object(probe._LocalCdpSocket, "_handshake"):
            cdp = probe._LocalCdpSocket("ws://127.0.0.1:9123/page")
        cdp._rx_buf = bytearray()
        cdp._parts = 0
        cdp._fragments = bytearray()
        cdp._next_id = 1
        cdp.events = []
        return cdp, server

    def test_drain_preserves_partial_frame_and_fragment_across_timeout(self):
        cdp, server = self.connection()
        packet = json.dumps({"id": 1, "result": {"data": "x" * 70000}}).encode()
        server.sendall(b"\x01\x02" + packet[:2] + b"\x89\x01!\x80\x7f" + struct.pack("!Q", len(packet) - 2) + packet[2:10])
        cdp.drain_events(0.02)
        # 使用预缓冲模拟剩余数据，避免阻塞在小型 socketpair 的发送缓冲区。
        cdp._rx_buf.extend(packet[10:])
        self.assertEqual(cdp.call("Page.captureScreenshot", timeout=1)["data"], "x" * 70000)
        self.assertEqual(server.recv(1), b"\x8a")

    def test_message_size_deadline_and_event_limits(self):
        cdp, server = self.connection()
        server.sendall(b"\x81\x7f" + struct.pack("!Q", probe._MAX_CDP_MESSAGE + 1))
        with self.assertRaisesRegex(RuntimeError, "过大"):
            cdp.call("Page.enable", timeout=0.2)
        cdp.deadline = time.monotonic() - 1
        with self.assertRaises(socket.timeout):
            cdp.call("Page.enable")
        for i in range(500):
            cdp._record({"method": "Runtime.exceptionThrown", "params": {"exceptionDetails": {"text": "a" * 4000}}})
        self.assertLessEqual(len(cdp.events), 64)
        self.assertLess(len(json.dumps(cdp.events)), 24000)

    def test_failed_handshake_closes_client(self):
        client = mock.Mock()
        client.recv.return_value = b"X" * 4096
        with mock.patch.object(socket, "create_connection", return_value=client):
            with self.assertRaisesRegex(RuntimeError, "过大"):
                probe._LocalCdpSocket("ws://127.0.0.1:1234/page")
        client.close.assert_called_once()

    def test_static_entry_and_shots_cannot_escape(self):
        outside = self.root / "private.html"
        outside.write_text("original")
        (self.work / "escape.html").symlink_to(outside)
        for entry in ("escape.html", "../private.html", "http://localhost.example.com/", "http://127.0.0.1@other.invalid"):
            with self.assertRaises(ValueError):
                probe._infer_preview_spec(self.work, entry)
        with self.assertRaises(probe.NoPreviewEntry):
            probe._infer_preview_spec(self.work, "")
        (self.work / "tmp").symlink_to(self.root)
        with mock.patch.object(probe, "find_chrome_executable", return_value=Path("/mock")):
            with self.assertRaises(ValueError):
                probe.capture_visual_reality(self.work, shots_dir=self.work / "tmp" / "shots")
        self.assertFalse((self.root / "shots").exists())
        shot = self.work / "after.png"
        shot.symlink_to(outside)
        probe._save_png(shot, base64.b64encode(b"\x89PNG\r\n\x1a\nTEST").decode())
        self.assertEqual(outside.read_text(), "original")
        self.assertFalse(shot.is_symlink())
        self.assertEqual(shot.stat().st_mode & 0o777, 0o600)

    def test_already_exited_leader_and_profile_cleanup_on_failure(self):
        proc = mock.Mock(pid=4321000)
        proc.poll.return_value = 1
        profile = self.root / "tl-chrome-unique"
        profile.mkdir()
        with mock.patch.object(probe, "find_chrome_executable", return_value=Path("/mock")), \
                mock.patch.object(tempfile, "mkdtemp", return_value=str(profile)), \
                mock.patch.object(subprocess, "Popen", return_value=proc), \
                mock.patch.object(os, "killpg", side_effect=[None, ProcessLookupError()]) as kill:
            with self.assertRaisesRegex(RuntimeError, "退出"):
                probe.capture_visual_reality(self.work, shots_dir=self.work / "shots", entry="http://localhost:8888")
        kill.assert_any_call(proc.pid, signal.SIGTERM)
        proc.wait.assert_called_once()
        self.assertFalse(profile.exists())

    def test_dynamic_preview_is_sandboxed_and_rejects_port_collision(self):
        with mock.patch.object(probe.sys, "platform", "darwin"), \
                mock.patch.object(probe, "_SANDBOX_EXEC", Path("/bin/sh")), \
                mock.patch.object(probe, "_pick_free_port", return_value=1234), \
                mock.patch.object(probe, "_wait_tcp_ready", return_value=True), \
                mock.patch.object(probe, "_kill_process_group") as cleanup, \
                mock.patch.object(subprocess, "Popen") as start, \
                mock.patch.object(subprocess, "run", return_value=mock.Mock(returncode=1)):
            with self.assertRaisesRegex(RuntimeError, "不属于"):
                with probe._ephemeral_preview_url(self.work, "npm run dev"):
                    self.fail("unexpected preview")
        args, kw = start.call_args
        self.assertIn("(deny file-write*)", args[0][2])
        self.assertEqual(kw["stdout"], subprocess.DEVNULL)
        self.assertFalse(Path(kw["env"]["HOME"]).exists())
        cleanup.assert_called_once_with(start.return_value)

    def test_teardown_retries_transient_permission_error_only(self):
        proc = mock.Mock(pid=4321000)
        with mock.patch.object(os, "killpg", side_effect=[None, PermissionError(), ProcessLookupError()]) as kill:
            probe._kill_process_group(proc)
        self.assertEqual(kill.call_args_list, [mock.call(proc.pid, signal.SIGTERM),
                                               mock.call(proc.pid, 0), mock.call(proc.pid, 0)])
        proc.wait.assert_called_once()
        with mock.patch.object(os, "killpg", side_effect=PermissionError()), \
                mock.patch.object(time, "monotonic", side_effect=[1.0, 2.0]):
            with self.assertRaises(PermissionError):
                probe._kill_process_group(proc)
