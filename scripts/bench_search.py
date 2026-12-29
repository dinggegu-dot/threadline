#!/usr/bin/env python3
"""比较真实逐条写入后的账本容量、重开与字面查询，全部使用临时目录。"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import platform
import sqlite3
import statistics
import tempfile
import time

from bench_history import BridgeLedger, baseline_ledger


def median_ms(operation, repeats):
    expected = operation()
    times = []
    for _ in range(repeats):
        start = time.perf_counter()
        result = operation()
        times.append((time.perf_counter() - start) * 1000)
        if result != expected:
            raise AssertionError("多次执行返回了不同的命中")
    return {"result": expected, "median_ms": round(statistics.median(times), 3)}


def run(ledger_type, root: Path, rows: int, repeats: int):
    workspace = root / "project"
    workspace.mkdir(parents=True)
    ledger = ledger_type(root / "private" / "ledger.sqlite")
    newest_task = f"term{rows - 1:06d}"
    response = {"text": "check 配置 123.45 git path\n" * 580}
    start = time.perf_counter()
    for index in range(rows):
        ledger.record(
            workspace=workspace, kind="audit", source_runtime="codex", target_runtime="antigravity",
            task=f"term{index:06d}", summary="preview", response=response,
        )
    write_ms = (time.perf_counter() - start) * 1000
    with closing(sqlite3.connect(str(ledger.db_path))) as conn:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        fts = conn.execute("SELECT 1 FROM sqlite_master WHERE name='ledger_fts'").fetchone() is not None
        if conn.execute("SELECT count(*) FROM exchanges").fetchone()[0] != rows:
            raise AssertionError("工单数不符合预期")

    def reopen():
        return ledger_type(ledger.db_path).db_path == ledger.db_path

    # 与公开服务一致，只消费一条摘要。旧入口内部仍会加载完整回复。
    options = {"summary_only": True} if ledger_type is BridgeLedger else {}

    def lookup(query):
        matches = ledger.search(workspace, query, limit=1, **options)
        return [row["task"] for row in matches]

    cases = (
        ("recent", newest_task, [newest_task]), ("old", "term000000", ["term000000"]),
        ("absent", "missing", []), ("absent_cjk", "匹配", []), ("body", "配置", [newest_task]),
    )
    result = {
        "response_bytes": len(json.dumps(response, ensure_ascii=False).encode()),
        "sqlite_bytes": pages * page_size, "fts_table": fts, "write_batch_ms": round(write_ms, 3),
        "reopen": median_ms(reopen, repeats),
    }
    for key, query, expected in cases:
        sample = median_ms(lambda: lookup(query), repeats)
        if sample["result"] != expected:
            raise AssertionError(f"{key} 查询命中不符合预期")
        result[key] = sample
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref", help="执行已信任的本地提交中 ledger.py，传入 SHA")
    parser.add_argument("--rows", type=int, default=420)
    parser.add_argument("--repeats", type=int, default=15)
    args = parser.parse_args()
    if args.rows < 2 or args.repeats < 1:
        parser.error("至少需要 2 条记录和 1 次复测")
    output = {"conditions": dict(vars(args), python=platform.python_version(), sqlite=sqlite3.sqlite_version,
                                 system=platform.system(), machine=platform.machine(), warmups=1)}
    with tempfile.TemporaryDirectory(prefix="threadline-search-") as tmp:
        root = Path(tmp).resolve()
        if args.baseline_ref:
            output["baseline"] = run(baseline_ledger(args.baseline_ref), root / "baseline", args.rows, args.repeats)
        output["current"] = run(BridgeLedger, root / "current", args.rows, args.repeats)
    print(json.dumps(output, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
