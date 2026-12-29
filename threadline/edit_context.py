"""派单时让文件摘录、项目规则和附件来自同一份 Git 基线。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .file_transaction import checked_path
from .git_truth import collect_disk_truth


@dataclass(frozen=True)
class EditContext:
    workspace: Path
    git_root: Path | None
    focus: tuple[Path, ...]
    dirty: list[dict]


def _committed_focus(primary: Path, sandbox: Path, source: Path) -> Path:
    if source == primary:
        return sandbox
    if source in primary.parents:
        raise ValueError("只使用已提交版本时，请把附加目录限定在当前项目内或选择独立的外部资料")
    if primary not in source.parents:
        return source  # 用户显式指定的独立外部资料仍按原授权读取。
    relative = str(source.relative_to(primary))
    target = checked_path(sandbox, relative)
    if not target.exists() or target.is_dir() != source.is_dir():
        raise ValueError(f"已提交版本中没有对应的附件，请核对 --no-dirty 和附加路径：{relative}")
    return target


def for_edit(workspace: Path, meta: dict, focus: tuple[Path, ...] = ()) -> EditContext:
    git_root = Path(meta["primary_root"]) if meta["kind"] == "git_worktree" else None
    if git_root is not None and not meta.get("include_dirty", True):
        sandbox = Path(meta["sandbox_root"])
        selected = tuple(_committed_focus(git_root, sandbox, path) for path in focus)
        return EditContext(Path(meta["exec_cwd"]), sandbox, selected, [])
    disk = collect_disk_truth(workspace, include_diff=False)
    return EditContext(workspace, git_root, focus, disk.get("dirty_files") or [])


def related_for_edit(meta: dict, linked: tuple[Path, ...]) -> tuple[Path, ...]:
    if meta["kind"] != "git_worktree" or meta.get("include_dirty", True):
        return linked
    primary = Path(meta["primary_root"])
    # 同仓目录已在副本中。原仓或它的父目录不再作为只读附件隐式授予。
    return tuple(p for p in linked if p != primary and p not in primary.parents and primary not in p.parents)
