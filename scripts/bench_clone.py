#!/usr/bin/env python3
"""在临时文件上比较 macOS cp 基线与新克隆，包含非 Git 沙箱入口。"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from threadline import file_clone, sandbox
from threadline.file_transaction import file_hash


def baseline_copy(src: Path, dst: Path, launches: Counter):
    # f3a58de 中 sandbox._copy_entry_cow 的 cp -p -c 路径。
    dst.parent.mkdir(parents=True, exist_ok=True)
    cp = Path("/bin/cp")
    if sys.platform == "darwin" and cp.is_file():
        launches["cp"] += 1
        result = subprocess.run(
            [str(cp), "-p", "-c", str(src), str(dst)], capture_output=True, timeout=10, check=False,
        )
        if result.returncode == 0 and dst.is_file():
            return
    launches["shutil"] += 1
    shutil.copy2(src, dst)


def seed(workspace: Path, *, small_files: int, large_files: int, large_bytes: int):
    small_seed = b"synthetic threadline text fixture\n" * 120
    large_seed = bytes(range(256)) * 4096
    for index in range(small_files + large_files):
        path = workspace / f"nested-{index % 8}" / f"file-{index}.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as stream:
            if index < small_files:
                stream.write(small_seed[:4096].ljust(4096, b" "))
            else:
                for _ in range(large_bytes // len(large_seed)):
                    stream.write(large_seed)
        path.chmod(0o640)
        os.utime(path, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))


def verify(workspace: Path, destination: Path, baseline: Path, hashes: dict[str, str]):
    for key, expected in hashes.items():
        original = workspace / key
        original_info = original.stat()
        for item in (destination / key, baseline / key):
            item_info = item.stat()
            if (file_hash(item) != expected or item_info.st_ino == original_info.st_ino
                    or item_info.st_mode != original_info.st_mode or item_info.st_mtime_ns != original_info.st_mtime_ns):
                raise AssertionError(f"副本内容或元数据不符：{key}")
    first = next(iter(hashes))
    with (destination / first).open("ab") as stream:
        stream.write(b"\nsandbox-only edit\n")
    if file_hash(workspace / first) != hashes[first] or file_hash(baseline / first) != hashes[first]:
        raise AssertionError("沙箱写入影响原件或基线")


def run(root: Path, workspace: Path, home: Path, *, full: bool, repeats: int):
    hashes = {str(path.relative_to(workspace)): file_hash(path) for path in sorted(workspace.rglob("*.bin"))}
    source_files = [workspace / key for key in hashes]
    results = {"baseline": [], "current": []}
    for index in range(repeats + 1):
        order = ("baseline", "current") if index % 2 == 0 else ("current", "baseline")
        for variant in order:
            counts = Counter(cp=0, native_clone=0, streaming_fallback=0, shutil=0)
            trial = root / variant
            target = trial / "editable"
            original_clone = file_clone._FCLONEFILEAT
            original_fallback = file_clone._copy_contents

            def track_native(*args):
                status = original_clone(*args)
                counts["native_clone"] += status == 0
                return status

            def track_fallback(*args):
                counts["streaming_fallback"] += 1
                return original_fallback(*args)

            def copy(src, dst):
                if variant == "baseline":
                    baseline_copy(src, dst, counts)
                else:
                    file_clone.copy_entry_cow(src, dst)

            with patch.object(file_clone, "_FCLONEFILEAT", track_native if original_clone else None), \
                    patch.object(file_clone, "_copy_contents", track_fallback), \
                    patch.object(sandbox, "_copy_entry_cow", copy):
                start = time.perf_counter()
                if full:
                    meta = sandbox.create_isolated_sandbox(workspace, target, home=home)
                    baseline = target / ".threadline-baseline"
                else:
                    baseline = trial / "baseline"
                    for source in source_files:
                        rel = source.relative_to(workspace)
                        copy(source, target / rel)
                        copy(source, baseline / rel)
                elapsed_ms = (time.perf_counter() - start) * 1000
            if full:
                if (meta["kind"] != "apfs_staging" or meta["main_baseline_hashes"] != hashes
                        or sandbox.load_sandbox_metadata(target) != meta):
                    raise AssertionError("隔离沙箱元数据不符")
            verify(workspace, target, baseline, hashes)
            shutil.rmtree(trial)
            if index:
                results[variant].append((elapsed_ms, dict(counts)))

    return {
        variant: {
            "median_ms": round(statistics.median(elapsed for elapsed, _ in samples), 3),
            "sample_ms": [round(elapsed, 3) for elapsed, _ in samples],
            "copies_and_processes_per_sample": [counts for _, counts in samples],
        }
        for variant, samples in results.items()
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--small-files", type=int, default=300)
    parser.add_argument("--large-files", type=int, default=4)
    parser.add_argument("--large-mib", type=int, default=12)
    parser.add_argument("--repeats", type=int, default=5)
    options = parser.parse_args()
    if min(options.small_files, options.large_files, options.large_mib, options.repeats) < 1 or options.large_mib > 32:
        parser.error("文件数量和重复次数必须为正，单个大文件不能超过隔离快照的 32 MiB 上限")
    result = {
        "conditions": {
            **vars(options),
            "small_file_bytes": 4096,
            "python": platform.python_version(),
            "platform": platform.system(),
            "machine": platform.machine(),
            "sampling": "one warm-up per variant, alternating order; verification and cleanup excluded from timing",
        }
    }
    with tempfile.TemporaryDirectory(prefix="threadline-clone-bench-") as scratch:
        root = Path(scratch).resolve()
        home = root / "empty-home"
        home.mkdir()
        for label, small, large, full in (
            ("small_files", options.small_files, 0, False),
            ("large_files", 0, options.large_files, False),
            ("full_sandbox_mixed_files", options.small_files, options.large_files, True),
        ):
            workspace = root / f"workspace-{label}"
            seed(workspace, small_files=small, large_files=large, large_bytes=options.large_mib * 1024**2)
            result[label] = run(root, workspace, home, full=full, repeats=options.repeats)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
