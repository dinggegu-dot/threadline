"""统一隔离沙箱（IsolatedWorkspace）：支持 Git 水合工作树 + 非 Git 目录 APFS 写时复制副本、
确定性硬门禁（Seatbelt 独立跑 verify_cmds、文件边界与原样锁死字面量核验）、
沙箱预追平合体测试（Pre-Rebase & Combined Verify）以及 0600 逐文件无损撤回（undo）。
"""
from __future__ import annotations

import difflib
from functools import wraps
import selectors
import fnmatch
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterable

from .file_transaction import (RecoveryRequired, checked_path, commit_files, file_hash,
                               remove_empty_dirs, storage_lock)
from .config import (FORBIDDEN_HOME_SUBPATHS, atomic_write_private_json, is_forbidden_path,
                     owner_home, redact_secrets)
from .git_truth import _git, create_isolated_worktree, find_git_root, remove_isolated_worktree


SANDBOX_META_FILENAME = ".threadline-sandbox.json"
SANDBOX_INTERNAL_NAMES = frozenset({
    SANDBOX_META_FILENAME,
    ".threadline-tmp",
    ".threadline-pycache",
    ".threadline-baseline",
})
_SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
_CP_BIN = Path("/bin/cp")

_HYDRATABLE_DIR_PATTERNS = (".venv*", "venv", "node_modules")
_STAGING_SKIP_NAMES = frozenset({
    ".git", ".DS_Store", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", "venv", SANDBOX_META_FILENAME, ".threadline-tmp", ".threadline-pycache", ".threadline-baseline",
})
_ENV_BLOCK_KEYWORDS = (
    "operation not permitted",
    "network is unreachable",
    "nodename nor servname provided",
    "temporary failure in name resolution",
    "no such file or directory: '/",
    "missing_credential",
    "api_key",
    "sandbox-exec:",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = file_hash(path)
    if digest is None:
        raise FileNotFoundError(path)
    return digest


def _discover_hydratable_deps(primary_root: Path, workspace: Path) -> list[tuple[str, Path]]:
    """扫描主项目根（必要时回退直属父目录）中的虚拟环境与依赖目录，返回 [(相对挂载名, 真实只读目标目录)]。"""
    found: list[tuple[str, Path]] = []
    seen_names: set[str] = set()

    search_bases = [primary_root.resolve()]
    if workspace.resolve() != primary_root.resolve():
        search_bases.append(workspace.resolve())
    # 兼容虚拟环境放在父工作区（如卡兹克/.venv）的常见布局
    if primary_root.resolve().parent.is_dir():
        search_bases.append(primary_root.resolve().parent)

    for idx, base in enumerate(search_bases):
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name in seen_names:
                continue
            if not (name == "venv" or name == "node_modules" or name.startswith(".venv")):
                continue
            # 父目录仅共享虚拟环境，不跨父目录乱挂 node_modules
            if idx == len(search_bases) - 1 and base == primary_root.resolve().parent and name == "node_modules":
                continue
            try:
                resolved = entry.resolve(strict=True)
            except OSError:
                continue
            if resolved.is_dir() and not entry.is_symlink() and not is_forbidden_path(resolved):
                seen_names.add(name)
                found.append((name, resolved))
    return found


def _capture_flat_tree_hashes(
    root: Path,
    *,
    ignore_rels: set[str] | None = None,
    home: Path | None = None,
    max_file_bytes: int = 32 * 1024 * 1024,
) -> dict[str, str]:
    """扫描普通目录内全部常规文件的相对路径 -> SHA-256（供非 Git 隔离区与主目录逐文件基线比对）。"""
    ignored = set(ignore_rels or ())
    out: dict[str, str] = {}
    root_res = root.resolve()
    # 不跟随目录软链，禁区只需每次扫描解析一次，避免对每个文件重复解析全部主目录规则。
    base = (home or owner_home()).resolve()
    forbidden = {(base / rel).resolve() for rel in FORBIDDEN_HOME_SUBPATHS}
    if root_res in forbidden or forbidden.intersection(root_res.parents):
        raise ValueError("禁止扫描敏感目录")

    def fail(error):
        raise error

    for dirpath, dirnames, filenames in os.walk(root_res, onerror=fail):
        cur = Path(dirpath)
        rel_dir = "" if cur == root_res else str(cur.relative_to(root_res))
        pruned: list[str] = []
        for d in sorted(dirnames):
            if d in _STAGING_SKIP_NAMES or d.startswith(".venv") or d in SANDBOX_INTERNAL_NAMES:
                continue
            d_rel = f"{rel_dir}/{d}" if rel_dir else d
            if d_rel in ignored or (cur / d) in forbidden or (cur / d).is_symlink():
                continue
            pruned.append(d)
        dirnames[:] = pruned

        for fname in sorted(filenames):
            if fname in _STAGING_SKIP_NAMES or fname in SANDBOX_INTERNAL_NAMES or fname.endswith(".pyc"):
                continue
            f_rel = f"{rel_dir}/{fname}" if rel_dir else fname
            if f_rel in ignored:
                continue
            fp = cur / fname
            try:
                if fp.is_symlink() or fp in forbidden:
                    continue
                st = fp.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_size > max_file_bytes:
                    continue
                out[f_rel] = _sha256_file(fp)
            except FileNotFoundError:
                continue
    return out


def _copy_entry_cow(src: Path, dst: Path) -> None:
    """优先使用 macOS APFS `cp -c` 零拷贝克隆单文件，失败或非 APFS 文件系统时回退 shutil.copy2。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin" and _CP_BIN.is_file():
        res = subprocess.run(
            [str(_CP_BIN), "-p", "-c", str(src), str(dst)],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if res.returncode == 0 and dst.is_file():
            return
    shutil.copy2(src, dst)


def _seal_path(root: Path) -> Path:
    return root.with_name("." + root.name + ".seal")


def load_sandbox_metadata(sandbox_path: Path) -> dict[str, Any] | None:
    # 执行端可写整个沙箱，不能仅凭沙箱里的 JSON 决定合入目标、挂载和临时路径。
    root = sandbox_path.resolve(strict=True)
    meta_file = root / SANDBOX_META_FILENAME
    seal = _seal_path(root)
    if not seal.exists() and not meta_file.exists():
        return None
    if (seal.is_symlink() or meta_file.is_symlink() or not seal.is_file()
            or not meta_file.is_file() or meta_file.stat().st_size > 64 * 1024 * 1024):
        raise ValueError("缺少可信沙箱元数据，请丢弃并重新派单")
    raw = meta_file.read_bytes()
    if _sha256_bytes(raw) != seal.read_text(encoding="ascii"):
        raise ValueError("沙箱元数据已被修改")
    data = json.loads(raw)
    if str(root) != data["sandbox_root"]:
        raise ValueError("隔离沙箱与元数据路径不符")
    for name in SANDBOX_INTERNAL_NAMES:
        checked_path(root, name)
    for link in data["hydrated_links"]:
        lp = root / link["rel_path"]
        if not lp.is_symlink() or str(lp.resolve()) != link["target_dir"]:
            raise ValueError("沙箱只读挂载已被改动")
    if data["rel_sub"]:
        checked_path(root, data["rel_sub"])
    return data


def _cleanup_failed_creation(create):
    @wraps(create)
    def guarded(workspace, dest, **kwargs):
        primary = find_git_root(workspace) or workspace.resolve()
        if (dest.is_symlink() or dest.exists() or _seal_path(dest).exists()
                or dest.resolve() == primary or primary in dest.resolve().parents):
            raise ValueError(f"需要未占用的仓外隔离目录：{dest}")
        # 用独占创建的仓外标记保留目录名，防止并发创建失败时误清另一单。
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        seal = _seal_path(dest)
        with os.fdopen(os.open(seal, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            try:
                meta = create(workspace, dest, **kwargs)
                stream.write(_sha256_file(dest / SANDBOX_META_FILENAME))
                stream.flush()
                return meta
            except BaseException:
                remove_isolated_sandbox(workspace, dest)
                raise
    return guarded


@_cleanup_failed_creation
def create_isolated_sandbox(
    workspace: Path,
    dest: Path,
    *,
    include_dirty: bool = True,
    stack_source_sandbox: Path | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """创建统一隔离沙箱：Git 仓走带环境软链的 Dirty-Aware Worktree；非 Git 目录走 APFS 写时复制副本。"""
    ws_resolved = workspace.expanduser().resolve(strict=True)
    dest_path = dest.expanduser().resolve()
    if dest_path.exists():
        raise ValueError(f"目标隔离区目录已存在：{dest_path}")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dest_path.parent, 0o700)
    except OSError:
        pass

    git_root = find_git_root(ws_resolved)
    base_sha = ""
    initial_hashes = _capture_flat_tree_hashes(git_root or ws_resolved, home=home)
    if git_root is not None:
        kind = "git_worktree"
        primary_root = git_root.resolve()
        rel_sub = "" if ws_resolved == primary_root else str(ws_resolved.relative_to(primary_root))
        wt_path, base_sha = create_isolated_worktree(
            primary_root,
            dest_path,
            include_dirty=include_dirty,
            home=home,
        )
        sandbox_root = wt_path
    else:
        kind = "apfs_staging"
        primary_root = ws_resolved
        rel_sub = ""
        dest_path.mkdir(parents=True, exist_ok=False)
        os.chmod(dest_path, 0o700)
        baseline_dir = dest_path / ".threadline-baseline"
        baseline_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(baseline_dir, 0o700)
        # 逐文件克隆至隔离区与 .threadline-baseline（供精确 Unified Diff 与三方合并使用）
        for rel_p in initial_hashes:
            src_f = primary_root / rel_p
            _copy_entry_cow(src_f, dest_path / rel_p)
            _copy_entry_cow(src_f, baseline_dir / rel_p)
        sandbox_root = dest_path

    for name in SANDBOX_INTERNAL_NAMES:
        reserved = checked_path(sandbox_root, name)
        if kind == "git_worktree" and reserved.exists():
            raise ValueError(f"项目文件与沙箱保留路径冲突：{name}")

    # 若指定了 stack_source_sandbox（在另一张在途隔离单之上堆叠施工），将前序隔离单的变更叠加进来
    if stack_source_sandbox is not None and stack_source_sandbox.is_dir():
        prev_meta = load_sandbox_metadata(stack_source_sandbox)
        if prev_meta is not None:
            prev_cs = compute_sandbox_changeset(stack_source_sandbox, prev_meta)
            prior = prev_meta["main_baseline_hashes"]
            for rel in prev_cs["modified_or_added"] + prev_cs["deleted"]:
                if prior.get(rel) != initial_hashes.get(rel):
                    raise ValueError(f"前序隔离单涉及的主目录文件已变化，拒绝堆叠：{rel}")
            for rel in prev_cs["modified_or_added"]:
                src_f = (stack_source_sandbox / rel).resolve(strict=True)
                dst_f = checked_path(sandbox_root, rel)
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_f, dst_f)
            for rel in prev_cs["deleted"]:
                dst_f = checked_path(sandbox_root, rel)
                if dst_f.is_file() and not dst_f.is_symlink():
                    dst_f.unlink()

    # 挂载只读虚拟环境与依赖目录软链（Hydration）
    hydrated_links: list[dict[str, str]] = []
    for mount_name, target_dir in _discover_hydratable_deps(primary_root, ws_resolved):
        link_dst = sandbox_root / mount_name
        if link_dst.exists() or link_dst.is_symlink():
            continue
        try:
            os.symlink(str(target_dir), str(link_dst))
            hydrated_links.append({"rel_path": mount_name, "target_dir": str(target_dir)})
        except OSError:
            continue

    tmp_dir = sandbox_root / ".threadline-tmp"
    pycache_dir = sandbox_root / ".threadline-pycache"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    pycache_dir.mkdir(parents=True, exist_ok=True)

    # 在 Git Worktree 的本地 info/exclude 中隐藏内部文件与水合软链，保持 git status 纯净
    if kind == "git_worktree":
        git_ptr = sandbox_root / ".git"
        try:
            if git_ptr.is_file():
                raw_gd = git_ptr.read_text(encoding="utf-8", errors="replace").strip()
                if raw_gd.startswith("gitdir:"):
                    gd_path = Path(raw_gd.split(":", 1)[1].strip())
                    excl = gd_path / "info" / "exclude"
                    excl.parent.mkdir(parents=True, exist_ok=True)
                    ignore_lines = [
                        SANDBOX_META_FILENAME,
                        ".threadline-tmp/",
                        ".threadline-pycache/",
                        ".threadline-baseline/",
                        *[f"/{item['rel_path']}" for item in hydrated_links],
                    ]
                    existing_excl = excl.read_text(encoding="utf-8", errors="replace") if excl.is_file() else ""
                    excl.write_text(existing_excl.rstrip() + "\n" + "\n".join(ignore_lines) + "\n", encoding="utf-8")
        except OSError:
            pass

    main_baseline_hashes = initial_hashes
    if rel_sub:
        checked_path(sandbox_root, rel_sub)
    exec_cwd = (sandbox_root / rel_sub) if rel_sub and (sandbox_root / rel_sub).is_dir() else sandbox_root

    meta: dict[str, Any] = {
        "kind": kind,
        "primary_root": str(primary_root),
        "workspace": str(ws_resolved),
        "rel_sub": rel_sub,
        "sandbox_root": str(sandbox_root),
        "exec_cwd": str(exec_cwd),
        "base_sha": base_sha,
        "include_dirty": include_dirty,
        "hydrated_links": hydrated_links,
        "tmp_dir": str(tmp_dir),
        "pycache_dir": str(pycache_dir),
        "main_baseline_hashes": main_baseline_hashes,
        "created_at": time.time(),
    }
    atomic_write_private_json(sandbox_root / SANDBOX_META_FILENAME, meta)
    return meta


def remove_isolated_sandbox(primary_or_ws: Path, sandbox_root: Path) -> None:
    """安全清理 Git Worktree 或非 Git APFS 隔离沙箱（绝不追踪删除水合软链指向的主目录真实依赖）。"""
    if sandbox_root.is_symlink():
        raise ValueError("拒绝通过软链删除隔离目录")
    git_root = find_git_root(primary_or_ws)
    primary = (git_root or primary_or_ws).resolve()
    sandbox_root = sandbox_root.resolve()
    if primary == sandbox_root or sandbox_root in primary.parents or primary in sandbox_root.parents:
        raise ValueError("拒绝清理与主工作区重叠的目录")
    # rmtree 不跟随目录内软链。禁止读取待删沙箱提供的 unlink 路径。
    if git_root is not None and (sandbox_root / ".git").exists():
        remove_isolated_worktree(git_root, sandbox_root)
    if sandbox_root.exists():
        shutil.rmtree(sandbox_root)
    _seal_path(sandbox_root).unlink(missing_ok=True)


def _is_internal_or_hydrated(rel_path: str, hydrated_rels: set[str]) -> bool:
    parts = Path(rel_path).parts
    if not parts:
        return True
    top = parts[0]
    if top in SANDBOX_INTERNAL_NAMES or rel_path in hydrated_rels or top in hydrated_rels:
        return True
    if "__pycache__" in parts or rel_path.endswith(".pyc"):
        return True
    return False


def compute_sandbox_changeset(
    sandbox_root: Path,
    meta: dict[str, Any] | None = None,
    *,
    max_changed_files: int = 300,
    max_file_bytes: int = 16 * 1024 * 1024,
    max_diff_chars: int = 10000,
) -> dict[str, Any]:
    """统一计算 Git 水合工作树或非 Git APFS 隔离区的变更集、SHA-256 指纹与脱敏 Unified Diff。"""
    root = sandbox_root.resolve(strict=True)
    loaded_meta = meta or load_sandbox_metadata(root) or {}
    kind = str(loaded_meta.get("kind") or ("git_worktree" if (root / ".git").exists() else "apfs_staging"))
    hydrated_rels = {
        str(item.get("rel_path") or "")
        for item in (loaded_meta.get("hydrated_links") or [])
        if item.get("rel_path")
    }
    base_sha = str(loaded_meta.get("base_sha") or "HEAD")

    candidates: list[str] = []
    if kind == "git_worktree":
        diff_names = _git(root, "diff", "--name-status", "-z", "--no-renames", base_sha)
        if diff_names.returncode != 0:
            raise RuntimeError("无法相对隔离基线提交计算变更集")
        toks = diff_names.stdout.split(b"\0")
        idx = 0
        while idx + 1 < len(toks):
            st_tok, p_tok = toks[idx], toks[idx + 1]
            idx += 2
            if st_tok and p_tok:
                rel = p_tok.decode("utf-8", errors="strict")
                if rel and not _is_internal_or_hydrated(rel, hydrated_rels):
                    candidates.append(rel)
        untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout.split(b"\0")
        for raw in untracked:
            if not raw:
                continue
            rel = raw.decode("utf-8", errors="strict")
            if rel and ".git" not in Path(rel).parts and not _is_internal_or_hydrated(rel, hydrated_rels):
                candidates.append(rel)
    else:
        baseline_hashes: dict[str, str] = dict(loaded_meta.get("main_baseline_hashes") or {})
        curr_hashes = _capture_flat_tree_hashes(root, ignore_rels=hydrated_rels)
        # 检查新增软链，跳过临时目录、依赖与基线。
        for current, dirs, names in os.walk(root):
            for name in dirs + names:
                entry = Path(current) / name
                rel = str(entry.relative_to(root))
                if entry.is_symlink() and rel not in hydrated_rels:
                    raise RuntimeError(f"工作区变更包含未授权的符号链接：{rel}")
            dirs[:] = [d for d in dirs if d not in _STAGING_SKIP_NAMES and not d.startswith(".venv")]
        for rel, sha in curr_hashes.items():
            if rel not in baseline_hashes or baseline_hashes[rel] != sha:
                candidates.append(rel)
        for rel in baseline_hashes:
            if rel not in curr_hashes:
                candidates.append(rel)

    unique = sorted(set(candidates))
    if len(unique) > max_changed_files:
        raise RuntimeError(f"单次隔离变更文件数超出上限（{len(unique)} > {max_changed_files}）")

    files: dict[str, str] = {}
    added: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    pairs: list[tuple[str, str]] = []
    baseline_map: dict[str, str] = dict(loaded_meta.get("main_baseline_hashes") or {})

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
        sha = _sha256_file(resolved)
        files[rel] = sha
        if rel in baseline_map:
            modified.append(rel)
        else:
            added.append(rel)
        pairs.append((rel, sha))

    digest = _sha256_bytes(
        json.dumps({"kind": kind, "base_sha": base_sha, "changes": pairs}, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    )

    # 生成可读 Unified Diff（同时包含新增未跟踪文本文件的差异内容）
    diff_chunks: list[str] = []
    if kind == "git_worktree":
        p_res = _git(root, "diff", "-U3", base_sha)
        if p_res.returncode == 0 and p_res.stdout:
            diff_chunks.append(p_res.stdout.decode("utf-8", errors="replace"))
        for rel in added:
            if sum(map(len, diff_chunks)) >= max_diff_chars:
                break
            fp = root / rel
            try:
                if fp.stat().st_size <= 64 * 1024:
                    raw_b = fp.read_bytes()
                    if b"\x00" not in raw_b[:1024]:
                        new_lines = raw_b.decode("utf-8", errors="replace").splitlines()
                        ud = "\n".join(difflib.unified_diff([], new_lines, fromfile="/dev/null", tofile=f"b/{rel}", lineterm=""))
                        if ud:
                            diff_chunks.append(ud)
            except OSError:
                continue
    else:
        for rel in unique:
            old_f = checked_path(root, ".threadline-baseline/" + rel)
            new_f = root / rel
            try:
                if any(f.is_file() and f.stat().st_size > 512 * 1024 for f in (old_f, new_f)):
                    diff_chunks.append(f"{rel}: 大文件，省略预览")
                    continue
                if sum(map(len, diff_chunks)) >= max_diff_chars:
                    break
                old_lines = old_f.read_text(encoding="utf-8", errors="replace").splitlines() if old_f.is_file() else []
                new_lines = new_f.read_text(encoding="utf-8", errors="replace").splitlines() if new_f.is_file() else []
                ud = "\n".join(
                    difflib.unified_diff(
                        old_lines,
                        new_lines,
                        fromfile=f"a/{rel}" if old_f.is_file() else "/dev/null",
                        tofile=f"b/{rel}" if new_f.is_file() else "/dev/null",
                        lineterm="",
                    )
                )
                if ud:
                    diff_chunks.append(ud)
            except OSError:
                continue

    raw_patch = "\n".join(c for c in diff_chunks if c).strip()
    safe_patch, _ = redact_secrets(raw_patch)

    return {
        "kind": kind,
        "worktree": str(root),
        "sandbox_root": str(root),
        "base_sha": base_sha,
        "digest": digest,
        "modified_or_added": sorted(files.keys()),
        "added": sorted(added),
        "modified": sorted(modified),
        "deleted": sorted(deleted),
        "file_hashes": files,
        "diff_excerpt": safe_patch[:max_diff_chars] + ("\n...[patch 已截断]..." if len(safe_patch) > max_diff_chars else ""),
    }


# ---------------------------------------------------------------------------
# 第 1 层确定性代码硬门禁：文件范围校验 + 原样字面量抽检 + Seatbelt 客观执行 verify_cmds
# ---------------------------------------------------------------------------

def _normalize_scope_pattern(raw: str, primary_root: Path, workspace: Path) -> str:
    cleaned = str(raw or "").strip()
    if ":" in cleaned and not Path(cleaned).exists():
        cleaned = cleaned.split(":", 1)[0].strip()
    if not cleaned:
        return ""
    p = Path(cleaned).expanduser()
    if ".." in p.parts:
        raise ValueError("文件范围不能包含上级路径")
    cleaned = cleaned.removeprefix("./")
    if p.is_absolute():
        try:
            return str(p.resolve().relative_to(primary_root.resolve()))
        except ValueError:
            return cleaned.lstrip("/")
    if workspace.resolve() != primary_root.resolve():
        try:
            sub = str(workspace.resolve().relative_to(primary_root.resolve()))
            cand = f"{sub}/{cleaned}"
            if (primary_root / cand).exists() or not (primary_root / cleaned).exists():
                return cand
        except ValueError:
            pass
    return cleaned


def _path_matches_pattern(rel_path: str, pat: str) -> bool:
    norm_pat = pat.rstrip("/")
    if not norm_pat or norm_pat == ".":
        return True
    if rel_path == norm_pat or rel_path.startswith(norm_pat + "/"):
        return True
    return fnmatch.fnmatch(rel_path, pat)


def check_file_scope_and_locks(
    sandbox_root: Path,
    changeset: dict[str, Any],
    *,
    primary_root: Path,
    workspace: Path,
    touch_files: Iterable[str] = (),
    forbidden_files: Iterable[str] = (),
    verbatim_locks: Iterable[str] = (),
) -> dict[str, Any]:
    """确定性核查：1) 改动文件是否越出 touch_files 或触碰 forbidden_files；2) verbatim_locks 字面量是否原样保留。"""
    allowed_pats = [
        p for p in (_normalize_scope_pattern(x, primary_root, workspace) for x in touch_files) if p
    ]
    forbid_pats = [
        p for p in (_normalize_scope_pattern(x, primary_root, workspace) for x in forbidden_files) if p
    ]

    all_touched = sorted(set([*(changeset.get("modified_or_added") or []), *(changeset.get("deleted") or [])]))
    forbidden_hits: list[str] = []
    out_of_scope_hits: list[str] = []

    for rel in all_touched:
        if any(_path_matches_pattern(rel, fp) for fp in forbid_pats):
            forbidden_hits.append(rel)
        elif allowed_pats and not any(_path_matches_pattern(rel, ap) for ap in allowed_pats):
            out_of_scope_hits.append(rel)

    locks = [str(s) for s in verbatim_locks if isinstance(s, str) and s.strip()]
    missing_locks: list[str] = []
    if locks:
        # 扫描所有改动文件及 touch_files 指向的目标文本文件
        search_targets: list[Path] = []
        for rel in changeset.get("modified_or_added") or []:
            fp = sandbox_root / rel
            if fp.is_file():
                search_targets.append(fp)
        for pat in allowed_pats:
            fp = checked_path(sandbox_root, pat) if pat != "." else sandbox_root
            if fp.is_file() and fp not in search_targets:
                search_targets.append(fp)
            elif fp.is_dir():
                for child in fp.rglob("*"):
                    if child.is_file() and not child.is_symlink() and child.stat().st_size <= 512 * 1024 and child not in search_targets:
                        search_targets.append(child)
        corpora: list[str] = []
        for fp in search_targets[:60]:
            try:
                if fp.stat().st_size <= 1024 * 1024:
                    corpora.append(fp.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
        joined = "\n".join(corpora)
        for lock_str in locks:
            if lock_str not in joined:
                missing_locks.append(lock_str)

    scope_ok = not forbidden_hits and not out_of_scope_hits
    locks_ok = not missing_locks
    return {
        "passed": scope_ok and locks_ok,
        "scope_ok": scope_ok,
        "locks_ok": locks_ok,
        "forbidden_hits": forbidden_hits,
        "out_of_scope_hits": out_of_scope_hits,
        "missing_verbatim_locks": missing_locks,
    }


def _build_verify_seatbelt_policy(
    sandbox_root: Path,
    staging_dir: Path,
    *,
    home: Path,
    primary_root: Path,
    hydrated_targets: list[Path],
) -> str:
    def lit(p: Path) -> str:
        return json.dumps(str(p.resolve()), ensure_ascii=False)

    rules = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        '(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty") (literal "/dev/dtracehelper"))',
    ]
    # 严禁测试命令反向修改主工作区或污染水合虚拟环境源目录
    rules.append(f"(deny file-write* (subpath {lit(primary_root)}))")
    for ht in hydrated_targets:
        rules.append(f"(allow file-read* (subpath {lit(ht)}))")
        rules.append(f"(deny file-write* (subpath {lit(ht)}))")
    rules.append(f"(allow file-read* file-write* (subpath {lit(sandbox_root)}))")
    rules.append(f"(allow file-read* file-write* (subpath {lit(staging_dir)}))")
    for s_sub in (*FORBIDDEN_HOME_SUBPATHS, ".codex", ".claude", ".dsh"):
        rules.append(f"(deny file-read* file-write* (subpath {lit(home / s_sub)}))")
    # 默认封锁外网，仅放行本机回环以兼容本地 socket 单测
    rules.append("(deny network*)")
    rules.append('(allow network* (local ip "localhost:*") (remote ip "localhost:*"))')
    rules.append('(allow network* (remote unix-socket))')
    return "\n".join(rules)


def _run_bounded(argv, cwd, env, timeout):
    """持续排空输出管道，仅保留尾部。即使 shell 已退出也回收同组子进程。"""
    from .visual_probe import _kill_process_group

    deadline = time.monotonic() + timeout
    tail = bytearray()
    with selectors.DefaultSelector() as selector, subprocess.Popen(
        argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=True,
    ) as proc:
        try:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                if not selector.select(min(left, 0.1)):
                    if proc.poll() is not None:
                        break
                    continue
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                tail.extend(chunk)
                del tail[:-16384]
            rc = proc.wait(timeout=max(0, deadline - time.monotonic()))
            return rc, tail.decode("utf-8", errors="replace")
        finally:
            _kill_process_group(proc)


def run_isolated_verify_cmds(
    sandbox_root: Path,
    commands: Iterable[str],
    *,
    meta: dict[str, Any] | None = None,
    home: Path,
    timeout_sec: int = 120,
    use_seatbelt: bool = True,
) -> dict[str, Any]:
    """在锁定于隔离沙箱的 Seatbelt 环境中客观执行 verify_cmds，返回真实退出码、报错栈与失败归因。"""
    cmd_list = [str(c).strip() for c in commands if isinstance(c, str) and str(c).strip()]
    if not cmd_list:
        return {"passed": True, "ran_count": 0, "results": [], "failure_kind": "", "error_signature": ""}

    loaded_meta = load_sandbox_metadata(sandbox_root) or {}
    if meta and loaded_meta != meta:
        raise ValueError("验收沙箱与创建记录不符")
    for name in SANDBOX_INTERNAL_NAMES:
        checked_path(sandbox_root, name)
    exec_cwd = Path(str(loaded_meta.get("exec_cwd") or sandbox_root)).resolve()
    primary_root = Path(str(loaded_meta.get("primary_root") or sandbox_root)).resolve()
    tmp_dir = Path(str(loaded_meta.get("tmp_dir") or (sandbox_root / ".threadline-tmp"))).resolve()
    pycache_dir = Path(str(loaded_meta.get("pycache_dir") or (sandbox_root / ".threadline-pycache"))).resolve()
    tmp_dir.mkdir(parents=True, exist_ok=True)
    pycache_dir.mkdir(parents=True, exist_ok=True)

    hydrated_targets: list[Path] = []
    extra_bins: list[str] = []
    for item in loaded_meta.get("hydrated_links") or []:
        rel = item.get("rel_path") or ""
        tdir = item.get("target_dir") or ""
        if tdir and Path(tdir).is_dir():
            hydrated_targets.append(Path(tdir))
        if rel:
            venv_bin = sandbox_root / rel / "bin"
            node_bin = sandbox_root / rel / ".bin"
            if venv_bin.is_dir():
                extra_bins.append(str(venv_bin))
            if node_bin.is_dir():
                extra_bins.append(str(node_bin))

    base_path = os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    merged_path = ":".join([*extra_bins, base_path]) if extra_bins else base_path

    results: list[dict[str, Any]] = []
    all_passed = True
    failure_kind = ""
    sig_parts: list[str] = []

    with tempfile.TemporaryDirectory(prefix="tl-verify-", dir="/private/tmp" if Path("/private/tmp").is_dir() else None) as st_str:
        staging = Path(st_str).resolve()
        can_sb = use_seatbelt and sys.platform == "darwin" and _SANDBOX_EXEC.is_file()
        if use_seatbelt and not can_sb:
            raise RuntimeError("缺少 Seatbelt，拒绝无隔离执行验收命令")
        policy_file = staging / "verify.sb"
        if can_sb:
            policy_file.write_text(
                _build_verify_seatbelt_policy(
                    sandbox_root.resolve(),
                    staging,
                    home=home.resolve(),
                    primary_root=primary_root,
                    hydrated_targets=hydrated_targets,
                ),
                encoding="utf-8",
            )

        env = {
            "PATH": merged_path,
            "HOME": str(home),
            "TMPDIR": str(tmp_dir),
            "THREADLINE_DEPTH": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": str(pycache_dir),
            "LANG": "en_US.UTF-8",
        }

        for cmd_str in cmd_list:
            started = time.monotonic()
            argv = ([str(_SANDBOX_EXEC), "-f", str(policy_file)] if can_sb else []) + ["/bin/sh", "-c", cmd_str]
            timed_out = False
            try:
                rc, out_txt = _run_bounded(argv, str(exec_cwd), env, max(0.1, timeout_sec))
                err_txt = ""
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                rc = 124
                out_txt = (exc.stdout or b"").decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else str(exc.stdout or "")
                err_txt = f"Command timed out after {timeout_sec}s"
            dur_ms = int((time.monotonic() - started) * 1000)
            combined_tail, _ = redact_secrets((out_txt + "\n" + err_txt).strip()[-2400:])
            ok = (rc == 0) and not timed_out
            results.append({
                "command": cmd_str,
                "passed": ok,
                "exit_code": rc,
                "timed_out": timed_out,
                "duration_ms": dur_ms,
                "output_tail": combined_tail,
            })
            if not ok:
                all_passed = False
                low = combined_tail.lower()
                if timed_out or any(kw in low for kw in _ENV_BLOCK_KEYWORDS):
                    failure_kind = failure_kind or "env_blocked"
                else:
                    failure_kind = failure_kind or "code_failure"
                last_lines = [ln.strip() for ln in combined_tail.splitlines() if ln.strip()][-4:]
                # unittest 的耗时会随调度波动。仅对指纹忽略耗时，保留原始日志和断言数值。
                last_lines = [
                    re.sub(r"^(Ran \d+ tests?) in \d+(?:\.\d+)?s$", r"\1", line)
                    for line in last_lines
                ]
                sig_parts.append(f"{cmd_str}|rc={rc}|{'/'.join(last_lines)[:240]}")
                break

    err_sig = _sha256_bytes("\n".join(sig_parts).encode("utf-8"))[:16] if sig_parts else ""
    return {
        "passed": all_passed,
        "ran_count": len(results),
        "results": results,
        "failure_kind": failure_kind,
        "error_signature": err_sig,
    }


# ---------------------------------------------------------------------------
# 沙箱预追平合体测试（Pre-Rebase & Combined Verify）+ 0600 逐文件备份合入与一键 Undo
# ---------------------------------------------------------------------------

def _read_sandbox_base_bytes(sandbox_root: Path, meta: dict[str, Any], rel_path: str) -> bytes | None:
    kind = str(meta.get("kind") or "git_worktree")
    if kind == "git_worktree":
        base_sha = str(meta.get("base_sha") or "HEAD")
        res = _git(sandbox_root, "show", f"{base_sha}:{rel_path}")
        return res.stdout if res.returncode == 0 else None
    base_f = checked_path(sandbox_root, ".threadline-baseline/" + rel_path)
    if file_hash(base_f) != meta["main_baseline_hashes"].get(rel_path):
        raise ValueError("三方合并基线文件已被更改")
    return base_f.read_bytes() if base_f.is_file() else None


def _three_way_merge_bytes(base_bytes: bytes, sandbox_bytes: bytes, main_bytes: bytes) -> tuple[bool, bytes]:
    """调用 `git merge-file -p` 执行内存级三方文本合并；二进制或存在行级冲突时返回 (False, b'')。"""
    if b"\x00" in base_bytes[:2048] or b"\x00" in sandbox_bytes[:2048] or b"\x00" in main_bytes[:2048]:
        return (True, sandbox_bytes) if sandbox_bytes == main_bytes else (False, b"")
    with tempfile.TemporaryDirectory(prefix="tl-3way-") as tmp:
        td = Path(tmp)
        f_curr = td / "sandbox"
        f_base = td / "base"
        f_other = td / "main"
        f_curr.write_bytes(sandbox_bytes)
        f_base.write_bytes(base_bytes)
        f_other.write_bytes(main_bytes)
        res = subprocess.run(
            ["git", "merge-file", "-p", "-L", "sandbox", "-L", "base", "-L", "main", str(f_curr), str(f_base), str(f_other)],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if res.returncode == 0:
            return True, res.stdout
        return False, res.stdout


def pre_rebase_and_apply_sandbox(
    sandbox_root: Path,
    *,
    backups_dir: Path,
    task_slug: str,
    exchange_id: str,
    verify_cmds: Iterable[str] = (),
    home: Path,
    force: bool = False,
    verify_timeout_sec: int = 120,
    expected_digest: str = "",
) -> dict[str, Any]:
    """先在隔离沙箱内追平主目录期间的新增改动并重跑合体测试，全绿后再生成 0600 逐文件备份并原子写入主目录。"""
    sb_root = sandbox_root.resolve(strict=True)
    meta = load_sandbox_metadata(sb_root)
    if meta is None:
        raise ValueError(f"隔离沙箱缺少元数据文件：{sb_root}")

    primary_root = Path(str(meta["primary_root"])).resolve(strict=True)
    hydrated_rels = {
        str(item.get("rel_path") or "")
        for item in (meta.get("hydrated_links") or [])
        if item.get("rel_path")
    }

    cs = compute_sandbox_changeset(sb_root, meta)
    if expected_digest and cs["digest"] != expected_digest:
        raise ValueError("沙箱内容与已验收的变更不符")
    sb_touched = set([*cs["modified_or_added"], *cs["deleted"]])
    if not sb_touched:
        return {"applied": False, "reason": "隔离沙箱内无任何有效文件变更", "changeset": cs}

    # 1. 检测主目录自该工单启动以来有哪些文件发生了变化
    orig_main_hashes: dict[str, str] = dict(meta.get("main_baseline_hashes") or {})
    if meta["kind"] == "git_worktree" and not force:
        # 未镜像的 WIP、被忽略或超出镜像上限的原件，不能被当成新文件覆盖。
        for rel in sb_touched:
            base = _read_sandbox_base_bytes(sb_root, meta, rel)
            if (_sha256_bytes(base) if base is not None else None) != orig_main_hashes.get(rel):
                raise ValueError(f"隔离基线未包含派单时的主目录原件，拒绝覆盖：{rel}")
    curr_main_hashes = _capture_flat_tree_hashes(primary_root, ignore_rels=hydrated_rels, home=home)

    main_drifted_files: list[str] = []
    for rel, sha in curr_main_hashes.items():
        if orig_main_hashes.get(rel) != sha:
            main_drifted_files.append(rel)
    for rel in orig_main_hashes:
        if rel not in curr_main_hashes:
            main_drifted_files.append(rel)
    main_drifted_files = sorted(set(main_drifted_files))

    pre_rebased = False
    combined_verify_report: dict[str, Any] | None = None

    # 2. 若主目录发生过变化（如先合入了并行工单 A，或用户编辑了其他文件）：先在当前沙箱追平并跑合体测试！
    if main_drifted_files and not force:
        conflicts: list[str] = []
        staged_merges: dict[str, bytes | None] = {}

        if len(main_drifted_files) > 300:
            raise ValueError("主目录变化超过 300 个文件，请重新派单")
        merge_budget = 64 * 1024 * 1024
        for rel in main_drifted_files:
            main_fp = checked_path(primary_root, rel)
            main_exists = main_fp.is_file() and not main_fp.is_symlink()
            if main_exists:
                merge_budget -= main_fp.stat().st_size
                if merge_budget < 0:
                    raise ValueError("预追平内容超过 64 MiB，请重新派单")
            if rel not in sb_touched:
                staged_merges[rel] = main_fp.read_bytes() if main_exists else None
                continue
            # 同一文件在主目录与沙箱均被改动 -> 尝试三方合并
            sb_fp = checked_path(sb_root, rel)
            sb_exists = sb_fp.is_file() and not sb_fp.is_symlink()
            if not main_exists and not sb_exists:
                continue
            if not main_exists or not sb_exists:
                conflicts.append(rel)
                continue
            base_b = _read_sandbox_base_bytes(sb_root, meta, rel)
            if base_b is None or _sha256_bytes(base_b) != orig_main_hashes.get(rel):
                if file_hash(sb_fp) != file_hash(main_fp):
                    conflicts.append(rel)
                continue
            ok_merge, merged_b = _three_way_merge_bytes(base_b, sb_fp.read_bytes(), main_fp.read_bytes())
            if not ok_merge:
                conflicts.append(rel)
            else:
                staged_merges[rel] = merged_b

        if conflicts:
            return {
                "applied": False,
                "conflict": True,
                "conflicting_files": conflicts,
                "reason": (
                    f"主目录在派单期间同步修改了同一文件且存在行级冲突（{', '.join(conflicts)}）。"
                    "主目录保持完好；可调用 peer_iterate 让执行端在隔离沙箱内消解冲突后再合入。"
                ),
            }

        # 在沙箱内逐文件追平。验证失败保留现场，必须重新返工验收。
        for rel, content_or_none in staged_merges.items():
            target_in_sb = checked_path(sb_root, rel)
            if content_or_none is None:
                if target_in_sb.is_file() and not target_in_sb.is_symlink():
                    target_in_sb.unlink()
            else:
                target_in_sb.parent.mkdir(parents=True, exist_ok=True)
                # 不直接覆盖潜在硬链接的 inode。
                with tempfile.NamedTemporaryFile(dir=target_in_sb.parent, delete=False) as stage:
                    try:
                        stage.write(content_or_none)
                        stage.flush()
                        if target_in_sb.exists():
                            os.fchmod(stage.fileno(), target_in_sb.stat().st_mode & 0o777)
                        os.replace(stage.name, target_in_sb)
                    finally:
                        Path(stage.name).unlink(missing_ok=True)
        pre_rebased = True

        cmd_list = [str(c).strip() for c in verify_cmds if isinstance(c, str) and str(c).strip()]
        if cmd_list:
            before_verify = compute_sandbox_changeset(sb_root, meta)["digest"]
            combined_verify_report = run_isolated_verify_cmds(
                sb_root,
                cmd_list,
                meta=meta,
                home=home,
                timeout_sec=verify_timeout_sec,
            )
            if load_sandbox_metadata(sb_root) != meta or compute_sandbox_changeset(sb_root, meta)["digest"] != before_verify:
                raise ValueError("合体验证修改了待合入的沙箱文件，请重新验收")
            if not combined_verify_report["passed"]:
                return {
                    "applied": False,
                    "combined_verify_failed": True,
                    "pre_rebased_files": main_drifted_files,
                    "verify_report": combined_verify_report,
                    "reason": (
                        "隔离沙箱追平主目录最新改动后，合体测试未通过（主目录毫发无损）。"
                        "请调用 peer_iterate 让执行端在已追平的沙箱内修复兼容性后再合入。"
                    ),
                }

    # 3. 验证结束后才占用目录锁。仅回写工单原本触碰的文件。
    if any(Path(label).name != label for label in (task_slug, exchange_id)):
        raise ValueError("非法备份标识")
    with storage_lock(backups_dir):
        if load_sandbox_metadata(sb_root) != meta:
            raise ValueError("沙箱元数据已变化")
        if _capture_flat_tree_hashes(primary_root, ignore_rels=hydrated_rels, home=home) != curr_main_hashes:
            raise ValueError("验证期间主工作区再次变化，请重试")
        files = {}
        expected = {}
        created_dirs = set()
        for rel in sorted(sb_touched):
            src = checked_path(sb_root, rel)
            dst = checked_path(primary_root, rel)
            if is_forbidden_path(dst, home=home):
                raise ValueError(f"敏感路径禁止写入：{rel}")
            incoming = file_hash(src)
            want = cs["file_hashes"].get(rel)
            if pre_rebased and rel in staged_merges:
                merged = staged_merges[rel]
                want = None if merged is None else _sha256_bytes(merged)
            if incoming != want:
                raise ValueError(f"待合入文件已变化：{rel}")
            expected[rel] = curr_main_hashes.get(rel)
            if incoming is not None:
                files[rel] = (src, (dst if dst.exists() else src).stat().st_mode, incoming)
                for parent in dst.parents:
                    if parent == primary_root:
                        break
                    if not parent.exists():
                        created_dirs.add(str(parent.relative_to(primary_root)))
            elif expected[rel] is not None:
                files[rel] = (None, 0, None)

        applied_files = [rel for rel, item in files.items() if item[0] is not None]
        deleted_files = [rel for rel, item in files.items() if item[0] is None]
        bundle_dir = Path(tempfile.mkdtemp(prefix=f"undo-{task_slug}-{exchange_id}-", dir=backups_dir))
        files_store = bundle_dir / "files"

        def write_manifest(saved):
            atomic_write_private_json(bundle_dir / "manifest.json", {
                "task_slug": task_slug,
                "exchange_id": exchange_id,
                "primary_root": str(primary_root),
                "created_at": time.time(),
                "existed_before": {r: {"sha256": h, "mode": m} for r, (_, m, h) in saved.items() if h},
                "added_by_apply": [r for r in applied_files if expected[r] is None],
                "post_apply_hashes": {r: files[r][2] for r in applied_files},
                "deleted_files": deleted_files,
                "created_dirs": sorted(created_dirs, key=lambda x: len(Path(x).parts)),
            })

        try:
            files_store.mkdir(mode=0o700)
            commit_files(primary_root, files, files_store, expected, write_manifest)
        except RecoveryRequired:
            (bundle_dir / ".recovery-required").touch(mode=0o600)
            raise
        except BaseException:
            shutil.rmtree(bundle_dir)
            raise

    return {
        "applied": True,
        "pre_rebased": pre_rebased,
        "main_drifted_files": main_drifted_files,
        "combined_verify_report": combined_verify_report,
        "applied_files": applied_files,
        "deleted_files": deleted_files,
        "undo_bundle_path": str(bundle_dir),
        "digest": cs["digest"],
    }


def undo_applied_bundle(
    workspace: Path,
    undo_bundle_path: str | Path,
    *,
    force: bool = False,
    consume_bundle: bool = True,
) -> dict[str, Any]:
    """根据 0600 逐文件原件备份包无损撤回已合入工单（默认校验合入后文件未被二次手改覆写）。"""
    raw = Path(undo_bundle_path).expanduser()
    if raw.is_symlink() or not raw.name.startswith("undo-"):
        raise ValueError("非法撤回目录")
    bundle = raw.resolve(strict=True)
    with storage_lock(bundle.parent):
        return _undo_locked(workspace, bundle, force, consume_bundle)


def _undo_locked(workspace: Path, bundle: Path, force: bool, consume_bundle: bool) -> dict[str, Any]:
    manifest_file = bundle / "manifest.json"
    if manifest_file.is_symlink() or not manifest_file.is_file():
        raise ValueError(f"未找到有效的撤回备份清单：{manifest_file}")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    primary_root = Path(str(manifest["primary_root"])).resolve(strict=True)

    ws_resolved = workspace.expanduser().resolve()
    ws_git = find_git_root(ws_resolved)
    ws_root = ws_git.resolve() if ws_git is not None else ws_resolved
    if ws_root != primary_root:
        raise ValueError(f"拒绝跨项目执行撤回：备份归属 {primary_root}，当前工作区 {ws_resolved}")

    post_hashes: dict[str, str] = dict(manifest.get("post_apply_hashes") or {})
    files = {}
    expected = {}
    restored_files = []
    removed_added_files = []
    for rel, info in manifest["existed_before"].items():
        backup = checked_path(bundle, "files/" + rel)
        if not backup.is_file() or file_hash(backup) != info["sha256"]:
            raise ValueError(f"备份损坏，拒绝撤回：{rel}")
        files[rel] = (backup, int(info["mode"]), info["sha256"])
        restored_files.append(rel)
    for rel in manifest["added_by_apply"]:
        files[rel] = (None, 0, None)
        removed_added_files.append(rel)
    if set(files) != set(post_hashes).union(manifest["deleted_files"]):
        raise ValueError("备份清单不完整")
    for rel in files:
        current = file_hash(checked_path(primary_root, rel))
        if not force and current != post_hashes.get(rel):
            raise ValueError(f"合入后文件已修改，拒绝覆盖撤回：{rel}")
        expected[rel] = current

    scratch = Path(tempfile.mkdtemp(prefix=".rollback-", dir=bundle.parent))
    try:
        commit_files(primary_root, files, scratch, expected)
    except RecoveryRequired:
        raise
    except BaseException:
        shutil.rmtree(scratch)
        raise
    shutil.rmtree(scratch)
    remove_empty_dirs(primary_root, manifest.get("created_dirs", []))
    if consume_bundle:
        shutil.rmtree(bundle)

    return {
        "undone": True,
        "bundle_cleaned": bool(consume_bundle and not bundle.exists()),
        "task_slug": manifest.get("task_slug", ""),
        "exchange_id": manifest.get("exchange_id", ""),
        "restored_files": sorted(restored_files),
        "removed_added_files": sorted(removed_added_files),
    }


def prune_threadline_storage(
    *,
    worktrees_dir: Path,
    backups_dir: Path,
    runs_dir: Path,
    active_sandbox_paths: set[str] | None = None,
    max_sandbox_age_hours: float = 12.0,
    max_undo_per_project: int = 3,
    max_undo_age_hours: float = 24.0,
    max_run_logs: int = 15,
) -> dict[str, int]:
    """全链路零工程垃圾有界回收器：清理悬空沙箱/截图、超额或过期 undo 备份包与旧运行日志。"""
    now = time.time()
    active_set = {str(Path(p).resolve()) for p in (active_sandbox_paths or set()) if p}
    removed_sandboxes = 0
    removed_backups = 0
    removed_logs = 0

    # 1. 清理超期孤儿隔离沙箱（默认 >12h；活跃在途单在有效期内保留）
    if worktrees_dir.is_dir():
        sb_cutoff = now - max_sandbox_age_hours * 3600.0
        for entry in list(worktrees_dir.iterdir()):
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                resolved_e = str(entry.resolve())
                if resolved_e in active_set:
                    continue
                if entry.stat().st_mtime <= sb_cutoff:
                    meta = load_sandbox_metadata(entry)
                    if not meta:
                        continue
                    p_root = Path(meta["primary_root"])
                    remove_isolated_sandbox(p_root, entry)
                    if not entry.exists():
                        removed_sandboxes += 1
            except (OSError, ValueError):
                continue

    # 2. 环形淘汰 backups_dir：每个项目最多保留最近 max_undo_per_project 个且不超过 max_undo_age_hours 的备份包
    with storage_lock(backups_dir):
        bak_cutoff = now - max_undo_age_hours * 3600.0
        bundles_by_proj: dict[str, list[tuple[float, Path]]] = {}
        patch_files: list[tuple[float, Path]] = []
        for item in list(backups_dir.iterdir()):
            try:
                if item.is_symlink() or (item / ".recovery-required").exists():
                    continue
                if item.is_dir() and item.name.startswith("undo-"):
                    mf = item / "manifest.json"
                    if not mf.is_file():
                        shutil.rmtree(item)
                        removed_backups += 1
                        continue
                    data = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
                    ts = float(data.get("created_at") or item.stat().st_mtime)
                    proj = str(data.get("primary_root") or "__unknown__")
                    if ts < bak_cutoff:
                        shutil.rmtree(item)
                        removed_backups += 1
                    else:
                        bundles_by_proj.setdefault(proj, []).append((ts, item))
                elif item.is_file() and item.match("pre-apply-*.patch"):
                    ts = item.stat().st_mtime
                    if ts < bak_cutoff:
                        item.unlink()
                        removed_backups += 1
                    else:
                        patch_files.append((ts, item))
            except (OSError, ValueError):
                continue

        for _proj, items in bundles_by_proj.items():
            items.sort(key=lambda x: x[0], reverse=True)
            for _ts, extra_dir in items[max_undo_per_project:]:
                try:
                    shutil.rmtree(extra_dir)
                    removed_backups += 1
                except OSError:
                    continue

        patch_files.sort(key=lambda x: x[0], reverse=True)
        for _ts, extra_patch in patch_files[max_undo_per_project:]:
            try:
                extra_patch.unlink()
                removed_backups += 1
            except OSError:
                pass

    # 3. 环形淘汰 runs_dir：清理残留 spec 文件并仅保留最近 max_run_logs 条 jsonl 日志
    if runs_dir.is_dir():
        jsonl_logs: list[tuple[float, Path]] = []
        for item in list(runs_dir.iterdir()):
            try:
                if item.name.startswith(".rw-slot-"):
                    continue
                if item.name.endswith(".spec.json") and item.stat().st_mtime < (now - 3600.0):
                    item.unlink()
                    removed_logs += 1
                elif item.name.endswith(".jsonl") and item.is_file():
                    jsonl_logs.append((item.stat().st_mtime, item))
            except OSError:
                continue
        jsonl_logs.sort(key=lambda x: x[0], reverse=True)
        for _ts, old_log in jsonl_logs[max_run_logs:]:
            try:
                old_log.unlink()
                removed_logs += 1
            except OSError:
                pass

    return {
        "removed_sandboxes": removed_sandboxes,
        "removed_backups": removed_backups,
        "removed_logs": removed_logs,
    }
