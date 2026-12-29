#!/usr/bin/env python3
"""离线测量工单历史查询。用合成 SQLite 数据运行，可传 --baseline-ref f3a58de。"""
from __future__ import annotations

import argparse
import gc
import json
from pathlib import Path
import platform
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from types import ModuleType
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from threadline.ledger import BridgeLedger


def baseline_ledger(ref: str):
    # 只对维护者明确指定、已信任的历史提交执行基线代码。
    if not re.fullmatch(r"[0-9a-f]{7,40}", ref):
        raise ValueError("只接受已信任的本地提交 SHA（7 到 40 位）")
    archive = subprocess.check_output(
        ["git", "show", f"{ref}:threadline/ledger.py"], cwd=str(REPO), text=True,
    )
    module = ModuleType("threadline._benchmark_baseline")
    module.__package__ = "threadline"
    exec(compile(archive, f"{ref}:threadline/ledger.py", "exec"), module.__dict__)
    return module.BridgeLedger


def exchange_id(number: int) -> str:
    return f"ex-{number:012x}"


def seed(ledger, workspace: Path, *, closed: int, rounds: int, response_kib: int):
    # 固定时间和 ID，直接批量插入同一批数据。计时仅包含公开账本查询，全文索引无关。
    response = json.dumps({"model_response": "x" * (1024 * response_kib)})
    workspace_key = str(workspace)

    def record(n, path, slug, status, round_index=1, parent=""):
        return (
            exchange_id(n), n, "2026-01-01T00:00:00Z", workspace_key, workspace_key,
            "delegate" if round_index == 1 else "iterate", "codex", "antigravity",
            slug, response, path, status, slug, round_index, parent,
        )

    def records():
        for i in range(1, rounds + 1):
            yield record(i, "early-sandbox", "early", "ready", i, exchange_id(i - 1) if i > 1 else "")
        for i in range(rounds + 1, rounds + closed + 1):
            yield record(i, f"closed-{i}", f"closed-{i}", "discarded")
        offset = rounds + closed
        for i in range(1, rounds + 1):
            n = offset + i
            yield record(n, "recent-sandbox", "recent", "ready", i, exchange_id(n - 1) if i > 1 else "")

    conn = sqlite3.connect(str(ledger.db_path))
    try:
        conn.executemany(
            "INSERT INTO exchanges (id, created_at, created_iso, workspace, project_key, kind, source_runtime,"
            "target_runtime, task, response_json, worktree_path, status, task_slug, round_index, parent_exchange_id)"
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            records(),
        )
        conn.commit()
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    finally:
        conn.close()
    return exchange_id(rounds + closed + 1), pages * page_size


def measure(query, repeats, ledger):
    # 一次预热，随后计时。Python 分配峰值另测一次，避免追踪开销影响耗时。
    def invoke():
        try:
            return query()
        except ValueError as error:
            return str(error)

    result = invoke()
    gc.collect()
    samples = []
    for _ in range(repeats):
        start = time.perf_counter()
        invoke()
        samples.append((time.perf_counter() - start) * 1000)
    tracemalloc.start()
    try:
        invoke()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # 在计时和内存追踪之外单独统计完整记录解码次数。此处度量工作量，与耗时分开。
    with patch.object(ledger, "_row_to_dict", wraps=ledger._row_to_dict) as decode:
        invoke()
    return {"result": result, "median_ms": round(statistics.median(samples), 3),
            "python_peak_kib": round(peak / 1024, 1), "full_rows_decoded": decode.call_count}


def run(ledger_type, root, *, closed, rounds, response_kib, repeats):
    workspace = root / "project"
    workspace.mkdir(parents=True)
    ledger = ledger_type(root / "private" / "ledger.sqlite")
    recent_start, sqlite_bytes = seed(ledger, workspace, closed=closed, rounds=rounds, response_kib=response_kib)

    def resolve(ident):
        row = ledger.resolve_delegation_head(workspace, ident)
        return {"id": row["id"], "round": row["round_index"]}

    return {
        "sqlite_bytes": sqlite_bytes,
        "recent_chain_by_first_round_id": measure(lambda: resolve(recent_start), repeats, ledger),
        "old_chain_by_first_round_id": measure(lambda: resolve(exchange_id(1)), repeats, ledger),
        "old_chain_by_slug": measure(lambda: resolve("early"), repeats, ledger),
        "latest_with_two_active": measure(lambda: resolve("latest"), repeats, ledger),
        "list_active": measure(lambda: [
            row["id"] for row in ledger.list_delegation_heads(workspace)
        ], repeats, ledger),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref", help="可选，执行已信任的本地提交 SHA 对应的 ledger.py")
    parser.add_argument("--closed", type=int, default=2400)
    parser.add_argument("--rounds", type=int, default=12)
    parser.add_argument("--response-kib", type=int, default=64)
    parser.add_argument("--repeats", type=int, default=15)
    args = parser.parse_args()
    if min(args.closed, args.rounds, args.response_kib, args.repeats) < 1:
        parser.error("样本及次数参数必须为正")
    conditions = vars(args).copy()
    conditions.update({
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "system": platform.system(),
        "machine": platform.machine(),
        "rows": args.closed + 2 * args.rounds,
        "filesystem_cache": "warm after one invocation; fresh SQLite connection per query",
        "memory": "peak Python allocations during one separate call; excludes SQLite and filesystem caches",
    })
    with tempfile.TemporaryDirectory(prefix="threadline-history-bench-") as scratch:
        root = Path(scratch).resolve()
        fixture = dict(closed=args.closed, rounds=args.rounds, response_kib=args.response_kib, repeats=args.repeats)
        output = {"conditions": conditions}
        if args.baseline_ref:
            output["baseline"] = run(baseline_ledger(args.baseline_ref), root / "baseline", **fixture)
        output["current"] = run(BridgeLedger, root / "current", **fixture)
        print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
