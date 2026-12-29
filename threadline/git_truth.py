"""磁盘客观真相校准器、智能代码切片预内联、轮间增量 Delta Diff 与 Dirty-Aware 隔离 Git Worktree 闭环。

v4 核心升级：
1. 极速单进程 Git 真相：零子进程定位 Git 根 + `git status --porcelain=v2 --branch -z -uall` 一次拿齐分支、HEAD 与脏文件，
   无跟踪变更时跳过 diff 子进程，Git 仓内取消无条件全目录 `os.walk`；
2. 智能切片预内联（Smart Slice Pre-Inlining）：对聚焦文件与小体积脏改动读取带行号与 SHA-256 指纹的脱敏文本，
   让对端 AI 单轮推理直出结论，砍掉 3~5 轮只读工具冷启动往返；
3. 轮间增量 Delta Diff：记录每轮工作区快照，在 `peer_reply` 续聊时精准计算自上一轮以来的新增变化；
4. Dirty-Aware Worktree + 安全合入闭环：默认把主目录未提交改动镜像进隔离 worktree 并建立隔离基线，
   同时提供带 0600 回退补丁备份的安全合入（apply）、丢弃（discard）与超期孤儿工作树自动回收。
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
import tempfile
from typing import Any, Callable, Iterable

from .file_transaction import RecoveryRequired, checked_path, commit_files, file_hash, storage_lock
from .config import fast_git_root, is_forbidden_path, redact_secrets


_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/@^{}~]+(?:-[A-Za-z0-9._/@^{}~]+)*$")
_IGNORED_DIR_NAMES = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".next", "dist", "build", ".cache", ".pytest_cache",
})
_BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".bmp", ".svgz",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".zst", ".zstd", ".7z", ".rar",
    ".mp3", ".mp4", ".mov", ".wav", ".woff", ".woff2", ".ttf", ".otf",
    ".sqlite", ".db", ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".bin", ".class", ".o", ".a",
})


def _git(repo: Path, *args: str, input_bytes: bytes | None = None, check: bool = False, timeout: int = 20) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        input=input_bytes,
        capture_output=True,
        check=check,
        timeout=timeout,
    )


def find_git_root(path: Path) -> Path | None:
    """定位给定路径所属的 Git 仓库根目录（优先零子进程 fast_git_root，异常时回退 git rev-parse）。"""
    fast = fast_git_root(path)
    if fast is not None:
        return fast.resolve()
    target = path if path.is_dir() else path.parent
    try:
        res = _git(target, "rev-parse", "--show-toplevel")
        if res.returncode == 0:
            root = Path(res.stdout.decode("utf-8", errors="replace").strip()).resolve()
            if root.is_dir():
                return root
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def git_head_sha(repo: Path) -> str:
    res = _git(repo, "rev-parse", "HEAD", check=True)
    return res.stdout.decode("ascii").strip()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _scan_recent_files(
    root: Path,
    *,
    since_ts: float = 0.0,
    max_files: int = 30,
    max_depth: int = 4,
    max_visited: int = 2500,
) -> list[dict[str, Any]]:
    """扫描目录下最近修改的普通文件（用于非 Git 目录或显式漂移扫描，带访问上限防大目录卡顿）。"""
    items: list[tuple[float, str, int]] = []
    base_depth = len(root.parts)
    visited = 0
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        depth = len(current.parts) - base_depth
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIR_NAMES and not d.startswith(".")]
        if depth >= max_depth:
            dirnames[:] = []
        for fname in filenames:
            if fname.startswith(".") or fname.endswith(".pyc"):
                continue
            visited += 1
            if visited > max_visited:
                dirnames[:] = []
                break
            full = current / fname
            try:
                st = full.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if since_ts and st.st_mtime <= since_ts:
                continue
            rel = str(full.relative_to(root))
            items.append((st.st_mtime, rel, st.st_size))
        if visited > max_visited:
            break
    items.sort(key=lambda x: x[0], reverse=True)
    return [
        {"path": rel, "mtime": ts, "mtime_iso": _iso(ts), "bytes": size}
        for ts, rel, size in items[:max_files]
    ]


def _parse_porcelain_v2(raw_stdout: bytes, git_root: Path, reference_ts: float) -> tuple[str | None, str | None, list[dict[str, Any]], list[dict[str, Any]], bool]:
    """解析 `git status --porcelain=v2 --branch -z -uall` 输出（完整保留空格、箭头与换行路径）。"""
    branch: str | None = None
    head_sha: str | None = None
    dirty: list[dict[str, Any]] = []
    modified_after: list[dict[str, Any]] = []
    has_tracked = False

    entries = iter(raw_stdout.split(b"\0"))
    for entry_data in entries:
        if not entry_data:
            continue
        if entry_data.startswith(b"# "):
            line = entry_data.decode("utf-8", errors="replace")
            if line.startswith("# branch.head "):
                branch = line[len("# branch.head "):].strip()
            elif line.startswith("# branch.oid "):
                oid = line[len("# branch.oid "):].strip()
                head_sha = None if oid == "(initial)" else oid[:7]
            continue

        code = ""
        rel = ""
        prefix = entry_data[:2]
        if prefix == b"1 ":
            parts = entry_data.split(b" ", 8)
            if len(parts) < 9:
                continue
            code = parts[1].decode("ascii", errors="replace").replace(".", "")
            rel = os.fsdecode(parts[8])
            has_tracked = True
        elif prefix == b"2 ":
            parts = entry_data.split(b" ", 9)
            if len(parts) < 10:
                continue
            code = parts[1].decode("ascii", errors="replace").replace(".", "")
            rel = os.fsdecode(parts[9])
            next(entries, None)  # 跳过紧随其后的 origPath
            has_tracked = True
        elif prefix == b"u ":
            parts = entry_data.split(b" ", 10)
            if len(parts) < 11:
                continue
            code = parts[1].decode("ascii", errors="replace")
            rel = os.fsdecode(parts[10])
            has_tracked = True
        elif prefix == b"? ":
            code = "??"
            rel = os.fsdecode(entry_data[2:])
        else:
            continue

        if not rel:
            continue
        full = git_root / rel
        mtime = 0.0
        size = 0
        try:
            st = full.lstat()
            if stat.S_ISREG(st.st_mode):
                mtime = st.st_mtime
                size = st.st_size
        except OSError:
            pass
        item = {
            "status": code or "M",
            "path": rel,
            "mtime": mtime,
            "mtime_iso": _iso(mtime) if mtime else "",
            "bytes": size,
        }
        dirty.append(item)
        if reference_ts and mtime > reference_ts + 1.0:
            modified_after.append(item)
    return branch, head_sha, dirty, modified_after, has_tracked


def collect_disk_truth(
    workspace: Path,
    *,
    reference_ts: float = 0.0,
    extra_read_paths: Iterable[Path] = (),
    max_diff_chars: int = 6000,
    include_diff: bool = True,
    scan_recent_in_git: bool = False,
) -> dict[str, Any]:
    """采集当前工作区（及附加只读路径）的客观磁盘状态，并与参考时间戳比对是否发生会话后改动。"""
    git_root = find_git_root(workspace)
    truth: dict[str, Any] = {
        "workspace": str(workspace),
        "is_git_repo": git_root is not None,
        "git_root": str(git_root) if git_root else None,
        "branch": None,
        "head_sha": None,
        "dirty_files": [],
        "diff_stat": "",
        "diff_excerpt": "",
        "modified_after_reference": [],
        "recent_files": [],
        "extra_targets": [],
    }

    if git_root is not None:
        st = _git(git_root, "status", "--porcelain=v2", "--branch", "-z", "-uall")
        has_tracked = False
        if st.returncode == 0:
            branch, head_sha, dirty, mod_after, has_tracked = _parse_porcelain_v2(st.stdout, git_root, reference_ts)
            truth["branch"] = branch
            truth["head_sha"] = head_sha
            truth["dirty_files"] = dirty[:60]
            truth["modified_after_reference"] = mod_after[:60]

        if has_tracked and include_diff and truth["head_sha"]:
            dstat = _git(git_root, "diff", "--stat", "HEAD")
            if dstat.returncode == 0:
                truth["diff_stat"] = dstat.stdout.decode("utf-8", errors="replace").strip()[:2000]

            if max_diff_chars > 0:
                diff_res = _git(git_root, "diff", "-U2", "HEAD")
                if diff_res.returncode == 0:
                    raw_diff = diff_res.stdout.decode("utf-8", errors="replace").strip()
                    if raw_diff:
                        safe_diff, _ = redact_secrets(raw_diff)
                        if len(safe_diff) > max_diff_chars:
                            safe_diff = safe_diff[:max_diff_chars] + f"\n...[diff 已截断，共 {len(raw_diff)} 字符]..."
                        truth["diff_excerpt"] = safe_diff

        if truth["dirty_files"]:
            sorted_dirty = sorted(truth["dirty_files"], key=lambda x: x.get("mtime") or 0.0, reverse=True)
            truth["recent_files"] = [
                {"path": d["path"], "mtime": d["mtime"], "mtime_iso": d["mtime_iso"], "bytes": d.get("bytes", 0)}
                for d in sorted_dirty[:15]
            ]
        elif scan_recent_in_git:
            truth["recent_files"] = _scan_recent_files(workspace, max_files=12, max_depth=3, max_visited=1200)
    else:
        # 非 Git 目录（如文档/作品集目录）扫描近期文件变化
        truth["recent_files"] = _scan_recent_files(workspace, max_files=15)
        if reference_ts:
            truth["modified_after_reference"] = _scan_recent_files(workspace, since_ts=reference_ts + 1.0, max_files=20)

    # 采集附加只读路径的元信息（如简历 PDF/PNG 或关联目录最近改动）
    for ep in extra_read_paths:
        try:
            if ep.is_file():
                st_info = ep.stat()
                item: dict[str, Any] = {
                    "path": str(ep),
                    "kind": "file",
                    "bytes": st_info.st_size,
                    "mtime_iso": _iso(st_info.st_mtime),
                }
                if reference_ts and st_info.st_mtime > reference_ts + 1.0:
                    item["modified_after_reference"] = True
                truth["extra_targets"].append(item)
            elif ep.is_dir():
                truth["extra_targets"].append({
                    "path": str(ep),
                    "kind": "dir",
                    "recent_files": _scan_recent_files(ep, max_files=8, max_depth=2, max_visited=600),
                })
        except OSError:
            continue

    return truth


# ---------------------------------------------------------------------------
# 智能代码切片预内联（Smart Slice Pre-Inlining）与轮间增量 Delta Diff
# ---------------------------------------------------------------------------

def _is_likely_text_file(path: Path) -> bool:
    if path.suffix.lower() in _BINARY_SUFFIXES:
        return False
    try:
        with path.open("rb") as fh:
            sample = fh.read(2048)
        return b"\x00" not in sample
    except OSError:
        return False


def _file_sha16(path: Path) -> str:
    try:
        if path.is_file() and path.stat().st_size <= 8 * 1024 * 1024:
            return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        pass
    return ""


def build_focus_slices(
    workspace: Path,
    *,
    focus_files: tuple[Path, ...] = (),
    dirty_files: list[dict[str, Any]] | None = None,
    git_root: Path | None = None,
    home: Path | None = None,
    max_total_chars: int = 32000,
    max_file_chars: int = 12000,
) -> tuple[str, list[dict[str, Any]]]:
    """将聚焦文本文件与小体积脏改动预内联为带精确行号与 SHA-256 指纹的只读切片，供对端单轮直出结论。"""
    candidates: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    ws_resolved = workspace.resolve()
    base_for_dirty = (git_root or ws_resolved).resolve()

    for fp in focus_files:
        try:
            rp = fp.resolve()
        except OSError:
            continue
        if rp in seen or not rp.is_file() or is_forbidden_path(rp, home=home):
            continue
        if not _is_likely_text_file(rp):
            continue
        seen.add(rp)
        try:
            label = str(rp.relative_to(ws_resolved))
        except ValueError:
            label = str(rp)
        candidates.append((rp, label))

    for df in (dirty_files or [])[:12]:
        rel = str(df.get("path") or "")
        if not rel:
            continue
        fp = (base_for_dirty / rel).resolve()
        if base_for_dirty not in fp.parents or fp in seen or not fp.is_file() or is_forbidden_path(fp, home=home):
            continue
        if not _is_likely_text_file(fp):
            continue
        seen.add(fp)
        candidates.append((fp, rel))

    if not candidates:
        return "", []

    blocks: list[str] = []
    manifest: list[dict[str, Any]] = []
    used_chars = 0

    for rp, label in candidates:
        if used_chars >= max_total_chars:
            break
        try:
            st = rp.stat()
            if st.st_size > 256 * 1024:
                continue
            raw_bytes = rp.read_bytes()
        except OSError:
            continue
        sha = hashlib.sha256(raw_bytes).hexdigest()[:16]
        text = raw_bytes.decode("utf-8", errors="replace")
        safe_text, _ = redact_secrets(text)
        lines = safe_text.splitlines()
        numbered = "\n".join(f"{idx + 1}: {ln}" for idx, ln in enumerate(lines))

        remaining = min(max_file_chars, max_total_chars - used_chars)
        if remaining < 400:
            break
        complete = len(numbered) <= remaining
        snippet = numbered if complete else (numbered[:remaining] + f"\n...[切片截断，文件共 {len(lines)} 行]...")
        blocks.append(
            f"### 文件: {label} (sha256={sha}, lines={len(lines)}, complete={'yes' if complete else 'partial'})\n"
            f"{snippet}"
        )
        manifest.append({
            "path": label,
            "abs_path": str(rp),
            "sha256": sha,
            "lines": len(lines),
            "complete": complete,
        })
        used_chars += len(snippet)

    return "\n\n".join(blocks), manifest


def capture_workspace_snapshot(
    workspace: Path,
    disk_truth: dict[str, Any],
    *,
    focus_files: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """为当前轮次生成轻量文件指纹快照（供下一轮 peer_reply 精确计算 Delta Diff）。"""
    ws_resolved = workspace.resolve()
    base = Path(disk_truth["git_root"]).resolve() if disk_truth.get("git_root") else ws_resolved
    file_hashes: dict[str, str] = {}
    for df in (disk_truth.get("dirty_files") or [])[:60]:
        rel = str(df.get("path") or "")
        if not rel:
            continue
        fp = base / rel
        if fp.is_file():
            file_hashes[rel] = _file_sha16(fp)
    for fp in focus_files:
        if fp.is_file():
            try:
                key = str(fp.resolve().relative_to(base))
            except ValueError:
                key = str(fp.resolve())
            file_hashes[key] = _file_sha16(fp)
    return {
        "head_sha": disk_truth.get("head_sha") or "",
        "branch": disk_truth.get("branch") or "",
        "file_hashes": file_hashes,
        "captured_at": time.time(),
    }


def compute_delta_since_snapshot(
    workspace: Path,
    parent_snapshot: dict[str, Any],
    current_disk: dict[str, Any],
    *,
    focus_files: tuple[Path, ...] = (),
    home: Path | None = None,
    max_chars: int = 20000,
) -> dict[str, Any]:
    """对比上一轮快照与当前磁盘状态，只提取自上一轮之后发生变动的增量文件与切片。"""
    old_hashes: dict[str, str] = dict(parent_snapshot.get("file_hashes") or {})
    cur_snap = capture_workspace_snapshot(workspace, current_disk, focus_files=focus_files)
    new_hashes: dict[str, str] = cur_snap["file_hashes"]

    changed_paths: list[str] = []
    added_paths: list[str] = []
    removed_paths: list[str] = []

    for k, sha in new_hashes.items():
        if k not in old_hashes:
            added_paths.append(k)
        elif old_hashes[k] != sha:
            changed_paths.append(k)
    for k in old_hashes:
        if k not in new_hashes:
            removed_paths.append(k)

    head_changed = bool(parent_snapshot.get("head_sha") and cur_snap["head_sha"] and parent_snapshot["head_sha"] != cur_snap["head_sha"])
    ws_resolved = workspace.resolve()
    base = Path(current_disk["git_root"]).resolve() if current_disk.get("git_root") else ws_resolved

    delta_files: list[Path] = []
    for p in (*changed_paths, *added_paths):
        cand = Path(p) if Path(p).is_absolute() else (base / p)
        if cand.is_file():
            delta_files.append(cand)
    for fp in focus_files:
        if fp.is_file() and fp not in delta_files:
            delta_files.append(fp)

    slices_text, manifest = build_focus_slices(
        workspace,
        focus_files=tuple(delta_files[:10]),
        dirty_files=[],
        git_root=base if current_disk.get("is_git_repo") else None,
        home=home,
        max_total_chars=max_chars,
        max_file_chars=10000,
    )

    # 若发生新提交（head_changed），补充 parent_head..HEAD 的紧凑 git diff
    commit_diff = ""
    if head_changed and current_disk.get("is_git_repo"):
        old_head = str(parent_snapshot.get("head_sha") or "")
        if old_head and _SAFE_GIT_REF_RE.fullmatch(old_head):
            res = _git(base, "diff", "-U2", old_head, "HEAD")
            if res.returncode == 0:
                raw = res.stdout.decode("utf-8", errors="replace").strip()
                if raw:
                    safe, _ = redact_secrets(raw)
                    commit_diff = safe[:8000] + ("\n...[commit diff 已截断]..." if len(safe) > 8000 else "")

    return {
        "head_changed": head_changed,
        "prev_head": parent_snapshot.get("head_sha") or "",
        "curr_head": cur_snap["head_sha"],
        "changed_files": sorted(changed_paths),
        "added_files": sorted(added_paths),
        "removed_files": sorted(removed_paths),
        "total_delta_files": len(changed_paths) + len(added_paths) + len(removed_paths),
        "commit_diff": commit_diff,
        "slices_text": slices_text,
        "manifest": manifest,
        "current_snapshot": cur_snap,
    }


# ---------------------------------------------------------------------------
# Dirty-Aware 隔离 Git Worktree 管理 + 带备份安全合入闭环 + 自动 GC
# ---------------------------------------------------------------------------

def _snapshot_main_dirty_digest(repo_root: Path, *, home: Path | None = None) -> str:
    """计算主工作区当前脏状态摘要（用于 apply 前检测主目录是否意外漂移）。"""
    st = _git(repo_root, "status", "--porcelain=v2", "--branch", "-z", "-uall")
    diff = _git(repo_root, "diff", "--binary", "HEAD")
    h = hashlib.sha256()
    h.update(st.stdout)
    h.update(b"\x00---DIFF---\x00")
    h.update(diff.stdout)
    if st.returncode or diff.returncode:
        raise RuntimeError("无法核对主工作区状态")
    # porcelain 只给出未跟踪文件名，同一路径手改也必须改变摘要。
    for entry in st.stdout.split(b"\0"):
        if entry.startswith(b"? "):
            path = repo_root / os.fsdecode(entry[2:])
            if not path.is_symlink() and path.is_file() and not is_forbidden_path(path, home=home):
                h.update((file_hash(path) or "").encode())
    return h.hexdigest()[:24]


def create_isolated_worktree(
    repo: Path,
    dest: Path,
    *,
    ref: str = "HEAD",
    include_dirty: bool = False,
    home: Path | None = None,
) -> tuple[Path, str]:
    """零拷贝拉出 detach 隔离 Git Worktree；include_dirty=True 时自动镜像主工作区未提交脏改动并建立隔离基线提交。"""
    repo_root = find_git_root(repo)
    if repo_root is None:
        raise ValueError(f"目录不是有效的 Git 仓库，无法创建隔离 worktree：{repo}")
    if not isinstance(ref, str) or not ref or ref.startswith("-") or not _SAFE_GIT_REF_RE.fullmatch(ref):
        raise ValueError(f"无效的 Git 引用：{ref}")
    dest_path = dest.expanduser().resolve()
    if dest_path.exists():
        raise ValueError(f"目标隔离 worktree 已存在：{dest_path}")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    res = _git(repo_root, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", str(dest_path), ref, timeout=30)
    if res.returncode != 0:
        detail = res.stderr.decode("utf-8", errors="replace").strip()[:240]
        raise RuntimeError(f"创建隔离 worktree 失败：{detail}")

    try:
        base_sha = git_head_sha(dest_path)
        if include_dirty:
            dirty_applied = False
            # 1. 镜像已跟踪文件的未提交差异（含暂存与工作区改动）
            diff_res = _git(repo_root, "diff", "--binary", "HEAD")
            diff_res.check_returncode()
            if diff_res.stdout:
                apply_res = _git(dest_path, "apply", "--allow-empty", "--whitespace=nowarn", input_bytes=diff_res.stdout)
                apply_res.check_returncode()
                dirty_applied = True
            # 2. 镜像未跟踪的非忽略普通源码文件（排除符号链接、禁区与超大文件）
            untracked_res = _git(repo_root, "ls-files", "--others", "--exclude-standard", "-z")
            untracked_res.check_returncode()
            if untracked_res.stdout:
                for raw in untracked_res.stdout.split(b"\0"):
                    if not raw:
                        continue
                    rel = os.fsdecode(raw)
                    rel_p = Path(rel)
                    if (
                        rel_p.is_absolute()
                        or ".." in rel_p.parts
                        or rel.endswith(".pyc")
                        or any(
                            part in ("__pycache__", "node_modules", "venv", ".pytest_cache", ".mypy_cache", ".ruff_cache")
                            or part.startswith(".venv")
                            for part in rel_p.parts
                        )
                    ):
                        continue
                    src = repo_root / rel_p
                    try:
                        if src.is_symlink() or is_forbidden_path(src, home=home):
                            continue
                        st = src.lstat()
                        if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
                            continue
                        dst_f = checked_path(dest_path, rel)
                        dst_f.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst_f)
                        dirty_applied = True
                    except FileNotFoundError as exc:
                        raise ValueError("镜像期间未跟踪文件发生变化") from exc

            # 3. 在隔离 detach worktree 中提交脏基线，使后续 changeset 精确分离“对端新增改动”
            if dirty_applied:
                _git(dest_path, "add", "-A", check=True)
                c_res = _git(
                    dest_path,
                    "-c", "user.name=Threadline Snapshot",
                    "-c", "user.email=threadline@local",
                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                    "commit", "-q", "-m", "threadline: dirty baseline snapshot",
                )
                c_res.check_returncode()
                base_sha = git_head_sha(dest_path)

    except BaseException:
        remove_isolated_worktree(repo_root, dest_path)
        raise
    return dest_path, base_sha


def remove_isolated_worktree(repo: Path, dest: Path) -> None:
    repo_root = find_git_root(repo)
    if repo_root is None:
        return
    try:
        _git(repo_root, "worktree", "remove", "--force", str(dest.resolve()), timeout=20)
    except (OSError, subprocess.SubprocessError):
        pass


def cleanup_stale_worktrees(worktrees_dir: Path, *, max_age_hours: float = 72.0) -> int:
    """静默清理超过 max_age_hours 小时的孤儿 worktree，防止磁盘持续泄漏。"""
    if not worktrees_dir.is_dir():
        return 0
    cutoff = time.time() - max_age_hours * 3600.0
    removed = 0
    try:
        entries = list(worktrees_dir.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.is_dir():
            continue
        try:
            if entry.stat().st_mtime > cutoff:
                continue
            git_file = entry / ".git"
            if git_file.is_file():
                txt = git_file.read_text(encoding="utf-8", errors="replace").strip()
                if txt.startswith("gitdir:"):
                    gd = Path(txt.split(":", 1)[1].strip())
                    # .git/worktrees/<name> -> 主仓 .git -> 主仓目录
                    if gd.parent.name == "worktrees" and gd.parent.parent.name == ".git":
                        main_repo = gd.parent.parent.parent
                        if main_repo.is_dir():
                            remove_isolated_worktree(main_repo, entry)
                            if not entry.exists():
                                removed += 1
                                continue
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    return removed


def compute_worktree_changeset(
    worktree: Path,
    *,
    base_sha: str,
    max_changed_files: int = 300,
    max_file_bytes: int = 16 * 1024 * 1024,
) -> dict[str, Any]:
    """计算隔离 worktree 相对 base_sha 的完整变更集、SHA-256 指纹与可读 diff 摘要。"""
    root = worktree.resolve(strict=True)
    changed: list[str] = []

    diff_names = _git(root, "diff", "--name-status", "-z", "--no-renames", base_sha)
    if diff_names.returncode != 0:
        raise RuntimeError("无法相对基线提交计算 worktree 变更集")
    tokens = diff_names.stdout.split(b"\0")
    i = 0
    while i + 1 < len(tokens):
        status_tok, path_tok = tokens[i], tokens[i + 1]
        i += 2
        if status_tok and path_tok:
            rel = path_tok.decode("utf-8", errors="strict")
            if rel:
                changed.append(rel)

    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", check=True).stdout.split(b"\0")
    for raw in untracked:
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="strict")
        if rel.startswith(".git/") or rel == ".git" or "__pycache__" in Path(rel).parts or rel.endswith(".pyc"):
            continue
        changed.append(rel)

    unique = sorted(set(changed))
    if len(unique) > max_changed_files:
        raise RuntimeError(f"单次试改文件数超出上限（{len(unique)} > {max_changed_files}）")

    files: dict[str, str] = {}
    deleted: list[str] = []
    pairs: list[tuple[str, str]] = []
    for rel in unique:
        rel_p = Path(rel)
        if rel_p.is_absolute() or ".." in rel_p.parts:
            raise RuntimeError(f"检测到越界变更路径：{rel}")
        cursor = root
        for part in rel_p.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise RuntimeError(f"工作区变更包含不支持的符号链接：{rel}")
        if not cursor.exists():
            deleted.append(rel)
            pairs.append((rel, "DELETED"))
            continue
        st_mode = cursor.lstat().st_mode
        if not stat.S_ISREG(st_mode):
            raise RuntimeError(f"不支持的非普通文件变更：{rel}")
        resolved = cursor.resolve(strict=True)
        resolved.relative_to(root)
        if resolved.stat().st_size > max_file_bytes:
            raise RuntimeError(f"单文件超出体积上限：{rel}")
        sha = hashlib.sha256(resolved.read_bytes()).hexdigest()
        files[rel] = sha
        pairs.append((rel, sha))

    digest = hashlib.sha256(
        json.dumps({"base_sha": base_sha, "changes": pairs}, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    patch_res = _git(root, "diff", "-U3", base_sha)
    raw_patch = patch_res.stdout.decode("utf-8", errors="replace") if patch_res.returncode == 0 else ""
    safe_patch, _ = redact_secrets(raw_patch)

    return {
        "worktree": str(root),
        "base_sha": base_sha,
        "digest": digest,
        "modified_or_added": sorted(files.keys()),
        "deleted": deleted,
        "file_hashes": files,
        "diff_excerpt": safe_patch[:8000] + ("\n...[patch 已截断]..." if len(safe_patch) > 8000 else ""),
    }


def apply_worktree_changeset(
    repo: Path,
    worktree: Path,
    *,
    base_sha: str,
    backups_dir: Path,
    exchange_id: str,
    expected_main_dirty_digest: str = "",
    expected_worktree_digest: str = "",
    home: Path | None = None,
    force: bool = False,
    record_apply: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """安全地将隔离 worktree 中经 SHA-256 校验的变更合入主工作区（自动在仓外生成 0600 回退补丁备份）。"""
    repo_root = find_git_root(repo)
    if repo_root is None:
        raise ValueError(f"目录不是有效的 Git 仓库：{repo}")
    wt_root = worktree.resolve(strict=True)

    # 1. 复算变更集并严格拒绝符号链接/越界路径
    cs = compute_worktree_changeset(wt_root, base_sha=base_sha)
    if expected_worktree_digest and cs["digest"] != expected_worktree_digest:
        raise ValueError("隔离试改内容已变化，请重新核对")
    if not cs["modified_or_added"] and not cs["deleted"]:
        return {"applied": False, "reason": "worktree 中无任何有效文件变更", "changeset": cs}

    applied_files = cs["modified_or_added"]
    deleted_files = cs["deleted"]
    targets = {}
    for rel in applied_files + deleted_files:
        dst = checked_path(repo_root, rel)
        if is_forbidden_path(dst, home=home):
            raise ValueError(f"敏感路径禁止写入：{rel}")
        targets[rel] = dst

    # 2. 检查主工作区自试改启动后是否发生漂移
    curr_main_digest = _snapshot_main_dirty_digest(repo_root, home=home)
    if expected_main_dirty_digest and curr_main_digest != expected_main_dirty_digest and not force:
        raise ValueError(
            "主工作区在创建隔离试改后又发生了新改动（漂移保护已拦截合入）。"
            "请核对后改传 force=true 强制合入，或手动 cherry-pick。"
        )

    # 兼容 v4 的补丁格式，复用逐文件原子替换及失败补偿。
    with storage_lock(backups_dir):
        if _snapshot_main_dirty_digest(repo_root, home=home) != curr_main_digest:
            raise ValueError("合入期间主工作区已变化")
        expected = {}
        files = {}
        for rel, dst in targets.items():
            expected[rel] = file_hash(dst)
            original = _git(wt_root, "show", f"{base_sha}:{rel}")
            base_hash = hashlib.sha256(original.stdout).hexdigest() if not original.returncode else None
            if base_hash != expected[rel] and not force:
                raise ValueError(f"试改基线与工作区不符：{rel}")
            # v4 的 HEAD 补丁不包含未跟踪原件。即使强制合入也不能丢掉这类文件。
            if expected[rel] and _git(repo_root, "cat-file", "-e", f"HEAD:{rel}").returncode:
                raise ValueError(f"原件不在 v4 补丁可恢复范围内，请改用带逐文件备份的派单：{rel}")
            if rel in applied_files:
                src = checked_path(wt_root, rel)
                files[rel] = (src, (dst if dst.exists() else src).stat().st_mode, cs["file_hashes"][rel])
            else:
                files[rel] = (None, 0, None)
        main_diff = _git(repo_root, "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD", check=True).stdout
        scratch = Path(tempfile.mkdtemp(prefix=".rollback-", dir=backups_dir))
        backup_file = None
        try:
            with tempfile.NamedTemporaryFile(prefix=f"pre-apply-{exchange_id}-", suffix=".patch",
                                             dir=backups_dir, delete=False) as stream:
                backup_file = Path(stream.name)
                stream.write(main_diff)
            commit_files(repo_root, files, scratch, expected, after_write=record_apply)
        except RecoveryRequired:
            raise
        except BaseException:
            if backup_file is not None:
                backup_file.unlink(missing_ok=True)
            shutil.rmtree(scratch)
            raise
        warnings = []
        try:
            shutil.rmtree(scratch)
        except OSError:
            warnings.append(f"合入已完成，临时回退目录未能删除：{scratch}")

    return {
        **({"cleanup_warnings": warnings} if warnings else {}),
        "applied": True,
        "applied_files": applied_files,
        "deleted_files": deleted_files,
        "backup_patch": str(backup_file),
        "digest": cs["digest"],
    }
