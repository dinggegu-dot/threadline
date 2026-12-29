"""按账本中记录的受管目录识别工单，文件夹缺失和被替换要分别处理。"""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat


def identity(root: Path) -> list[int]:
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("隔离副本并非受管的普通目录，请人工核对。")
    return [info.st_dev, info.st_ino]


def problem(head: dict, managed: Path) -> dict:
    """列表和读写入口共用检查。仅受管目录的直接子项确实不存在才允许只关闭记录。"""
    path = Path(head.get("worktree_path") or "")
    if path.is_absolute() and path.parent == managed and path.name not in {"", ".", ".."}:
        try:
            actual = identity(path)
        except FileNotFoundError:
            return {
                "sandbox_missing": True, "can_apply": False, "next_action": "discard_missing",
                "reason": "隔离副本已丢失。核对工单 ID 后可用 discard 只关闭这条记录，主目录保持原样。",
            }
        except (OSError, ValueError):
            pass
        else:
            expected = head.get("_locked_identity") or (head.get("snapshot") or {}).get("sandbox_identity")
            if expected is None or expected == actual:
                return {}
    return {
        "can_apply": False, "next_action": "inspect_sandbox",
        "reason": "原隔离副本已被替换或无法核实，请先检查目录及权限。未操作当前位置的文件。",
    }


def seal_path(root: Path) -> Path:
    return root.with_name("." + root.name + ".seal")


def retire_seal(root: Path) -> list[str]:
    """只处理丢失副本旁的私有校验文件。不能递归删除可能重新出现的目录。"""
    seal = seal_path(root)
    warning = ["记录已关闭，隔离目录旁的校验文件未清理，请人工核对。"]
    try:
        if os.path.lexists(root):
            return warning
        info = seal.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size != 64 or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid()):
            return warning
        with os.fdopen(os.open(seal, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())) or not re.fullmatch(b"[0-9a-f]{64}", stream.read(65)):
                return warning
            if not os.path.samestat(info, seal.lstat()) or os.path.lexists(root):
                return warning
            seal.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return warning
    return []
