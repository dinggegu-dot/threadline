"""全面验证 Threadline v4 100× 极速引擎、预内联切片、增量续聊、三档路由、异步单、全局记忆/upsert、短别名与 Dirty Worktree 安全合入闭环。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from threadline.config import BridgePaths
from threadline.drivers import AgyBridgeDriver, CodexBridgeDriver, DriverStatus, PeerRunResult, verify_google_codesign
from threadline.git_truth import cleanup_stale_worktrees
from threadline.readers import latest_session_snapshot
from threadline.service import BridgeService


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "v4@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "V4"], cwd=str(repo), check=True)
    (repo / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


class _RecordingDriver:
    def __init__(self, runtime: str, replies: list[dict], *, sleep_sec: float = 0.0, write_file_on_rw: tuple[str, str] | None = None):
        self.runtime = runtime
        self.label = f"Mock-{runtime}"
        self.replies = list(replies)
        self.sleep_sec = sleep_sec
        self.write_file_on_rw = write_file_on_rw
        self.calls: list[dict] = []
        self.probe_count = 0

    def probe(self) -> DriverStatus:
        self.probe_count += 1
        return DriverStatus(
            runtime=self.runtime,
            label=self.label,
            installed=True,
            available=True,
            executable=f"/fake/{self.runtime}",
            signed_verified=True,
            auth_detected=True,
            model_discovery="mock",
            sandbox_strategy="mock",
            default_model=f"{self.runtime}-std",
            models=[f"{self.runtime}-m{i}" for i in range(10)],
            capabilities={"session_read": True, "native_resume": True, "structured_schema": True, "ro_sandbox": True, "rw_sandbox": True},
            hint="ok",
        )

    def invoke(self, **kwargs) -> PeerRunResult:
        self.calls.append(kwargs)
        if self.sleep_sec > 0:
            time.sleep(self.sleep_sec)
        if kwargs.get("sandbox") == "workspace-write" and self.write_file_on_rw:
            ws = Path(kwargs["workspace"])
            rel, content = self.write_file_on_rw
            (ws / rel).write_text(content, encoding="utf-8")
        idx = min(len(self.calls) - 1, len(self.replies) - 1)
        payload = self.replies[idx]
        resume_id = kwargs.get("resume_session_id") or ""
        return PeerRunResult(
            runtime=self.runtime,
            model=kwargs.get("model") or f"{self.runtime}-{kwargs.get('depth', 'standard')}",
            sandbox_mode=kwargs.get("sandbox", "read-only"),
            session_id=resume_id or f"sid-{self.runtime}-1",
            structured=payload,
            raw_text=json.dumps(payload, ensure_ascii=False),
            evidence=[{"tool": "read_file", "path": "core.py"}],
            duration_ms=12,
            resumed_from=resume_id,
        )


class ThreadlineV4TurboTest(unittest.TestCase):
    def test_depth_routing_flags_for_codex_and_agy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "ws"
            ws.mkdir()
            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")

            # 1. 验证 Codex: fast -> low + --no-subagents (fresh exec); resume -> 不带 --no-subagents 但带 effort
            codex_log = root / "codex_argv.jsonl"
            fake_codex = root / "fake_codex.py"
            fake_codex.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                f"open({str(codex_log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "out_p = sys.argv[sys.argv.index('-o') + 1]\n"
                "open(out_p, 'w').write(json.dumps({'verdict':'pass','summary':'ok','findings':[],'verified_files':[],'next_step':'done'}))\n"
                "print(json.dumps({'type':'thread.started','thread_id':'th-v4-1'}))\n",
                encoding="utf-8",
            )
            fake_codex.chmod(0o700)
            cd = CodexBridgeDriver(paths, executable=fake_codex)
            cd.invoke(workspace=ws, prompt="p1", schema={"type": "object"}, depth="fast")
            cd.invoke(workspace=ws, prompt="p2", schema={"type": "object"}, depth="deep", resume_session_id="th-v4-1")
            logged = [json.loads(ln) for ln in codex_log.read_text(encoding="utf-8").splitlines()]
            self.assertIn('model_reasoning_effort="low"', logged[0])
            self.assertIn("--no-subagents", logged[0])
            self.assertIn('model_reasoning_effort="high"', logged[1])
            self.assertNotIn("--no-subagents", logged[1])

            # 2. 验证 AGY: fast 选轻档模型 + --effort low，且模型列表命中缓存不重复调用 `agy models`
            agy_log = root / "agy_argv.jsonl"
            fake_agy = root / "fake_agy.py"
            fake_agy.write_text(
                "#!/usr/bin/env python3\nimport json, sys\n"
                f"open({str(agy_log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "if 'models' in sys.argv:\n"
                "    print('gemini-4-neon-high\\tNeon High\\ngemini-4-carbon-low\\tCarbon Low\\ngemini-4-carbon-high\\tCarbon High')\n"
                "    sys.exit(0)\n"
                "_ = sys.stdin.readline()\n"
                "print(json.dumps({'event':'init','conversation_id':'agy-v4-1'}))\n"
                "print(json.dumps({'event':'result','result':{'structured_output':{'verdict':'pass','summary':'ok','findings':[],'verified_files':[],'next_step':'done'}}}))\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o700)
            ad = AgyBridgeDriver(paths, executable=fake_agy, skip_codesign=True)
            r_fast = ad.invoke(workspace=ws, prompt="p", schema={"type": "object"}, depth="fast")
            r_deep = ad.invoke(workspace=ws, prompt="p", schema={"type": "object"}, depth="deep")
            self.assertEqual(r_fast.model, "gemini-4-carbon-low")
            self.assertEqual(r_deep.model, "gemini-4-neon-high")
            agy_calls = [json.loads(ln) for ln in agy_log.read_text(encoding="utf-8").splitlines()]
            models_calls = [c for c in agy_calls if c == ["models"]]
            self.assertEqual(len(models_calls), 1)  # 第 2 次调用 100% 命中模型缓存！
            run_calls = [c for c in agy_calls if c != ["models"]]
            self.assertEqual(run_calls[0][run_calls[0].index("--effort") + 1], "low")
            self.assertEqual(run_calls[1][run_calls[1].index("--effort") + 1], "high")
            self.assertEqual(stat.S_IMODE(paths.probe_cache_file.stat().st_mode), 0o600)

    def test_codesign_cache_invalidates_on_binary_modification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            fake_bin = root / "agy_bin"
            fake_bin.write_bytes(b"v1-binary-bytes")
            fake_bin.chmod(0o700)
            cache_file = root / "state" / "probe_cache.json"

            calls = {"n": 0}
            def _fake_run(*args, **kwargs):
                calls["n"] += 1
                m = mock.Mock()
                m.returncode = 0
                return m

            with mock.patch("threadline.drivers.sys.platform", "darwin"), \
                 mock.patch("threadline.drivers._CODESIGN_EXEC", fake_bin), \
                 mock.patch("threadline.drivers.subprocess.run", side_effect=_fake_run):
                self.assertTrue(verify_google_codesign(fake_bin, cache_file=cache_file))
                self.assertTrue(verify_google_codesign(fake_bin, cache_file=cache_file))
                self.assertEqual(calls["n"], 1)  # 命中缓存

                # 篡改二进制 1 字节后必须立即失效重验
                fake_bin.write_bytes(b"v2-modified-binary-bytes")
                self.assertTrue(verify_google_codesign(fake_bin, cache_file=cache_file))
                self.assertEqual(calls["n"], 2)

    def test_pre_inlining_anti_hallucination_and_delta_reply_latest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            _init_git_repo(repo)
            (repo / "core.py").write_text("def calc(x):\n    return x + 2  # sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456\n", encoding="utf-8")
            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")

            codex_drv = _RecordingDriver(
                "codex",
                [
                    {
                        "verdict": "needs_revision",
                        "summary": "发现 1 处真实问题和 1 处幻觉位置",
                        "findings": [
                            {"severity": "P1", "location": "core.py:2", "issue": "返回值改为 +2", "suggestion": "核对需求"},
                            {"severity": "P0", "location": "nonexistent_ghost.py:99", "issue": "编造的错误", "suggestion": "无"},
                        ],
                        "verified_files": ["core.py"],
                        "next_step": "改回 +1",
                    },
                    {
                        "resolution_status": "resolved",
                        "reply": "增量确认 core.py 已改回 +3 并补注释",
                        "remaining_items": [],
                        "verified_files": ["core.py"],
                        "next_step": "通过",
                    },
                ],
            )
            svc = BridgeService(host_runtime="antigravity", paths=paths, codex_driver=codex_drv)

            # 1. 首轮审计：自动预内联 core.py（带行号、已脱敏），且 evidence_audit 捕获未核验的 ghost 文件！
            r1 = svc.peer_audit(repo, "审计 calc 改动", focus_files=[str(repo / "core.py")], target_runtime="codex", depth="fast")
            prompt1 = codex_drv.calls[0]["prompt"]
            self.assertIn("1: def calc(x):", prompt1)
            self.assertIn("2:     return x + 2", prompt1)
            self.assertNotIn("sk-proj-", prompt1)
            self.assertIn("core.py", r1["evidence_audit"]["inlined_files"])
            self.assertEqual(r1["evidence_audit"]["verified_findings"], 1)
            self.assertEqual(r1["evidence_audit"]["unverified_findings"], 1)
            self.assertEqual(r1["evidence_audit"]["unverified_locations"], ["nonexistent_ghost.py:99"])

            # 2. 修改文件后调用 peer_reply(exchange_id="latest")：验证 Delta-Only 增量模式与免记 ID
            (repo / "core.py").write_text("def calc(x):\n    return x + 3  # fixed\n", encoding="utf-8")
            r2 = svc.peer_reply(repo, "latest", "已修复请增量复核", depth="fast")
            self.assertEqual(r2["parent_exchange_id"], r1["exchange_id"])
            self.assertTrue(r2["delta_mode"])
            self.assertTrue(r2["native_session_resumed"])
            self.assertIn("core.py", r2["delta_summary"]["changed_files"])
            prompt2 = codex_drv.calls[1]["prompt"]
            self.assertIn("return x + 3  # fixed", prompt2)
            self.assertNotIn("项目置顶共享共识与硬约束", prompt2)  # 原生续聊不重复塞入全量置顶

    def test_global_pins_upsert_batch_aliases_pulse_and_async_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws_a = root / "proj_a"
            ws_b = root / "proj_b"
            ws_a.mkdir()
            ws_b.mkdir()
            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")

            codex_drv = _RecordingDriver(
                "codex",
                [{"verdict": "pass", "summary": "后台异步审计完成", "findings": [], "verified_files": [], "next_step": "ok"}],
                sleep_sec=0.15,
            )
            agy_drv = _RecordingDriver("antigravity", [{"verdict": "pass"}])
            claude_drv = _RecordingDriver("claude_code", [{"verdict": "pass"}])
            dsh_drv = _RecordingDriver("deepseek", [{"verdict": "pass"}])
            drvs = {"codex": codex_drv, "antigravity": agy_drv, "claude_code": claude_drv, "deepseek": dsh_drv}
            svc_agy = BridgeService(host_runtime="antigravity", paths=paths, drivers=drvs)
            svc_codex = BridgeService(host_runtime="codex", paths=paths, drivers=drvs)

            # 1. 注册项目短别名并通过短别名调用
            svc_agy.peer_link_workspaces(ws_a, action="alias", alias="afr", note="AFR主仓")
            # 2. upsert 幂等覆盖（项目级）+ global 全局级 + ttl_hours 立即过期验证
            u1 = svc_agy.peer_pin_memory("afr", action="upsert", key="base-v1", title="AFR基线", content="v1", category="milestone")
            u2 = svc_agy.peer_pin_memory("afr", action="upsert", key="base-v1", title="AFR基线", content="v2-latest", category="milestone")
            self.assertEqual(u2["replaced_pin_ids"], [u1["pin"]["id"]])
            self.assertEqual(u2["pin"]["supersedes_id"], u1["pin"]["id"])

            # batch_upsert 同时写入全局记忆与项目记忆
            svc_agy.peer_pin_memory(
                "afr",
                action="batch_upsert",
                items=[
                    {"title": "全局三大项目总览", "content": "AFR + Threadline + Finance", "category": "constraint", "scope": "global", "key": "top3"},
                    {"title": "短期备忘", "content": "即将过期", "category": "note", "ttl_hours": 0.00001},
                ],
            )
            time.sleep(0.06)
            # 在完全隔离的 proj_b 中应能看到 global 置顶，但严禁看到 proj_a 的项目级置顶！
            pins_b = svc_codex.peer_pin_memory(ws_b, action="list")["pins"]
            self.assertEqual(len(pins_b), 1)
            self.assertEqual(pins_b[0]["scope"], "global")
            self.assertIn("三大项目总览", pins_b[0]["title_evidence"])

            # 3. 全局广播 + inbox_pulse 未读脉冲自动出现与签收后消失
            svc_agy.peer_send_message("afr", "全部项目升级至 v4", to_runtime="*", subject="全局升级", scope="global")
            st_b = svc_codex.bridge_status(ws_b)
            self.assertIn("inbox_pulse", st_b)
            self.assertEqual(st_b["inbox_pulse"]["unread_count"], 1)
            # 签收后再查脉冲应消失
            sync_b = svc_codex.peer_sync_context(ws_b, mark_inbox_read=True)
            self.assertEqual(len(sync_b["inbox_messages"]), 1)
            st_b2 = svc_codex.bridge_status(ws_b)
            self.assertNotIn("inbox_pulse", st_b2)

            # 4. 异步后台单 async_mode=True + peer_jobs 短轮询 + 跨项目隔离校验
            ticket = svc_agy.peer_audit("afr", "后台异步审计", target_runtime="codex", async_mode=True)
            self.assertTrue(ticket["async"])
            self.assertTrue(ticket["job_id"].startswith("job-"))

            # 跨项目访问该 job_id 必须拒绝
            with self.assertRaises(ValueError):
                svc_agy.peer_jobs(ws_b, action="get", job_id=ticket["job_id"])

            done = svc_agy.peer_jobs("afr", action="get", job_id=ticket["job_id"], wait_sec=5)
            self.assertEqual(done["status"], "completed")
            self.assertTrue(done["result_exchange_id"].startswith("ex-"))
            self.assertEqual(done["result"]["report"]["verdict"], "pass")

    def test_dirty_aware_worktree_apply_drift_guard_and_discard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            _init_git_repo(repo)
            # 主目录先产生未提交脏改动和未跟踪文件
            (repo / "core.py").write_text("def calc(x):\n    return x + 10  # user WIP\n", encoding="utf-8")
            (repo / "wip_note.txt").write_text("user untracked wip\n", encoding="utf-8")

            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")
            peer_drv = _RecordingDriver(
                "codex",
                [{"summary": "在用户 WIP 基础上追加优化", "changes_made": ["core.py", "helper.py"], "checks_run": [], "caveats": ""}],
                write_file_on_rw=("helper.py", "def helper():\n    return 42\n"),
            )
            svc = BridgeService(host_runtime="antigravity", paths=paths, codex_driver=peer_drv)

            # 1. include_dirty=True：worktree 应包含用户的 WIP 改动，但 changeset 只报告对端新增的 helper.py！
            wt = svc.peer_try_in_worktree(repo, "新增 helper.py", target_runtime="codex", include_dirty=True)
            wt_path = Path(wt["worktree_path"])
            self.assertIn("user WIP", (wt_path / "core.py").read_text(encoding="utf-8"))
            self.assertEqual((wt_path / "wip_note.txt").read_text(encoding="utf-8"), "user untracked wip\n")
            self.assertEqual(wt["changeset"]["modified_or_added"], ["helper.py"])
            self.assertFalse((repo / "helper.py").exists())  # 主目录毫发无损

            # 2. 若主目录发生漂移，未传 force 时 apply 必须拦截
            (repo / "core.py").write_text("def calc(x):\n    return x + 99  # drifted\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                svc.peer_try_in_worktree(repo, action="apply", exchange_id=wt["exchange_id"], force=False)

            # 3. 显式 force=True 应生成 0600 备份补丁并安全合入 helper.py + 自动清理 worktree
            applied = svc.peer_try_in_worktree(repo, action="apply", exchange_id=wt["exchange_id"], force=True, cleanup=True)
            self.assertTrue(applied["applied"])
            self.assertEqual(applied["applied_files"], ["helper.py"])
            self.assertTrue((repo / "helper.py").is_file())
            self.assertFalse(wt_path.exists())
            backup_p = Path(applied["backup_patch"])
            self.assertTrue(backup_p.is_file())
            self.assertEqual(stat.S_IMODE(backup_p.stat().st_mode), 0o600)

            # 4. 验证超期孤儿 worktree 自动回收
            stale_dir = paths.worktrees_dir / "stale-orphan"
            stale_dir.mkdir(parents=True, exist_ok=True)
            old_ts = time.time() - 100 * 3600
            os.utime(stale_dir, (old_ts, old_ts))
            self.assertGreaterEqual(cleanup_stale_worktrees(paths.worktrees_dir, max_age_hours=72.0), 1)
            self.assertFalse(stale_dir.exists())

    def test_zero_copy_wal_direct_read_with_active_uncheckpointed_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "ws"
            ws.mkdir()
            paths = BridgePaths.detect(home=root, codex_dir=root / ".codex", ledger_dir=root / "state")
            paths.codex_dir.mkdir(parents=True)

            # 创建带活跃未 checkpoint WAL 的 Codex 库（模拟运行中的 Codex Desktop）
            s_conn = sqlite3.connect(paths.codex_dir / "state_5.sqlite")
            s_conn.execute("PRAGMA journal_mode=WAL;")
            s_conn.execute("PRAGMA wal_autocheckpoint=0;")
            s_conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, name TEXT, title TEXT, cwd TEXT, updated_at REAL, archived INT, thread_source TEXT)")
            s_conn.execute("INSERT INTO threads VALUES ('t-wal', 'WAL活跃线程', '', ?, ?, 0, 'user')", (str(ws), time.time()))
            s_conn.commit()

            h_conn = sqlite3.connect(paths.codex_dir / "thread_history_1.sqlite")
            h_conn.execute("PRAGMA journal_mode=WAL;")
            h_conn.execute("PRAGMA wal_autocheckpoint=0;")
            h_conn.execute("CREATE TABLE thread_items (thread_id TEXT, item_type TEXT, item_json TEXT, rollout_ordinal INT, created_at_ms INT)")
            for i in range(1, 51):
                h_conn.execute(
                    "INSERT INTO thread_items VALUES ('t-wal', 'userMessage', ?, ?, ?)",
                    (json.dumps({"type": "userMessage", "content": [{"type": "text", "text": f"第 {i} 轮消息"}]}), i, int(time.time() * 1000) + i),
                )
            h_conn.commit()

            try:
                wal_file = paths.codex_dir / "thread_history_1.sqlite-wal"
                self.assertTrue(wal_file.is_file() and wal_file.stat().st_size > 0)
                # 确认直读路径完全不调用 shutil.copy2
                with mock.patch("threadline.readers.shutil.copy2", side_effect=AssertionError("不应该整库复制到 /tmp")):
                    snap = latest_session_snapshot(paths, "codex", ws, max_turns=5)
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertEqual(snap.session_id, "t-wal")
                self.assertEqual(len(snap.turns), 5)
                self.assertIn("第 50 轮消息", snap.turns[-1].text)
            finally:
                s_conn.close()
                h_conn.close()


if __name__ == "__main__":
    unittest.main()
