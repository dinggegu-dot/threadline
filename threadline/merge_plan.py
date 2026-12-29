"""合入前计算。预览和写入使用相同的文件集合、三方合并结果及版本条件。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import difflib
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Iterator

from .config import fence_untrusted_history, is_forbidden_path, redact_secrets
from .file_metadata import check_creation_metadata, check_replaceable
from .file_transaction import (
    RecoveryRequired, checked_path, commit_files, file_hash, remove_empty_dirs, replace_file,
)
from .git_commands import changed_paths, git as _git


def _digest(value: bytes | None) -> str | None:
    return hashlib.sha256(value).hexdigest() if value is not None else None


def _git_names(primary: Path, *args: str) -> set[str]:
    data = _git(primary, *args, check=True).stdout
    return {item.decode("utf-8") for item in data.split(b"\0") if item}


def _verification_inputs(primary: Path, meta: dict, touched: set[str], drift: list[str],
                         current: dict[str, str]) -> tuple[set[str], list[str]]:
    """只为复验临时同步项目文件。尊重 Git 忽略项和派单时明确省略的本地改动。"""
    paths = set(drift) - touched
    if meta["kind"] != "git_worktree":
        return paths, []
    if paths:
        visible = _git_names(primary, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
        # 保留已从主目录删除的文件，以便在隔离区临时同步删除。
        paths = {rel for rel in paths if rel not in current or rel in visible}
    if meta.get("include_dirty", True):
        return paths, []
    omitted = set(changed_paths(primary, meta["base_sha"]))
    omitted.update(_git_names(primary, "ls-files", "--others", "--exclude-standard", "-z"))
    omitted.difference_update(touched)
    return paths - omitted, sorted(omitted)


def _read_checked(path: Path, expected: str | None) -> bytes | None:
    data = path.read_bytes() if expected is not None else None
    if _digest(data) != expected or (data is None and path.exists()):
        raise ValueError(f"文件在计算合入计划期间变化：{path.name}")
    return data


def _base_bytes(root: Path, meta: dict, rel: str) -> bytes | None:
    if meta["kind"] == "git_worktree":
        res = _git(root, "cat-file", "blob", f"{meta['base_sha']}:{rel}")
        return res.stdout if res.returncode == 0 else None
    return _read_checked(checked_path(root, ".threadline-baseline/" + rel),
                         meta["main_baseline_hashes"].get(rel))


def _merge(base: bytes, proposed: bytes, main: bytes) -> bytes | None:
    """不调用项目中的合并驱动。只有三方合并成功的内容才参与后续验收。"""
    if any(b"\x00" in buf[:8192] for buf in (base, proposed, main)):
        return None
    with tempfile.TemporaryDirectory(prefix="tl-merge-") as tmp:
        paths = [Path(tmp) / name for name in ("sandbox", "base", "main")]
        for path, data in zip(paths, (proposed, base, main)):
            path.write_bytes(data)
        proc = _git(Path(tmp), "merge-file", "-p", *map(str, paths), timeout=10)
        return proc.stdout if proc.returncode == 0 else None


@dataclass(frozen=True)
class MergePlan:
    sandbox: Path
    primary: Path
    changes: dict[str, Any]
    current: dict[str, str]
    current_modes: dict[str, int]
    drift: list[str]
    # 含仅用于复验的主目录变化。只有 targets 才能写回主目录。
    overlay: dict[str, bytes | None]
    targets: list[str]
    modes: dict[str, int]
    conflicts: list[str]
    unverified: list[str]
    preserved_modes: dict[str, str]
    auto_merged: list[str]
    commands: list[str]
    review_token: str

    def incoming_hash(self, rel: str) -> str | None:
        if rel in self.overlay:
            return _digest(self.overlay[rel])
        return self.changes["file_hashes"].get(rel)

    def blocked(self) -> dict[str, Any] | None:
        if self.unverified:
            return {
                "unverified_files": self.unverified, "next_action": "redispatch",
                "reason": "派单时选择不带入未提交改动，无法在当前版本上复验。请先核对列出的文件，"
                          "或在允许带入改动后重新派单。",
            }
        if self.conflicts:
            return {
                "conflict": True, "conflicting_files": self.conflicts,
                "reason": "两边的改动无法自动合并。请核对冲突文件，在隔离区返工后重新预览。",
            }
        if not self.targets:
            return {"reason": "隔离区没有需要写回的变化。请核对主目录，确认后可丢弃工单。"}
        return None

    def preview(self, blocked: dict[str, Any] | None) -> dict[str, Any]:
        added = [p for p in self.targets if p not in self.current]
        deleted = [p for p in self.targets if self.incoming_hash(p) is None]
        modified = sorted(set(self.targets) - set(added) - set(deleted))
        diff, omitted = _excerpt(self)
        result = {
            "can_apply": not blocked,
            "added": added, "modified": modified, "deleted": deleted,
            "counts": {"added": len(added), "modified": len(modified), "deleted": len(deleted),
                       "conflicts": len(self.conflicts), "main_drift": len(self.drift)},
            "main_drifted_files": self.drift,
            "auto_merged": self.auto_merged,
            "preserved_permissions": self.preserved_modes,
            "verify_command_count": len(self.commands),
            "will_reverify": bool(not blocked and self.commands),
            "diff_evidence": fence_untrusted_history(diff),
            "diff_incomplete": omitted,
            "next_action": "confirm_apply" if not blocked else "iterate" if self.targets or self.conflicts else "discard",
        }
        if blocked:
            result.update(blocked)
        else:
            result["review_token"] = self.review_token
        return result


def build_plan(root: Path, meta: dict, cs: dict, current: dict[str, str],
               current_modes: dict[str, int], *,
               exchange_id: str, commands: list[str], home: Path, force: bool, check_locks: bool) -> MergePlan:
    """先检查路径和基线，再计算实际会写入的字节。不运行项目命令。"""
    primary = Path(meta["primary_root"]).resolve(strict=True)
    original = meta["main_baseline_hashes"]
    touched = set(cs["modified_or_added"]) | set(cs["deleted"])
    original_modes = meta.get("main_baseline_modes", current_modes)
    drift = sorted(rel for rel in original.keys() | current.keys()
                   if original.get(rel) != current.get(rel) or original_modes.get(rel) != current_modes.get(rel))
    # 无复验和锁定原文时，无关文件只参与确认版本，不在沙箱复刻。
    sync = bool(commands or check_locks)
    inputs, unverified = _verification_inputs(primary, meta, touched, drift, current) if sync else (set(), [])
    if len(inputs) > 300:
        raise ValueError("主目录变化超过 300 个文件，请重新派单")
    overlay: dict[str, bytes | None] = {}
    conflicts = []
    targets = []
    modes = {}
    preserved_modes = {}
    auto_merged = []
    budget = 64 * 1024 * 1024
    for rel in sorted(touched | inputs):
        dst = checked_path(primary, rel)
        src = checked_path(root, rel)
        if is_forbidden_path(dst, home=home):
            raise ValueError(f"敏感路径禁止写入：{rel}")
        now = current.get(rel)
        if (dst.is_dir() or src.is_dir()) and rel in drift:
            raise ValueError(f"主目录文件和目录类型已互换，无法安全同步：{rel}。请按当前主目录重新派单。")
        if file_hash(dst) != now:
            raise ValueError(f"主目录文件未纳入扫描或已变化：{rel}")
        incoming = cs["file_hashes"].get(rel)
        base = None
        if rel in touched:
            if file_hash(src) != incoming:
                raise ValueError(f"待合入文件已变化：{rel}")
            if not force and meta["kind"] == "git_worktree":
                base = _base_bytes(root, meta, rel)
                if _digest(base) != original.get(rel):
                    raise ValueError(f"隔离基线未包含派单时的主目录原件，拒绝覆盖：{rel}")
            # 既有原件保留权限。命令也必须在将要写回的权限下通过。
            if now and incoming and (src.stat().st_mode & 0o777) != current_modes[rel]:
                preserved_modes[rel] = format(current_modes[rel], "04o")
                if sync and commands:
                    budget -= src.stat().st_size
                    if budget < 0:
                        raise ValueError("同步文件内容超过 64 MiB，请重新派单")
                    overlay[rel] = _read_checked(src, incoming)
            if now == incoming:
                continue
        # force 只决定冲突目标的取舍，不得跳过其他文件的同步与验收。
        if rel in inputs or (not force and rel in drift):
            budget -= dst.stat().st_size if now is not None else 0
            if budget < 0:
                raise ValueError("预追平内容超过 64 MiB，请重新派单")
            main_bytes = _read_checked(dst, now)
            if rel not in touched:
                overlay[rel] = main_bytes
                continue
            if now is None or incoming is None or rel not in original:
                conflicts.append(rel)
                continue
            if base is None:
                base = _base_bytes(root, meta, rel)
            proposed = _read_checked(src, incoming)
            if base is None or main_bytes is None or proposed is None:
                raise ValueError(f"无法确认三方合并基线：{rel}")
            merged = proposed if main_bytes == base else _merge(base, proposed, main_bytes)
            if merged is None:
                conflicts.append(rel)
                continue
            overlay[rel] = merged
            if merged == main_bytes:
                continue
            if main_bytes != base:
                auto_merged.append(rel)
        if now is not None:
            check_replaceable(dst)
        if incoming is not None:
            check_creation_metadata(dst)
        targets.append(rel)
        modes[rel] = ((dst if now else src).stat().st_mode & 0o777) if incoming else 0

    # 这是乐观并发检查，不是权限凭证。确认不跨轮次、主目录快照或验收命令复用。
    binding = [exchange_id, str(primary), cs["digest"], current, current_modes, commands, modes, conflicts,
               {p: _digest(data) for p, data in overlay.items()}]
    token = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return MergePlan(
        sandbox=root, primary=primary, changes=cs, current=current, current_modes=current_modes,
        drift=drift, overlay=overlay, targets=targets, modes=modes, conflicts=conflicts, unverified=unverified,
        preserved_modes=preserved_modes, auto_merged=auto_merged, commands=commands, review_token=token,
    )


def _excerpt(plan: MergePlan, limit: int = 6000) -> tuple[str, bool]:
    """对比当前原件和将写入的内容。先脱敏再截取，二进制和大文件只列文件名。"""
    lines = []
    incomplete = False
    for rel in plan.targets:
        if limit <= 0:
            return "".join(lines), True
        dst = checked_path(plan.primary, rel)
        src = checked_path(plan.sandbox, rel)
        old_sha, new_sha = plan.current.get(rel), plan.incoming_hash(rel)
        merged = plan.overlay.get(rel)
        if ((old_sha and dst.stat().st_size > 128 * 1024)
                or (new_sha and (len(merged) if merged is not None else src.stat().st_size) > 128 * 1024)):
            incomplete = True
            continue
        before = _read_checked(dst, old_sha) or b""
        after = merged if merged is not None else (_read_checked(src, new_sha) or b"")
        try:
            if b"\x00" in before or b"\x00" in after:
                incomplete = True
                continue
            old, old_hits = redact_secrets(before.decode("utf-8"))
            new, new_hits = redact_secrets(after.decode("utf-8"))
        except UnicodeDecodeError:
            incomplete = True
            continue
        incomplete |= bool(old_hits or new_hits)
        for line in difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                         fromfile=f"a/{rel}" if old_sha else "/dev/null",
                                         tofile=f"b/{rel}" if new_sha else "/dev/null"):
            if not line.endswith("\n"):
                line += "\n\\ No newline at end of file\n"
            if len(line) > limit:
                return "".join(lines) + line[:limit], True
            lines.append(line)
            limit -= len(line)
    return "".join(lines), incomplete


@contextmanager
def prepared_sources(plan: MergePlan) -> Iterator[dict[str, Path | None]]:
    """合并结果放在隔离区之外，验收命令无法改写写回源。"""
    with tempfile.TemporaryDirectory(prefix="tl-plan-", dir=plan.sandbox.parent) as tmp:
        sources = {}
        for i, (rel, data) in enumerate(plan.overlay.items()):
            path = None
            if data is not None:
                path = Path(tmp) / str(i)
                with path.open("xb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(data)
            sources[rel] = path
        yield sources


@contextmanager
def verification_overlay(plan: MergePlan, sources: dict[str, Path | None]) -> Iterator[None]:
    """临时同步主目录改动。失败和重试不应让用户的文件变成下一轮工单改动。"""
    if not sources:
        yield
        return
    originals = Path(tempfile.mkdtemp(prefix="tl-originals-", dir=plan.sandbox.parent))
    saved = {}
    try:
        files = {}
        expected = {}
        for rel, src in sources.items():
            local = checked_path(plan.sandbox, rel)
            expected[rel] = file_hash(local)
            mode = 0
            if src is not None:
                mode = plan.current_modes[rel]
            files[rel] = (src, mode, _digest(plan.overlay[rel]))
        created = commit_files(plan.sandbox, files, originals, expected, saved.update)
        try:
            yield
        finally:
            failed = []
            for rel, (src, mode, digest) in reversed(list(saved.items())):
                try:
                    replace_file(checked_path(plan.sandbox, rel), src, mode, files[rel][2], digest,
                                 expected_mode=files[rel][1])
                except (OSError, ValueError):
                    failed.append(rel)
            remove_empty_dirs(plan.sandbox, created)
            if failed:
                raise RecoveryRequired(f"验收期间文件变化，已停止合入。请核对 {failed}，隔离区原件位于 {originals}")
    except RecoveryRequired:
        raise
    except BaseException:
        shutil.rmtree(originals)
        raise
    else:
        shutil.rmtree(originals)
