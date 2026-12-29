"""全面验证 Threadline v5 前店后厂双层监工引擎：
1. AST 符号级切片与跨文件调用点检索（解决大文件第 1 行硬截断盲区）；
2. peer_delegate 5+3 施工契约 + 第 1 层 Seatbelt 硬门禁（verify_cmds / 文件越界 / 原样锁死文案）自动打回修绿 + 第 2 层 peer_iterate 预算控制；
3. 智能熔断（架构 pushback 熔断 + 连续相同报错无进展熔断）；
4. Git 水合虚拟环境软链（.venv 只读保护）+ 非 Git 简历目录 APFS 隔离区 + prose 纯原稿模式 + 0600 逐文件 undo；
5. 多单并行文件交集雷达、多单在途 latest 防串拦截、以及先后合入时的“沙箱预追平 + 合体测试”；
6. >24h 过期探测缓存 <50ms 秒回 SWR、独立后台 Worker 子进程与死 PID 自愈、以及 install_local_mcp.py always_on 规则头。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from threadline.ast_slicer import build_smart_context_slices
from threadline.config import BridgePaths, atomic_write_private_json
from threadline.drivers import AgyBridgeDriver, DriverStatus, PeerRunResult
from threadline.service import BridgeService


REPO_ROOT = Path(__file__).resolve().parents[1]


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    # 预览测试会逐文件比较此仓库，基线提交的维护不能与快照并发。
    subprocess.run(["git", "config", "--local", "maintenance.autoDetach", "false"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "v5@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "V5"], cwd=str(repo), check=True)
    (repo / "AGENTS.md").write_text("# 项目红线\n- 所有落盘函数必须保持 0600 权限。\n", encoding="utf-8")
    (repo / "service_mod.py").write_text(
        'GREETING = "保留人味的提示语"\n\n'
        "def compute_total(items):\n"
        "    return sum(items)\n",
        encoding="utf-8",
    )
    (repo / "test_service_mod.py").write_text(
        "import unittest\nfrom service_mod import GREETING, compute_total\n\n"
        "class ServiceTest(unittest.TestCase):\n"
        "    def test_sum(self):\n"
        "        self.assertEqual(compute_total([1, 2, 3]), 6)\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


class _ScriptedSandboxDriver:
    """可编程沙箱驱动：按调用轮次在给定隔离工作目录内真实读写文件并返回对应响应。"""

    def __init__(self, runtime: str, step_handlers):
        self.runtime = runtime
        self.label = f"Scripted-{runtime}"
        self.step_handlers = list(step_handlers)
        self.calls: list[dict] = []

    def probe(self, *, force_refresh: bool = False) -> DriverStatus:
        del force_refresh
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
            default_model=f"{self.runtime}-v5",
            models=[f"{self.runtime}-v5"],
            capabilities={
                "session_read": True,
                "native_resume": True,
                "structured_schema": True,
                "ro_sandbox": True,
                "rw_sandbox": True,
            },
            hint="ok",
        )

    def invoke(self, **kwargs) -> PeerRunResult:
        self.calls.append(kwargs)
        idx = min(len(self.calls) - 1, len(self.step_handlers) - 1)
        ws = Path(kwargs["workspace"])
        resume_id = kwargs.get("resume_session_id") or ""
        out = self.step_handlers[idx](ws, kwargs)
        if isinstance(out, str):
            raw_text = out
            structured = {"output_mode": "prose", "summary": out.splitlines()[0][:120], "prose": out}
        else:
            structured = out
            raw_text = json.dumps(out, ensure_ascii=False)
        return PeerRunResult(
            runtime=self.runtime,
            model=kwargs.get("model") or f"{self.runtime}-v5",
            sandbox_mode=kwargs.get("sandbox", "read-only"),
            session_id=resume_id or f"sess-{self.runtime}-1",
            structured=structured,
            raw_text=raw_text,
            evidence=[{"tool": "edit_file", "path": str(ws)}],
            duration_ms=15,
            resumed_from=resume_id,
        )


class ThreadlineV5SupervisedDelegationTest(unittest.TestCase):
    def test_ast_smart_slicer_captures_deep_symbol_and_callers_beyond_head_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "big_repo"
            _init_git_repo(repo)
            # 构造一个 650 行的大文件，关键目标函数放在第 560 行（远超旧版硬截断位置）
            filler = "\n".join(f"def padding_func_{i}(x):\n    return x + {i}\n" for i in range(180))
            big_code = (
                "class CoreEngine:\n"
                "    def bootstrap(self):\n"
                "        return True\n\n"
                + filler
                + "\n\ndef critical_tail_router(payload: dict) -> str:\n"
                "    return payload.get('route', 'default_tail_target')\n"
            )
            (repo / "huge_engine.py").write_text(big_code, encoding="utf-8")
            (repo / "caller_api.py").write_text(
                "from huge_engine import critical_tail_router\n\n"
                "def handle(req):\n"
                "    return critical_tail_router(req)\n",
                encoding="utf-8",
            )

            slices_txt, manifest = build_smart_context_slices(
                repo,
                must_reuse=["huge_engine.py:critical_tail_router"],
                git_root=repo,
                home=root,
                max_total_chars=12000,
                max_file_chars=7000,
            )
            self.assertEqual(manifest[0]["mode"], "ast_smart_slice")
            self.assertIn("[符号/结构大纲]", slices_txt)
            self.assertIn("class CoreEngine", slices_txt)
            self.assertIn("def critical_tail_router(payload: dict) -> str:", slices_txt)
            self.assertIn("default_tail_target", slices_txt)
            # 同时自动索引出 caller_api.py 中的跨文件调用行
            self.assertIn("caller_api.py:", slices_txt)

    def test_delegate_tier1_auto_bounce_tier2_iterate_budget_and_apply_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            _init_git_repo(repo)
            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")

            # 第 1 轮：Codex 故意犯 3 个错（测试断言算错、篡改了锁死文案、越界碰了 AGENTS.md）
            def _round1_buggy(ws: Path, _kw: dict) -> dict:
                (ws / "service_mod.py").write_text(
                    'GREETING = "被改坏的干巴工程师文案"\n\n'
                    "def compute_total(items):\n"
                    "    return sum(items) + 999\n",
                    encoding="utf-8",
                )
                (ws / "AGENTS.md").write_text("越界篡改\n", encoding="utf-8")
                return {
                    "summary": "初版实现",
                    "changes_made": ["service_mod.py"],
                    "tests_added_or_run": ["test_service_mod.py"],
                    "assumptions": ["空列表返回 0"],
                    "pushback": "",
                    "caveats": "",
                }

            # 第 2 轮（被第 1 层硬门禁自动 resume 打回）：回滚越界文件、恢复锁死文案、修好代码让真实 unittest 跑绿
            def _round2_fixed(ws: Path, kw: dict) -> dict:
                assert kw.get("resume_session_id") == "sess-codex-1"
                assert "保留人味的提示语" in kw["prompt"]
                assert "AGENTS.md" in kw["prompt"]
                subprocess.run(["git", "checkout", "--", "AGENTS.md"], cwd=str(ws), check=True)
                (ws / "service_mod.py").write_text(
                    'GREETING = "保留人味的提示语"\n\n'
                    "def compute_total(items):\n"
                    "    return sum(x for x in items if x > 0)\n",
                    encoding="utf-8",
                )
                (ws / "test_service_mod.py").write_text(
                    "import unittest\nfrom service_mod import GREETING, compute_total\n\n"
                    "class ServiceTest(unittest.TestCase):\n"
                    "    def test_positive_sum(self):\n"
                    "        self.assertEqual(compute_total([1, -5, 2, 3]), 6)\n\n"
                    "if __name__ == '__main__':\n"
                    "    unittest.main()\n",
                    encoding="utf-8",
                )
                return {
                    "summary": "过滤负数求和并恢复锁死文案",
                    "changes_made": ["service_mod.py", "test_service_mod.py"],
                    "tests_added_or_run": ["test_positive_sum"],
                    "assumptions": ["忽略 <=0 元素，但尚未处理 None 输入"],
                    "pushback": "",
                    "caveats": "",
                }

            # 第 3 轮（Antigravity 主脑第 2 层方案核验发现漏了 None 处理，调用 peer_iterate(is_auto_review=True)）
            def _round3_tier2_polish(ws: Path, kw: dict) -> dict:
                assert kw.get("resume_session_id") == "sess-codex-1"
                (ws / "service_mod.py").write_text(
                    'GREETING = "保留人味的提示语"\n\n'
                    "def compute_total(items):\n"
                    "    return sum(x for x in (items or []) if isinstance(x, (int, float)) and x > 0)\n",
                    encoding="utf-8",
                )
                (ws / "test_service_mod.py").write_text(
                    "import unittest\nfrom service_mod import GREETING, compute_total\n\n"
                    "class ServiceTest(unittest.TestCase):\n"
                    "    def test_positive_sum_and_none(self):\n"
                    "        self.assertEqual(compute_total([1, -5, None, 2, 3]), 6)\n"
                    "        self.assertEqual(compute_total(None), 0)\n\n"
                    "if __name__ == '__main__':\n"
                    "    unittest.main()\n",
                    encoding="utf-8",
                )
                return {
                    "summary": "补齐 None 安全处理与单测",
                    "changes_made": ["service_mod.py", "test_service_mod.py"],
                    "tests_added_or_run": ["test_positive_sum_and_none"],
                    "assumptions": [],
                    "pushback": "",
                    "caveats": "",
                }

            codex_drv = _ScriptedSandboxDriver("codex", [_round1_buggy, _round2_fixed, _round3_tier2_polish])
            svc = BridgeService(host_runtime="antigravity", paths=paths, codex_driver=codex_drv)

            res1 = svc.peer_delegate(
                repo,
                "将 compute_total 改为仅统计正数之和，处理空值",
                task_slug="pos-sum",
                touch_files=["service_mod.py", "test_service_mod.py"],
                forbidden_files=["AGENTS.md"],
                verbatim_locks=["保留人味的提示语"],
                verify_cmds=[f"{sys.executable} -B -m unittest test_service_mod.py"],
                auto_fix_rounds=2,
            )
            self.assertEqual(res1["executed_by"], "codex")
            self.assertEqual(res1["status"], "ready")
            self.assertTrue(res1["gate_report"]["passed"])
            self.assertEqual(res1["auto_fix_used"], 1)
            self.assertEqual(res1["remaining_auto_fix_budget"], 1)
            self.assertIn("AGENTS.md", codex_drv.calls[0]["prompt"])  # 实时 AGENTS.md 自动注入
            # 主工作区在点头合入前必须 100% 未被修改
            self.assertIn("return sum(items)", (repo / "service_mod.py").read_text(encoding="utf-8"))

            # 第 2 层主脑自动复核打回（消耗最后 1 次自动返工额度）
            res2 = svc.peer_iterate(
                repo,
                "请一并兼容 items 为 None 或元素含 None 的情况并补断言",
                task_slug="pos-sum",
                is_auto_review=True,
            )
            self.assertTrue(res2["gate_report"]["passed"])
            self.assertTrue(res2["native_session_resumed"])
            self.assertEqual(res2["auto_fix_used"], 2)
            self.assertEqual(res2["remaining_auto_fix_budget"], 0)

            # 自动额度耗尽后，若主脑仍试图 is_auto_review=True 自动打回，必须硬拦截交回用户决定
            with self.assertRaises(ValueError):
                svc.peer_iterate(repo, "再次自动打回", task_slug="pos-sum", is_auto_review=True)

            # 用户点头合入 -> 0600 备份落盘 -> 一键 undo 精确恢复原状
            applied = svc.peer_apply(repo, action="apply", task_slug="pos-sum")
            self.assertTrue(applied["applied"])
            self.assertIn("isinstance(x, (int, float))", (repo / "service_mod.py").read_text(encoding="utf-8"))
            bundle_manifest = Path(applied["undo_bundle_path"]) / "manifest.json"
            self.assertEqual(stat.S_IMODE(bundle_manifest.stat().st_mode), 0o600)

            undone = svc.peer_apply(repo, action="undo", task_slug="pos-sum")
            self.assertTrue(undone["undone"])
            self.assertIn("return sum(items)", (repo / "service_mod.py").read_text(encoding="utf-8"))

    def test_circuit_breaker_stops_immediately_on_pushback_or_identical_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            _init_git_repo(repo)
            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")

            # 场景 A：Codex 明确提出架构安全反驳 pushback -> 第 1 轮即熔断，绝不盲目打回覆盖
            pushback_drv = _ScriptedSandboxDriver(
                "codex",
                [
                    lambda _ws, _kw: {
                        "summary": "发现方案破坏幂等锁",
                        "changes_made": [],
                        "tests_added_or_run": [],
                        "assumptions": [],
                        "pushback": "直接移除事务锁会导致并发写损坏 SQLite，请确认是否改用读写分离锁。",
                        "caveats": "",
                    }
                ],
            )
            svc_a = BridgeService(host_runtime="antigravity", paths=paths, codex_driver=pushback_drv)
            r_pb = svc_a.peer_delegate(
                repo,
                "移除事务锁",
                task_slug="pb-test",
                touch_files=["service_mod.py"],
                auto_fix_rounds=2,
            )
            self.assertEqual(len(pushback_drv.calls), 1)
            self.assertEqual(r_pb["gate_report"]["circuit_breaker"], "architectural_pushback")
            svc_a.peer_apply(repo, action="discard", task_slug="pb-test")

            # 场景 B：连续两轮报完全相同的错误签名 -> 提前熔断不傻跑第 3 轮
            same_err_drv = _ScriptedSandboxDriver(
                "codex",
                [
                    lambda ws, _kw: (
                        (ws / "service_mod.py").write_text("GREETING='保留人味的提示语'\ndef compute_total(items): return -1\n", encoding="utf-8"),
                        {"summary": "s1", "changes_made": ["service_mod.py"], "tests_added_or_run": [], "assumptions": [], "pushback": "", "caveats": ""},
                    )[1],
                    lambda ws, _kw: (
                        (ws / "service_mod.py").write_text("GREETING='保留人味的提示语'\ndef compute_total(items): return -1\n", encoding="utf-8"),
                        {"summary": "s2", "changes_made": ["service_mod.py"], "tests_added_or_run": [], "assumptions": [], "pushback": "", "caveats": ""},
                    )[1],
                ],
            )
            svc_b = BridgeService(host_runtime="antigravity", paths=paths, codex_driver=same_err_drv)
            r_same = svc_b.peer_delegate(
                repo,
                "测试重复错误熔断",
                task_slug="same-err",
                touch_files=["service_mod.py"],
                verify_cmds=[f"{sys.executable} -B -m unittest test_service_mod.py"],
                auto_fix_rounds=3,
            )
            self.assertEqual(len(same_err_drv.calls), 2)
            self.assertEqual(r_same["gate_report"]["circuit_breaker"], "identical_error_no_progress")

    def test_hydrated_venv_and_non_git_resume_prose_staging_apply_and_undo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # 1. 验证 Git 仓自动挂载 .venv 只读软链，verify_cmds 可直接调用 .venv/bin 内工具且不报错、不误删主目录 .venv
            repo = root / "hydrated_repo"
            _init_git_repo(repo)
            venv_bin = repo / ".venv" / "bin"
            venv_bin.mkdir(parents=True)
            custom_runner = venv_bin / "my_venv_check"
            custom_runner.write_text("#!/bin/sh\npython3 -B -m unittest test_service_mod.py\n", encoding="utf-8")
            custom_runner.chmod(0o755)

            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")
            codex_drv = _ScriptedSandboxDriver(
                "codex",
                [
                    lambda ws, _kw: (
                        (ws / "service_mod.py").write_text(
                            'GREETING = "保留人味的提示语"\n\ndef compute_total(items):\n    return int(sum(items))\n',
                            encoding="utf-8",
                        ),
                        {"summary": "使用水合虚拟环境校验通过", "changes_made": ["service_mod.py"], "tests_added_or_run": ["my_venv_check"], "assumptions": [], "pushback": "", "caveats": ""},
                    )[1]
                ],
            )
            svc_agy = BridgeService(host_runtime="antigravity", paths=paths, codex_driver=codex_drv)
            hyd = svc_agy.peer_delegate(
                repo,
                "在水合虚拟环境中运行自定义检查工具",
                task_slug="venv-hyd",
                touch_files=["service_mod.py"],
                verify_cmds=["my_venv_check"],
            )
            self.assertEqual(hyd["hydrated_deps"], [".venv"])
            self.assertTrue(hyd["gate_report"]["passed"])
            svc_agy.peer_apply(repo, action="discard", task_slug="venv-hyd")
            self.assertTrue(custom_runner.is_file())  # 丢弃隔离沙箱绝不损伤主目录真实 .venv

            # 2. 验证非 Git 文件夹（简历润色场景）+ output_mode='prose' 从 Codex 自动路由至 Antigravity 无 JSON 束缚改写 + undo
            resume_dir = root / "我的简历目录"
            resume_dir.mkdir()
            orig_resume = "# 个人简历\n\n- 负责后端服务重构，赋能业务抓手。\n"
            (resume_dir / "resume.md").write_text(orig_resume, encoding="utf-8")

            polished_resume = "# 个人简历\n\n- 独立主导交易与研报归档后端重构，将单次同步耗时从 11 秒压至 25 毫秒。\n"

            def _agy_prose_writer(ws: Path, kw: dict) -> str:
                assert kw.get("schema") is None  # 纯原稿通道零 JSON Schema 镣铐
                (ws / "resume.md").write_text(polished_resume, encoding="utf-8")
                return "已去掉空洞套话，改为具体耗时与业务结果锚点。\n\n" + polished_resume

            agy_drv = _ScriptedSandboxDriver("antigravity", [_agy_prose_writer])
            svc_from_codex = BridgeService(
                host_runtime="codex",
                paths=paths,
                drivers={"codex": codex_drv, "antigravity": agy_drv},
            )
            p_res = svc_from_codex.peer_delegate(
                resume_dir,
                "把简历经历改得耐读、像真人写的，删掉赋能和抓手",
                task_slug="resume-v1",
                touch_files=["resume.md"],
                output_mode="prose",
            )
            self.assertEqual(p_res["executed_by"], "antigravity")
            self.assertEqual(p_res["sandbox_kind"], "apfs_staging")
            self.assertIn("25 毫秒", p_res["changeset"]["diff_excerpt"])
            self.assertEqual((resume_dir / "resume.md").read_text(encoding="utf-8"), orig_resume)

            ap_res = svc_from_codex.peer_apply(resume_dir, action="apply", task_slug="resume-v1")
            self.assertTrue(ap_res["applied"])
            self.assertEqual((resume_dir / "resume.md").read_text(encoding="utf-8"), polished_resume)

            # 若用户在合入后又亲手改了 resume.md，默认 undo 必须保护用户手改不被静默冲掉
            (resume_dir / "resume.md").write_text(polished_resume + "\n- 手工补充奖项\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                svc_from_codex.peer_apply(resume_dir, action="undo", task_slug="resume-v1", force=False)

            un_res = svc_from_codex.peer_apply(resume_dir, action="undo", task_slug="resume-v1", force=True)
            self.assertTrue(un_res["undone"])
            self.assertEqual((resume_dir / "resume.md").read_text(encoding="utf-8"), orig_resume)

    def test_parallel_overlap_radar_latest_disambiguation_and_pre_rebase_combined_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "parallel_repo"
            _init_git_repo(repo)
            (repo / "mod_a.py").write_text("def step_a():\n    return 10\n", encoding="utf-8")
            (repo / "mod_b.py").write_text("from mod_a import step_a\n\ndef step_b():\n    return step_a() + 5\n", encoding="utf-8")
            (repo / "test_ab.py").write_text(
                "import unittest\nfrom mod_b import step_b\n\n"
                "class ABTest(unittest.TestCase):\n"
                "    def test_ab(self):\n"
                "        self.assertGreater(step_b(), 0)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add a and b"], cwd=str(repo), check=True)

            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")

            # 工单 A 修改 mod_a.py；工单 B 修改 mod_b.py
            drv = _ScriptedSandboxDriver(
                "codex",
                [
                    lambda ws, _kw: (
                        (ws / "mod_a.py").write_text("def step_a():\n    return 20\n", encoding="utf-8"),
                        {"summary": "A 升级为 20", "changes_made": ["mod_a.py"], "tests_added_or_run": ["test_ab.py"], "assumptions": [], "pushback": "", "caveats": ""},
                    )[1],
                    lambda ws, _kw: (
                        (ws / "mod_b.py").write_text("from mod_a import step_a\n\ndef step_b():\n    return step_a() * 2\n", encoding="utf-8"),
                        {"summary": "B 升级为乘 2", "changes_made": ["mod_b.py"], "tests_added_or_run": ["test_ab.py"], "assumptions": [], "pushback": "", "caveats": ""},
                    )[1],
                ],
            )
            svc = BridgeService(host_runtime="antigravity", paths=paths, codex_driver=drv)

            svc.peer_delegate(
                repo,
                "升级 mod_a",
                task_slug="feat-a",
                touch_files=["mod_a.py"],
                verify_cmds=[f"{sys.executable} -B -m unittest test_ab.py"],
            )
            # 试图再派一张重叠改 mod_a.py 的并行单 -> 必须被冲突雷达拦截
            with self.assertRaises(ValueError):
                svc.peer_delegate(repo, "冲突改 mod_a", task_slug="feat-a-clash", touch_files=["mod_a.py"])

            # 派发不重叠的并行单 feat-b -> 放行
            svc.peer_delegate(
                repo,
                "升级 mod_b",
                task_slug="feat-b",
                touch_files=["mod_b.py"],
                verify_cmds=[f"{sys.executable} -B -m unittest test_ab.py"],
            )

            # 两张活跃单并存时，调用含糊 latest 必须拒绝并列出 feat-a 与 feat-b
            with self.assertRaises(ValueError) as ctx:
                svc.peer_apply(repo, action="apply", task_slug="latest")
            self.assertIn("feat-a", str(ctx.exception))
            self.assertIn("feat-b", str(ctx.exception))

            # 先合入 feat-a（此时主目录 mod_a.py 已变）
            ap_a = svc.peer_apply(repo, action="apply", task_slug="feat-a")
            self.assertTrue(ap_a["applied"])
            self.assertFalse(ap_a["pre_rebased"])

            # 再合入 feat-b：自动触发沙箱预追平（把 feat-a 的 mod_a.py 同步进 feat-b 沙箱）并跑绿合体单测！
            ap_b = svc.peer_apply(repo, action="apply", task_slug="feat-b")
            self.assertTrue(ap_b["applied"])
            self.assertTrue(ap_b["pre_rebased"])
            self.assertEqual(ap_b["main_drifted_files"], ["mod_a.py"])
            self.assertTrue(ap_b["combined_verify_report"]["passed"])
            self.assertIn("return 20", (repo / "mod_a.py").read_text(encoding="utf-8"))
            self.assertIn("step_a() * 2", (repo / "mod_b.py").read_text(encoding="utf-8"))

    def test_expired_24h_cache_instant_swr_orphan_job_reconcile_and_always_on_rule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")

            # 1. 构造慢速 fake_agy（若前台阻塞需耗时 0.8 秒），并写入 72 小时前的过期磁盘缓存
            fake_agy = root / "slow_agy.py"
            fake_agy.write_text(
                "#!/usr/bin/env python3\nimport sys, time\n"
                "if 'models' in sys.argv:\n"
                "    time.sleep(0.8)\n"
                "    print('gemini-4-carbon-high\\tCarbon High')\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o700)
            resolved = fake_agy.resolve()
            disk_key = f"{resolved}|{resolved.stat().st_mtime_ns}"
            atomic_write_private_json(
                paths.probe_cache_file,
                {"agy_models": {disk_key: {"ts": time.time() - 72 * 3600, "models": ["gemini-4-carbon-high"]}}},
            )
            ad = AgyBridgeDriver(paths, executable=fake_agy, skip_codesign=True)
            t0 = time.perf_counter()
            models = ad.discover_models(fake_agy, force_refresh=False)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(models, ["gemini-4-carbon-high"])
            self.assertLess(elapsed_ms, 120.0, f"超过 24h 的缓存仍应毫秒级返回旧快照，实际耗时 {elapsed_ms:.1f}ms")

            # 2. 验证后台任务记录的独立 worker_pid 若已死亡，peer_jobs 查询时自动自愈收敛为 failed 防僵尸单
            ws = root / "ws"
            ws.mkdir()
            svc = BridgeService(
                host_runtime="antigravity",
                paths=paths,
                codex_driver=_ScriptedSandboxDriver("codex", [lambda _w, _k: {}]),
            )
            dead_job = svc.ledger.create_job(
                workspace=ws,
                kind="delegate",
                source_runtime="antigravity",
                target_runtime="codex",
                task="模拟宿主重启后孤儿死进程",
                task_slug="dead-worker",
                status="running",
                stage="driver_round_1",
                worker_pid=999991,
            )
            inspected = svc.peer_jobs(ws, action="get", job_id=dead_job["job_id"])
            self.assertEqual(inspected["status"], "failed")
            self.assertEqual(inspected["error"]["code"], "worker_terminated")

            # 3. 验证父工作区只读感知嵌套子 Git 仓库脉冲 + install_local_mcp.py 包含 trigger: always_on
            child_repo = ws / "sub_afr"
            _init_git_repo(child_repo)
            svc_child = BridgeService(
                host_runtime="antigravity",
                paths=paths,
                codex_driver=_ScriptedSandboxDriver(
                    "codex",
                    [lambda w, _k: ((w / "service_mod.py").write_text("GREETING='保留人味的提示语'\ndef compute_total(x): return 1\n", encoding="utf-8"), {"summary": "子仓活跃工单", "changes_made": ["service_mod.py"], "tests_added_or_run": [], "assumptions": [], "pushback": "", "caveats": ""})[1]],
                ),
            )
            svc_child.peer_delegate(child_repo, "子仓在途施工", task_slug="child-task", touch_files=["service_mod.py"])
            parent_status = svc.bridge_status(ws)
            self.assertEqual(len(parent_status["child_repositories"]), 1)
            self.assertEqual(parent_status["child_repositories"][0]["rel_path"], "sub_afr")
            self.assertEqual(parent_status["child_repositories"][0]["active_delegations_count"], 1)

            install_src = (REPO_ROOT / "scripts" / "install_local_mcp.py").read_text(encoding="utf-8")
            self.assertIn("trigger: always_on", install_src)

            # 4. 验证生产态脱离父进程的独立后台 Worker 子进程（start_new_session=True）端到端落账与阶段心跳日志
            fake_codex = root / "fake_bg_codex.py"
            fake_codex.write_text(
                "#!/usr/bin/env python3\nimport json, pathlib, sys\n"
                "_ = sys.stdin.read()\n"
                "pathlib.Path('note.txt').write_text('detached-ok\\n', encoding='utf-8')\n"
                "out_p = sys.argv[sys.argv.index('-o') + 1]\n"
                "payload = {'summary':'独立进程完成','changes_made':['note.txt'],'tests_added_or_run':[],'assumptions':[],'pushback':'','caveats':''}\n"
                "open(out_p, 'w').write(json.dumps(payload))\n"
                "print(json.dumps({'type':'thread.started','thread_id':'th-bg-1'}))\n"
                "print(json.dumps({'type':'turn.completed'}))\n",
                encoding="utf-8",
            )
            fake_codex.chmod(0o700)
            (root / ".codex").mkdir(parents=True, exist_ok=True)
            (root / ".codex" / "auth.json").write_text("{}", encoding="utf-8")

            old_exe_env = os.environ.get("THREADLINE_CODEX_EXECUTABLE")
            os.environ["THREADLINE_CODEX_EXECUTABLE"] = str(fake_codex)
            try:
                prod_svc = BridgeService(host_runtime="antigravity", paths=paths)
                bg_ws = root / "bg_non_git"
                bg_ws.mkdir()
                (bg_ws / "note.txt").write_text("init\n", encoding="utf-8")
                bg_ticket = prod_svc.peer_delegate(
                    bg_ws,
                    "在独立后台进程更新 note.txt",
                    task_slug="bg-detached",
                    touch_files=["note.txt"],
                    background=True,
                    target_runtime="codex",
                )
                self.assertTrue(bg_ticket["detached"])
                self.assertGreater(bg_ticket["worker_pid"], 0)
                finished = prod_svc.peer_jobs(bg_ws, action="get", job_id=bg_ticket["job_id"], wait_sec=10)
                self.assertEqual(finished["status"], "completed", f"detached worker failed: {finished}")
                self.assertTrue(len(finished["recent_events"]) >= 2)
                ap_bg = prod_svc.peer_apply(bg_ws, action="apply", task_slug="bg-detached")
                self.assertTrue(ap_bg["applied"])
                self.assertEqual((bg_ws / "note.txt").read_text(encoding="utf-8"), "detached-ok\n")
            finally:
                if old_exe_env is None:
                    os.environ.pop("THREADLINE_CODEX_EXECUTABLE", None)
                else:
                    os.environ["THREADLINE_CODEX_EXECUTABLE"] = old_exe_env

    def test_peer_elevate_visual_bounce_backend_auto_coop_and_zero_garbage_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "web_app"
            ws.mkdir()
            (ws / "index.html").write_text("<div style='width:1400px'>raw_flag: true</div>\n", encoding="utf-8")
            (ws / "api.py").write_text("def get_payload():\n    return {'today': 30, 'yesterday': 120}\n", encoding="utf-8")
            (ws / "test_api.py").write_text(
                "import unittest\nfrom api import get_payload\n\n"
                "class ApiTest(unittest.TestCase):\n"
                "    def test_payload(self):\n"
                "        self.assertIn('today', get_payload())\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n",
                encoding="utf-8",
            )
            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")

            probe_calls: list[str] = []

            def _fake_visual_probe(exec_cwd: Path, *, shots_dir: Path, prefix: str, **_kw):
                probe_calls.append(prefix)
                shots_dir.mkdir(parents=True, exist_ok=True)
                d_png = shots_dir / f"{prefix}_desktop.png"
                m_png = shots_dir / f"{prefix}_mobile.png"
                d_png.write_bytes(b"PNG-D")
                m_png.write_bytes(b"PNG-M")
                html_now = (exec_cwd / "index.html").read_text(encoding="utf-8")
                if prefix == "before":
                    return {
                        "captured": True,
                        "passed": False,
                        "issues": ["手机窄屏(390x844)出现横向溢出 (+1010px)"],
                        "desktop": {"overflow_px": 120, "visible_interactives": 1, "unlabeled_interactives": 1},
                        "mobile": {"overflow_px": 1010, "clipped_controls": 1},
                        "reduced_motion_ok": True,
                        "screenshots": [str(d_png), str(m_png)],
                    }
                # 第 1 次 after 模拟仍残留一条控制台报错，验证自动 resume 打回修补
                if "BROKEN_CONSOLE" in html_now:
                    return {
                        "captured": True,
                        "passed": False,
                        "issues": ["控制台存在 1 条 JS 报错：ReferenceError: missingFmt"],
                        "desktop": {"overflow_px": 0},
                        "mobile": {"overflow_px": 0},
                        "reduced_motion_ok": True,
                        "screenshots": [str(d_png), str(m_png)],
                    }
                return {
                    "captured": True,
                    "passed": True,
                    "issues": [],
                    "desktop": {"overflow_px": 0},
                    "mobile": {"overflow_px": 0},
                    "reduced_motion_ok": True,
                    "screenshots": [str(d_png), str(m_png)],
                }

            # Antigravity 首轮接管：看真图重构界面并提出 1 条后端配合请求（但故意留一个 BROKEN_CONSOLE 触发第 2 轮视觉自修）
            def _agy_round1(sb_ws: Path, kw: dict) -> dict:
                assert len(kw.get("image_paths") or ()) == 2
                assert "静止画面定主次" in kw["prompt"]
                (sb_ws / "index.html").write_text("<main class='card'>耗时下降 75% <!-- BROKEN_CONSOLE --></main>\n", encoding="utf-8")
                return {
                    "ux_diagnosis": ["首屏 1400px 固定宽导致窄屏溢出", "直接暴露 raw_flag 且未替用户代算降幅"],
                    "elevation_summary": "改为响应式摘要卡片并请求后端补充 delta_pct",
                    "changes_made": ["index.html"],
                    "backend_coop_requests": ["请在 api.py 的 get_payload 返回字典中新增 delta_pct=-75 字段并补断言"],
                    "caveats": "",
                }

            def _agy_round2_fix_js(sb_ws: Path, kw: dict) -> dict:
                assert kw.get("resume_session_id") == "sess-antigravity-1"
                assert "ReferenceError: missingFmt" in kw["prompt"]
                (sb_ws / "index.html").write_text("<main class='card'>今日耗时 30ms（较昨日下降 75%）</main>\n", encoding="utf-8")
                return {
                    "ux_diagnosis": ["已消除 JS 控制台异常"],
                    "elevation_summary": "完成响应式卡片与零报错校验",
                    "changes_made": ["index.html"],
                    "backend_coop_requests": [],
                    "caveats": "",
                }

            # Codex 在同一隔离沙箱自动响应 Antigravity 的后端配合请求
            def _codex_coop(sb_ws: Path, kw: dict) -> dict:
                assert "delta_pct" in kw["prompt"]
                (sb_ws / "api.py").write_text(
                    "def get_payload():\n    return {'today': 30, 'yesterday': 120, 'delta_pct': -75}\n",
                    encoding="utf-8",
                )
                (sb_ws / "test_api.py").write_text(
                    "import unittest\nfrom api import get_payload\n\n"
                    "class ApiTest(unittest.TestCase):\n"
                    "    def test_payload(self):\n"
                    "        self.assertEqual(get_payload()['delta_pct'], -75)\n\n"
                    "if __name__ == '__main__':\n"
                    "    unittest.main()\n",
                    encoding="utf-8",
                )
                return {
                    "summary": "已补充 delta_pct 字段与单测",
                    "changes_made": ["api.py", "test_api.py"],
                    "tests_added_or_run": ["test_api.py"],
                    "assumptions": [],
                    "pushback": "",
                    "caveats": "",
                }

            agy_drv = _ScriptedSandboxDriver("antigravity", [_agy_round1, _agy_round2_fix_js])
            agy_drv.capabilities = {**agy_drv.probe().capabilities, "image_input": True}
            codex_drv = _ScriptedSandboxDriver("codex", [_codex_coop])

            svc_codex = BridgeService(
                host_runtime="codex",
                paths=paths,
                drivers={"codex": codex_drv, "antigravity": agy_drv},
                visual_probe_fn=_fake_visual_probe,
            )

            elv = svc_codex.peer_elevate(
                ws,
                "界面太糙太工程师化，窄屏撑破且没替用户算好变化幅度",
                task_slug="dash-ui",
                entry="index.html",
                frontend_files=["index.html"],
                verify_cmds=[f"{sys.executable} -B -m unittest test_api.py"],
            )
            self.assertEqual(elv["elevated_by"], "antigravity")
            self.assertEqual(elv["status"], "ready")
            self.assertEqual(elv["auto_fix_used"], 1)
            self.assertIsNotNone(elv["backend_coop"])
            self.assertEqual(elv["backend_coop"]["executed_by"], "codex")
            self.assertEqual(sorted(elv["changed_files"]), ["api.py", "index.html", "test_api.py"])
            # 合入前主项目目录零临时文件、零改动
            self.assertEqual(sorted(p.name for p in ws.iterdir()), ["api.py", "index.html", "test_api.py"])
            self.assertIn("raw_flag", (ws / "index.html").read_text(encoding="utf-8"))

            # 合入后：主目录源码就位、0 截图或隐藏元数据混入主目录、隔离沙箱与临时截图 100% 物理清除
            ap = svc_codex.peer_apply(ws, action="apply", task_slug="dash-ui")
            self.assertTrue(ap["applied"])
            self.assertTrue(ap["sandbox_cleaned"])
            self.assertEqual(sorted(p.name for p in ws.iterdir()), ["api.py", "index.html", "test_api.py"])
            self.assertIn("较昨日下降 75%", (ws / "index.html").read_text(encoding="utf-8"))
            self.assertIn("delta_pct", (ws / "api.py").read_text(encoding="utf-8"))
            self.assertEqual(list(paths.worktrees_dir.iterdir()), [])

    def test_ring_buffer_gc_caps_backups_consumes_undo_and_idempotent_installer(self) -> None:
        import importlib.util

        spec_inst = importlib.util.spec_from_file_location("install_local_mcp", REPO_ROOT / "scripts" / "install_local_mcp.py")
        assert spec_inst and spec_inst.loader
        inst_mod = importlib.util.module_from_spec(spec_inst)
        spec_inst.loader.exec_module(inst_mod)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ws = root / "clean_proj"
            ws.mkdir()
            (ws / "item.txt").write_text("v0\n", encoding="utf-8")
            paths = BridgePaths.detect(home=root, ledger_dir=root / "state")

            step_counter = {"n": 0}

            def _writer(sb_ws: Path, _kw: dict) -> dict:
                step_counter["n"] += 1
                (sb_ws / "item.txt").write_text(f"v{step_counter['n']}\n", encoding="utf-8")
                return {
                    "summary": f"update v{step_counter['n']}",
                    "changes_made": ["item.txt"],
                    "tests_added_or_run": [],
                    "assumptions": [],
                    "pushback": "",
                    "caveats": "",
                }

            drv = _ScriptedSandboxDriver("codex", [_writer])
            svc = BridgeService(host_runtime="antigravity", paths=paths, codex_driver=drv)

            # 连续派发并合入 5 单 -> 验证环形 GC 自动将 undo 备份包严格限制在 <=3 个，绝不无限堆积
            for i in range(1, 6):
                svc.peer_delegate(ws, f"第 {i} 次更新", task_slug=f"step-{i}", touch_files=["item.txt"])
                svc.peer_apply(ws, action="apply", task_slug=f"step-{i}")

            bundles = [p for p in paths.backups_dir.iterdir() if p.is_dir() and p.name.startswith("undo-")]
            self.assertLessEqual(len(bundles), 3, f"备份目录堆积超过 3 份上限: {bundles}")
            self.assertEqual(list(paths.worktrees_dir.iterdir()), [])

            # 执行 undo 后，被消费的备份包当场物理删除（3 -> 2）
            un = svc.peer_apply(ws, action="undo", task_slug="step-5")
            self.assertTrue(un["undone"])
            self.assertTrue(un["bundle_cleaned"])
            self.assertEqual((ws / "item.txt").read_text(encoding="utf-8"), "v4\n")
            bundles_after_undo = [p for p in paths.backups_dir.iterdir() if p.is_dir() and p.name.startswith("undo-")]
            self.assertEqual(len(bundles_after_undo), 2)

            # 验证 install_local_mcp.py：清理历史旧备份，且重复运行零写盘、零新增备份
            fake_home = root / "fake_home"
            (fake_home / ".gemini" / "config").mkdir(parents=True)
            (fake_home / ".codex").mkdir(parents=True)
            for old_stamp in ("20260101-000001", "20260102-000002", "20260103-000003"):
                (fake_home / ".gemini" / "config" / f"mcp_config.json.backup-threadline-{old_stamp}").write_text("{}", encoding="utf-8")

            r_first = inst_mod.install_all(home=fake_home)
            self.assertGreater(len(r_first["changed_files"]), 0)
            r_second = inst_mod.install_all(home=fake_home)
            self.assertEqual(r_second["changed_files"], [], "内容未变时重复安装必须零写盘")
            agy_baks = list((fake_home / ".gemini" / "config").glob("mcp_config.json.backup-threadline-*"))
            self.assertLessEqual(len(agy_baks), 1, f"历史重复备份未被自动清理: {agy_baks}")


if __name__ == "__main__":
    unittest.main()
