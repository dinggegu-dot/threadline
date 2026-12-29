"""文件范围在派单预检和隔离区验收中共用的路径语义。"""
from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
import re
import stat
import sys

from .ast_slicer import parse_file_symbol_spec


_GLOB = re.compile(r"[*?\[]")


def scope_entries(values: list[str] | None) -> list[str]:
    """省略列表表示不限制。显式空白条目不能静默扩大授权。"""
    if values is None:
        return []
    if not isinstance(values, (tuple, list)) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError("文件范围必须是非空路径列表。无需限制时请省略该参数。")
    return [value.strip() for value in values]


def task_contract(head: dict) -> dict:
    """损坏的旧记录仍可列出和丢弃，不能按无限制工单继续执行。"""
    spec = head.get("spec")
    for key in ("touch_files", "forbidden_files", "verify_cmds", "verbatim_locks", "cooperative_files"):
        if key == "cooperative_files" and isinstance(spec, dict) and key not in spec:
            continue
        if key == "verbatim_locks" and head.get("kind") == "elevate":
            continue
        values = spec.get(key) if isinstance(spec, dict) else None
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"工单契约缺少有效的 {key}，请核对原任务并重新派单。")
    return dict(spec)


def normalize_scope_pattern(raw: str, primary_root: Path, workspace: Path) -> str:
    """把工作目录相对或项目内的绝对范围转换成项目根相对范围。"""
    path_text, symbol = parse_file_symbol_spec(raw)
    if not path_text:
        raise ValueError("文件范围不能为空")
    if "\0" in path_text:
        raise ValueError("文件范围不能包含空字符")
    path = Path(path_text).expanduser()
    if ".." in path.parts:
        raise ValueError("文件范围不能包含上级路径")
    if symbol and not path.name:
        raise ValueError("符号后缀须指定具体文件")

    root = primary_root.resolve()
    try:
        workspace_rel = workspace.resolve().relative_to(root)
    except ValueError as exc:
        raise ValueError("当前工作目录不在项目内") from exc

    if path.is_absolute():
        if sys.platform == "darwin" and len(path.parts) > 2 and path.parts[1] in ("tmp", "var"):
            path = Path("/private").joinpath(*path.parts[1:])
        try:
            rel = path.relative_to(root)
        except ValueError as exc:
            raise ValueError("绝对文件范围不在项目内") from exc
    else:
        # 工作目录是字面锚点，名称中的通配符不能变为授权。
        if _GLOB.search(workspace_rel.as_posix()):
            raise ValueError("当前工作目录名含通配字符，请使用明确的项目内绝对范围")
        rel = workspace_rel / path

    cursor = root
    for part in rel.parts:
        if _GLOB.search(part):
            break
        cursor /= part
        try:
            info = cursor.lstat()
        except (FileNotFoundError, NotADirectoryError):
            break
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"文件范围不能经过符号链接：{cursor.relative_to(root)}")
    return rel.as_posix()


def _relative(value: str) -> str:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "\0" in value:
        return ""
    return path.as_posix()


def path_matches_pattern(rel_path: str, pat: str) -> bool:
    rel, pattern = _relative(rel_path), _relative(pat)
    if not rel or not pattern:
        return False
    if pattern == ".":
        return True
    if _GLOB.search(pattern):
        # 沿用旧版 fnmatch 语义。星号也可以覆盖子目录。
        return fnmatchcase(rel, pattern)
    return rel == pattern or rel.startswith(pattern + "/")


def _compatible_prefixes(a: str, b: str) -> bool:
    return a.startswith(b) or b.startswith(a)


def patterns_overlap(a: str, b: str) -> bool:
    """可证明互斥时返回 False，复杂通配组合按可能重叠处理。"""
    a, b = _relative(a), _relative(b)
    if not a or not b:
        return False
    if a == "." or b == ".":
        return True
    a_glob, b_glob = _GLOB.search(a), _GLOB.search(b)
    if not a_glob and not b_glob:
        return path_matches_pattern(a, b) or path_matches_pattern(b, a)
    if not a_glob:
        a, b, a_glob, b_glob = b, a, b_glob, a_glob
    a_prefix = a[:a_glob.start()]
    if not b_glob:
        # 字面范围含潜在子树，即使当前还没有对应的目录。
        return path_matches_pattern(b, a) or _compatible_prefixes(a_prefix, b + "/")
    b_prefix = b[:b_glob.start()]
    if not _compatible_prefixes(a_prefix, b_prefix):
        return False
    if "[" in a or "[" in b:
        return True
    # 无字符类时，固定尾串互斥即可排除交集。
    suffix_a = a[max(a.rfind("*"), a.rfind("?")) + 1:]
    suffix_b = b[max(b.rfind("*"), b.rfind("?")) + 1:]
    return suffix_a.endswith(suffix_b) or suffix_b.endswith(suffix_a)
