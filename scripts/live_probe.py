#!/usr/bin/env python3
"""Threadline v4 实机多端探针：验证毫秒级状态探测、跨软件首轮预内联快审 + 第 2 轮 latest 纯增量原生续聊。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from threadline import VALID_DEPTHS
from threadline.service import BridgeService


def main() -> int:
    parser = argparse.ArgumentParser(description="Threadline v4 本机多软件实机联调探针")
    parser.add_argument("--workspace", default=str(REPO_ROOT))
    parser.add_argument("--mode", choices=("status", "roundtrip", "panel"), default="roundtrip")
    parser.add_argument("--host", default="antigravity")
    parser.add_argument("--target", default="codex")
    parser.add_argument("--depth", choices=VALID_DEPTHS, default="fast")
    args = parser.parse_args()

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
            "核查 Threadline v4 的 12 项 MCP 工具契约与多引擎安全沙箱边界是否严谨一致。",
            mode="audit",
            focus_files=[str(REPO_ROOT / "threadline" / "mcp_server.py"), str(REPO_ROOT / "README.md")],
            depth=args.depth,
            timeout_sec=150,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    print(f"=== [Round 1 | depth={args.depth}] {args.host} -> {args.target} 预内联只读独立审计 ===")
    t1 = time.perf_counter()
    r1 = svc.peer_audit(
        ws,
        "请基于已预内联的 README.md 与 threadline/mcp_server.py 核查 v4.0 的 12 个工具定义、安全注解与边界是否完全一致，简明输出。",
        focus_files=[str(REPO_ROOT / "README.md"), str(REPO_ROOT / "threadline" / "mcp_server.py")],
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
        "请确认刚才第 1 轮审计中工具总数是否为 12 个，以及 peer_jobs 的 readOnlyHint=true / openWorldHint=false 是否一致。",
        depth=args.depth,
        timeout_sec=120,
    )
    print(f"[Round 2 wall={(time.perf_counter() - t2) * 1000:.0f}ms, driver={r2['duration_ms']}ms, resumed={r2['native_session_resumed']}, delta_mode={r2['delta_mode']}]")
    print(json.dumps(r2, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
