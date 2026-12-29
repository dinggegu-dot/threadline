#!/usr/bin/env python3
"""Threadline v5 实机多端探针：验证毫秒级状态探测、只读快审续聊（roundtrip）以及隔离施工+实测监工+连续微调+合入/撤回全闭环（delegate-loop）。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from threadline import VALID_DEPTHS, __version__
from threadline.tools import TOOLS
from threadline.service import BridgeService


def _review_and_apply_sample(svc: BridgeService, demo_ws: Path, slug: str) -> dict:
    """联调仅在探针创建的样本上合入，按当前版本再次核对验收结果。"""
    review = svc.peer_apply(demo_ws, action="preview", task_slug=slug)
    if not review["can_apply"]:
        raise RuntimeError(f"样本预览未通过：{review.get('reason')}")
    return svc.peer_apply(demo_ws, action="apply", task_slug=review["exchange_id"],
                          review_token=review["review_token"])


def _run_delegate_loop(host: str, target: str, depth: str) -> int:
    with tempfile.TemporaryDirectory(prefix="tl-v5-live-") as tmp:
        demo_ws = Path(tmp).resolve() / "mini_proj"
        demo_ws.mkdir(parents=True)
        (demo_ws / "calc.py").write_text(
            'BANNER = "算账要落到具体口径上"\n\n'
            "def clamp_score(val: int) -> int:\n"
            "    return val\n",
            encoding="utf-8",
        )
        (demo_ws / "test_calc.py").write_text(
            "import unittest\nfrom calc import BANNER, clamp_score\n\n"
            "class CalcTest(unittest.TestCase):\n"
            "    def test_clamp_basic(self):\n"
            "        self.assertEqual(clamp_score(50), 50)\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n",
            encoding="utf-8",
        )
        state_dir = Path(tmp).resolve() / "state"
        from threadline.config import BridgePaths

        svc = BridgeService(host_runtime=host, paths=BridgePaths.detect(ledger_dir=state_dir))

        print(f"=== [Step 1 | peer_delegate] {host} -> {target} 非 Git APFS 隔离区契约派单 + Seatbelt 独立实测 ===")
        t1 = time.perf_counter()
        d1 = svc.peer_delegate(
            demo_ws,
            "将 clamp_score(val) 实现为限制在 [0, 100] 闭区间内，并在 test_calc.py 中补齐小于 0 与大于 100 的边界测试。",
            task_slug="clamp-v1",
            non_goals=["不要新增额外文件", "不要改动 BANNER 常量文案"],
            touch_files=["calc.py", "test_calc.py"],
            verbatim_locks=["算账要落到具体口径上"],
            verify_cmds=[f"{sys.executable} -B -m unittest test_calc.py"],
            required_cases=["小于 0 返回 0", "大于 100 返回 100"],
            target_runtime=target,
            depth=depth,
            timeout_sec=180,
        )
        print(
            f"[Step 1 wall={(time.perf_counter() - t1) * 1000:.0f}ms, status={d1['status']}, "
            f"gate={d1['gate_report']['passed']}, auto_fix={d1['auto_fix_used']}]"
        )
        assert d1["gate_report"]["passed"], f"Step 1 gate failed: {d1['gate_report']}"
        assert "return val" in (demo_ws / "calc.py").read_text(encoding="utf-8"), "主目录在 apply 前必须保持零修改"

        print(f"\n=== [Step 2 | peer_iterate] 同一隔离沙箱 + 原生 resume 连续可写微调 ===")
        t2 = time.perf_counter()
        d2 = svc.peer_iterate(
            demo_ws,
            "给 clamp_score 增加可选参数 low: int = 0, high: int = 100（默认仍为 0..100），并在 test_calc.py 增加自定义区间测试。",
            task_slug="clamp-v1",
            depth=depth,
            timeout_sec=180,
        )
        print(
            f"[Step 2 wall={(time.perf_counter() - t2) * 1000:.0f}ms, resumed={d2['native_session_resumed']}, "
            f"gate={d2['gate_report']['passed']}]"
        )
        assert d2["gate_report"]["passed"], f"Step 2 gate failed: {d2['gate_report']}"

        print("\n=== [Step 3 | peer_apply(apply) -> peer_apply(undo)] 安全合入与逐字节无损撤回 ===")
        ap = _review_and_apply_sample(svc, demo_ws, "clamp-v1")
        assert ap["applied"], f"apply failed: {ap}"
        applied_code = (demo_ws / "calc.py").read_text(encoding="utf-8")
        assert "low" in applied_code and "算账要落到具体口径上" in applied_code

        un = svc.peer_apply(demo_ws, action="undo", task_slug="clamp-v1")
        assert un["undone"], f"undo failed: {un}"
        restored_code = (demo_ws / "calc.py").read_text(encoding="utf-8")
        assert "def clamp_score(val: int) -> int:\n    return val\n" in restored_code
        print(json.dumps({"delegate_status": d1["status"], "iterate_resumed": d2["native_session_resumed"], "applied": ap["applied_files"], "undone": un["restored_files"]}, ensure_ascii=False, indent=2))
    return 0


def _run_elevate_ui_loop(host: str, target: str, depth: str) -> int:
    """实机验证：坐在 Codex 窗口对粗糙工程师风网页发起 peer_elevate -> 无头 Chrome 实拍真图 -> Antigravity 重塑 -> 零溢出复验 -> 合入且零垃圾残留。"""
    import glob
    from threadline.config import BridgePaths

    before_tmp_profiles = set(glob.glob("/private/tmp/tl-chrome-*"))
    with tempfile.TemporaryDirectory(prefix="tl-v51-ui-") as tmp:
        root = Path(tmp).resolve()
        demo_ws = root / "rough_dashboard"
        demo_ws.mkdir(parents=True)
        # 构造典型的粗糙工程师毛坯网页：固定 1500px 宽导致窄屏严重横向溢出、裸露布尔状态码、让用户自己心算差值
        (demo_ws / "index.html").write_text(
            "<!doctype html>\n<html lang='zh-CN'>\n<head><meta charset='utf-8'><title>Sync Monitor</title>\n"
            "<style>body{font-family:monospace;} .wide-dump{width:1500px;border:2px solid red;}</style></head>\n"
            "<body>\n"
            "<div class='wide-dump'>\n"
            "<h1>RAW_DB_SYNC_TABLE_DUMP</h1>\n"
            "<p>sync_ok_flag: true | yesterday_ms: 11200 | today_ms: 28 | user_must_calc_diff_manually</p>\n"
            "<button onclick='void(0)'></button>\n"
            "</div>\n</body></html>\n",
            encoding="utf-8",
        )
        state_dir = root / "state"
        svc = BridgeService(host_runtime=host, paths=BridgePaths.detect(ledger_dir=state_dir))

        print(f"=== [Step 1 | peer_elevate] {host} -> {target} 无头 Chrome 实拍毛坯页 + UI/UX 主创接管重塑 ===")
        t1 = time.perf_counter()
        elv = svc.peer_elevate(
            demo_ws,
            "这个同步监控页面太糙太工程师化了：窄屏严重横向撑破、直接裸露 sync_ok_flag: true 和昨日/今日毫秒数让用户自己心算提升幅度，还有一个空白无字按钮。请接手重做成主次清晰、系统直接算好耗时降幅、窄屏自适应且用日常中文表达的简洁卡片视图。",
            task_slug="ui-rescue",
            entry="index.html",
            frontend_files=["index.html"],
            target_runtime=target,
            depth=depth,
            timeout_sec=240,
        )
        print(
            f"[Step 1 wall={(time.perf_counter() - t1) * 1000:.0f}ms, status={elv['status']}, "
            f"visual_captured={elv['gate_report']['visual_captured']}, "
            f"before_issues={len(elv['gate_report']['before_issues'])}, "
            f"after_visual_passed={elv['gate_report']['visual_passed']}, auto_fix={elv['auto_fix_used']}]"
        )
        assert elv["gate_report"]["visual_captured"], f"Chrome visual probe did not capture: {elv}"
        assert len(elv["gate_report"]["before_issues"]) >= 1, "Expected before_issues to catch 1500px overflow"
        assert elv["gate_report"]["passed"], f"Elevate gate failed: {elv['gate_report']}"
        assert list(demo_ws.iterdir()) == [demo_ws / "index.html"], "主项目目录合入前不得产生任何多余文件"
        assert "RAW_DB_SYNC_TABLE_DUMP" in (demo_ws / "index.html").read_text(encoding="utf-8"), "主目录合入前必须零修改"

        print("\n=== [Step 2 | peer_apply(apply)] 合入干净源码并验证沙箱、截图与 Chrome 临时目录 100% 物理清除 ===")
        ap = _review_and_apply_sample(svc, demo_ws, "ui-rescue")
        assert ap["applied"] and ap["sandbox_cleaned"], f"Apply cleanup failed: {ap}"
        # 核验零工程垃圾残留
        ws_files = sorted(p.name for p in demo_ws.iterdir())
        assert ws_files == ["index.html"], f"主目录出现多余垃圾文件: {ws_files}"
        remaining_sandboxes = list((state_dir / "worktrees").iterdir()) if (state_dir / "worktrees").is_dir() else []
        assert remaining_sandboxes == [], f"隔离沙箱与临时截图未彻底清除: {remaining_sandboxes}"
        after_tmp_profiles = set(glob.glob("/private/tmp/tl-chrome-*")) - before_tmp_profiles
        assert not after_tmp_profiles, f"存在残留无头 Chrome 临时目录: {after_tmp_profiles}"

        print(
            json.dumps(
                {
                    "elevated_by": elv["elevated_by"],
                    "ux_diagnosis": elv["ux_diagnosis"],
                    "before_issues_caught": elv["gate_report"]["before_issues"],
                    "after_visual_passed": elv["gate_report"]["visual_passed"],
                    "workspace_files_after_apply": ws_files,
                    "leftover_sandboxes": len(remaining_sandboxes),
                    "leftover_chrome_profiles": len(after_tmp_profiles),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Threadline v5 本机多软件实机联调探针")
    parser.add_argument("--workspace", default=str(REPO_ROOT))
    parser.add_argument("--mode", choices=("status", "roundtrip", "panel", "delegate-loop", "elevate-ui"), default="roundtrip")
    parser.add_argument("--host", default="antigravity")
    parser.add_argument("--target", default="codex")
    parser.add_argument("--depth", choices=VALID_DEPTHS, default="fast")
    args = parser.parse_args()

    if args.mode == "delegate-loop":
        return _run_delegate_loop(args.host, args.target, args.depth)
    if args.mode == "elevate-ui":
        target_rt = "antigravity" if (args.host == "codex" and args.target == "codex") else args.target
        return _run_elevate_ui_loop(args.host, target_rt, args.depth)

    ws = Path(args.workspace).expanduser().resolve()
    svc = BridgeService(host_runtime=args.host)

    if args.mode == "status":
        t0 = time.perf_counter()
        res = svc.bridge_status(ws)
        print(f"[elapsed={(time.perf_counter() - t0) * 1000:.2f}ms]")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.mode == "panel":
        res = svc.peer_panel(
            ws,
            f"核查 Threadline {__version__} 的 {len(TOOLS)} 项 MCP 工具契约与多引擎安全沙箱边界是否严谨一致。",
            mode="audit",
            focus_files=[str(REPO_ROOT / "threadline" / "tools.py"), str(REPO_ROOT / "README.md")],
            depth=args.depth,
            timeout_sec=150,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    print(f"=== [Round 1 | depth={args.depth}] {args.host} -> {args.target} 预内联只读独立审计 ===")
    t1 = time.perf_counter()
    r1 = svc.peer_audit(
        ws,
        f"请基于已预内联的 README.md 与 threadline/tools.py 核查 {__version__} 的 {len(TOOLS)} 个工具定义、安全注解与边界是否完全一致，简明输出。",
        focus_files=[str(REPO_ROOT / "README.md"), str(REPO_ROOT / "threadline" / "tools.py")],
        target_runtime=args.target,
        depth=args.depth,
        timeout_sec=150,
    )
    print(f"[Round 1 wall={(time.perf_counter() - t1) * 1000:.0f}ms, driver={r1['duration_ms']}ms, inlined={r1['evidence_audit']['inlined_files']}]")
    print(json.dumps(r1, ensure_ascii=False, indent=2))

    print(f"\n=== [Round 2 | depth={args.depth}] {args.host} -> {args.target} 原生增量续聊（peer_reply -> latest/{r1['exchange_id']}） ===")
    t2 = time.perf_counter()
    r2 = svc.peer_reply(
        ws,
        "latest",
        f"请确认刚才第 1 轮审计中工具总数是否为 {len(TOOLS)} 个，以及 peer_jobs 的 readOnlyHint=true / openWorldHint=false 是否一致。",
        depth=args.depth,
        timeout_sec=120,
    )
    print(f"[Round 2 wall={(time.perf_counter() - t2) * 1000:.0f}ms, driver={r2['duration_ms']}ms, resumed={r2['native_session_resumed']}, delta_mode={r2['delta_mode']}]")
    print(json.dumps(r2, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
