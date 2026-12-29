#!/usr/bin/env python3
"""对比带未提交改动的 Git 派单。每次在临时 HOME 新建本地仓库，核对原仓是否变化。"""
from __future__ import annotations

import argparse
from io import BytesIO
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time
import zipfile


ROOT = Path(__file__).resolve().parents[1]


def snapshot(repo: Path) -> dict:
    # 包括 Git 索引、引用和对象。读取文件本身会影响访问时间，所以只比较修改时间。
    return {p.relative_to(repo): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino)
            for p in repo.rglob("*") if p.is_file()}


def sample() -> None:
    """只从子进程调用，由父进程指定唯一的 Threadline 源码位置。"""
    from threadline.git_truth import create_isolated_worktree, remove_isolated_worktree

    repo = Path.cwd() / "project"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)

    git("init", "-q")
    # 两版都在快照和计时前完成临时仓的维护，不排除任何锁文件。
    git("config", "--local", "maintenance.autoDetach", "false")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    for i in range(100):
        (repo / f"file-{i:03}.txt").write_bytes((b"sample contents in fixture\n" * 160)[:4096])
    git("add", ".")
    git("commit", "-q", "-m", "fixture")
    edits = {"file-001.txt": "local uncommitted content", "file-002.txt": "local staged content",
             "extra.txt": "untracked file"}
    for name, contents in edits.items():
        (repo / name).write_text(contents)
    git("add", "file-002.txt")

    before = snapshot(repo)

    def changes() -> int:
        current = snapshot(repo)
        return sum(current.get(p) != before.get(p) for p in current.keys() | before.keys())

    start = time.perf_counter()
    task, _ = create_isolated_worktree(repo, repo.parent / "task", include_dirty=True)
    elapsed = (time.perf_counter() - start) * 1000
    if any((task / name).read_text() != contents for name, contents in edits.items()):
        raise AssertionError("隔离副本没有完整保留本地修改")
    during = changes()
    remove_isolated_worktree(repo, task)
    if task.exists():
        raise AssertionError("丢弃后隔离副本仍存在")
    print(json.dumps([elapsed, during, changes()]))


def measure(source: Path) -> list:
    with tempfile.TemporaryDirectory() as home:
        env = {"HOME": home, "TMPDIR": home, "THREADLINE_HOME": home, "PATH": os.defpath,
               "PYTHONPATH": os.pathsep.join([str(source), str(ROOT / "scripts")])}
        return json.loads(subprocess.check_output(
            [sys.executable, "-B", "-c", "from bench_git import sample; sample()"],
            cwd=home, env=env, timeout=60,
        ))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref", required=True, help="只传已信任的本地提交 SHA。会执行该版源码。")
    ref = parser.parse_args().baseline_ref
    if not re.fullmatch(r"[0-9a-f]{7,40}", ref):
        parser.error("需要 7 到 40 位的提交 SHA")
    archive = subprocess.check_output(["git", "archive", "--format=zip", ref, "threadline"], cwd=ROOT)
    results = {ref: [], "current": []}
    with tempfile.TemporaryDirectory() as prior:
        with zipfile.ZipFile(BytesIO(archive)) as files:
            files.extractall(prior)
        variants = [(ref, Path(prior)), ("current", ROOT)]
        for i in range(8):
            for label, source in (variants if i % 2 == 0 else reversed(variants)):
                row = measure(source)
                if label == "current" and row[1:] != [0, 0]:
                    raise AssertionError(f"原仓发生变化，创建和丢弃后分别有 {row[1:]} 个文件不同")
                if i:
                    results[label].append(row)
    for label, rows in results.items():
        print(json.dumps({"version": label, "runs": len(rows),
                          "median_ms": round(statistics.median(r[0] for r in rows), 3),
                          "changed_files_during_after": sorted(set((r[1], r[2]) for r in rows))}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
