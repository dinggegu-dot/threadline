"""将审阅位置与本次实际提供的路径和行号对照。"""
from __future__ import annotations

from collections import defaultdict
import os
from pathlib import Path
import re
from typing import Any, Iterable


_LOCATION = re.compile(r"^(.+?)(?::L?|#L)([0-9]{1,9})(?:-L?([0-9]{1,9})|:[0-9]{1,9})?$")
_HUNK = re.compile(r"^@@ -[0-9]{1,9}(?:,([0-9]{1,9}))? \+([0-9]{1,9})(?:,([0-9]{1,9}))? @@")
_READ_TOOLS = {"file_read", "read_file", "view_file", "read", "readfile", "viewfile"}


def _path(raw: Any, base: Path) -> Path | None:
    """仅按字面解析路径，证据核对不查目录、不跟随符号链接。"""
    if not isinstance(raw, str) or not raw.strip() or any(c in raw for c in "\x00\n\r"):
        return None
    path = Path(raw.strip())
    if ".." in path.parts or not path.parts:
        return None
    return Path(os.path.normpath(base / path))


def _ranges(raw: Any) -> Iterable[tuple[int, int]]:
    if isinstance(raw, (list, tuple)):
        for pair in raw:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                start, end = pair
                if type(start) is int and type(end) is int and 0 < start <= end:
                    yield start, end


def _diff_ranges(excerpt: str, root: Path) -> tuple[set[Path], dict[Path, list[tuple[int, int]]]]:
    """只取当前版本实际出现的上下文行与新增行。删除行和截断尾行不计。"""
    lines = excerpt.split("\n")
    if lines and lines[-1].startswith(("...[diff 已截断", "...[patch 已截断")):
        # 截断发生在字符边界，无法保证标记上一行完整。
        lines = lines[:-2]
    paths: set[Path] = set()
    ranges: dict[Path, list[tuple[int, int]]] = defaultdict(list)
    new_path = None
    awaiting_new = False
    old_left = new_left = 0
    new_line = 0
    redacted_hunk = False
    for line in lines:
        if old_left or new_left:
            if line.startswith("\\ No newline at end of file"):
                continue
            prefix = line[:1]
            if prefix in (" ", "+", "-") and (prefix == "+" or old_left) and (prefix == "-" or new_left):
                if "[REDACTED:private_key]" in line:
                    redacted_hunk = True
                if prefix != "+":
                    old_left -= 1
                if prefix != "-":
                    if new_path and not redacted_hunk:
                        ranges[new_path].append((new_line, new_line))
                    new_left -= 1
                    new_line += 1
                continue
            old_left = new_left = 0

        if line.startswith("diff --git "):
            new_path = None
            awaiting_new = False
        elif line.startswith("--- "):
            new_path = None
            awaiting_new = True
        elif line.startswith("+++ ") and awaiting_new:
            name = line[4:].split("\t", 1)[0]
            # 常规 Git 头保留 b/。带 C 转义的路径保守地跳过，避免解错路径。
            if name.startswith("b/") and not name.startswith("b//"):
                new_path = _path(name[2:], root)
                if new_path:
                    paths.add(new_path)
            awaiting_new = False
        elif new_path and (hunk := _HUNK.match(line)):
            redacted_hunk = False
            old_left = int(hunk[1]) if hunk[1] is not None else 1
            new_line = int(hunk[2])
            new_left = int(hunk[3]) if hunk[3] is not None else 1
    return paths, ranges


def _covers(ranges: Iterable[tuple[int, int]], start: int, end: int) -> bool:
    for lower, upper in sorted(ranges):
        if lower > start:
            break
        if upper >= start:
            start = upper + 1
            if start > end:
                return True
    return False


def verify_findings_evidence(
    findings: list[Any],
    *,
    run_evidence: list[dict[str, Any]],
    inlined_manifest: list[dict[str, Any]],
    workspace: Path,
    git_root: Path | None,
    diff_excerpt: str,
) -> dict[str, Any]:
    """相对审阅位置按工作区解释。文件路径可定位，不代表未见的行也已核验。"""
    paths, ranges = _diff_ranges(diff_excerpt, git_root or workspace)
    for item in run_evidence:
        if not isinstance(item, dict):
            continue
        kind = item.get("type") or item.get("tool")
        if not isinstance(kind, str) or kind.lower() not in _READ_TOOLS:
            continue
        if item.get("exit_code") not in (None, 0):
            continue
        raw = item.get("path")
        if not raw and item.get("type") == "file_read":
            detail = item.get("detail")
            if isinstance(detail, str) and len(detail) < 240:
                raw = detail
        path = _path(raw, workspace)
        if path:
            paths.add(path)
            spans = list(_ranges(item.get("line_ranges")))
            spans.extend(_ranges([(item.get("start_line"), item.get("end_line"))]))
            ranges[path].extend(spans)

    labels = []
    for item in inlined_manifest:
        if not isinstance(item, dict):
            continue
        label = item.get("path")
        if isinstance(label, str):
            labels.append(label)
        path = _path(item.get("abs_path") or label, workspace)
        if path:
            paths.add(path)
            spans = item.get("line_ranges")
            if spans is None and item.get("complete") is True and item.get("mode") == "full":
                spans = [(1, item.get("lines"))]
            ranges[path].extend(_ranges(spans))

    verified = line_verified = path_only = 0
    unverified = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        loc = finding.get("location")
        if not isinstance(loc, str) or not loc.strip():
            continue
        loc = loc.strip()
        line_spec = _LOCATION.fullmatch(loc)
        path = _path(line_spec[1] if line_spec else loc, workspace)
        if path not in paths:
            unverified.append(loc)
        elif line_spec:
            start = int(line_spec[2])
            end = int(line_spec[3]) if line_spec[3] else start
            if 0 < start <= end and _covers(ranges[path], start, end):
                verified += 1
                line_verified += 1
            else:
                path_only += 1
                unverified.append(loc)
        else:
            verified += 1
            path_only += 1

    return {
        "inlined_files": labels,
        "verified_findings": verified,
        "line_verified_findings": line_verified,
        "path_only_findings": path_only,
        "unverified_findings": len(unverified),
        "unverified_locations": unverified[:15],
    }
