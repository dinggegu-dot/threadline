"""同目录原子交换与排他改名，不以覆盖式改名降级。"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import os
from pathlib import Path
import sys
import uuid


_libc = ctypes.CDLL(None, use_errno=True)
if sys.platform == "darwin":
    # Darwin SDK 的 sys/stdio.h 和 sys/fcntl.h。
    _rename = getattr(_libc, "renameatx_np", None)
    _SWAP, _EXCLUSIVE = 0x2, 0x4
    _GETPATH = 50
elif sys.platform.startswith("linux"):
    _rename = getattr(_libc, "renameat2", None)
    _SWAP, _EXCLUSIVE = 0x2, 0x1
else:
    _rename = None
    _SWAP, _EXCLUSIVE = 0, 0

if _rename is not None:
    _rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    _rename.restype = ctypes.c_int


def _rename_between(parent: int, source: str, target: str, mode: int) -> None:
    if _rename is None:
        raise OSError(errno.ENOTSUP, "系统不支持安全的原子改名")
    if _rename(parent, os.fsencode(source), parent, os.fsencode(target), mode) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


def exchange(parent: int, a: str, b: str) -> None:
    """同时交换两条目录项。两个文件都保留在同一个父目录中。"""
    _rename_between(parent, a, b, _SWAP)


def move_exclusive(parent: int, source: str, target: str) -> None:
    """原子移动目录项，若目标已出现则保留双方。"""
    _rename_between(parent, source, target, _EXCLUSIVE)


def directory_path(parent: int, fallback: Path) -> Path:
    try:
        if sys.platform == "darwin":
            raw = fcntl.fcntl(parent, _GETPATH, b"\0" * 1024)
            return Path(os.fsdecode(raw.split(b"\0", 1)[0]))
        if sys.platform.startswith("linux"):
            return Path(os.readlink(f"/proc/self/fd/{parent}"))
    except OSError:
        pass
    return fallback


def verify_volume(parent: int, path: Path) -> None:
    """先用无内容的临时文件确认卷支持交换及排他移动。"""
    prefix = ".tl-probe-" + uuid.uuid4().hex
    a, b, free = (prefix + suffix for suffix in ("-a", "-b", "-c"))
    inodes = {}
    try:
        for name in (a, b):
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            try:
                info = os.fstat(fd)
                inodes[name] = (info.st_dev, info.st_ino)
            finally:
                os.close(fd)
        exchange(parent, a, b)
        for name, prior in ((a, b), (b, a)):
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != inodes[prior]:
                raise OSError(errno.ENOTSUP, "卷未执行原子交换")
        try:
            move_exclusive(parent, a, b)
        except FileExistsError:
            pass
        else:
            raise OSError(errno.ENOTSUP, "卷未遵循排他改名")
        move_exclusive(parent, a, free)
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL, errno.EXDEV}:
            raise ValueError(f"目标文件系统不支持安全的原子交换和排他改名：{path}") from exc
        raise
    finally:
        for name in (a, b, free):
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (info.st_dev, info.st_ino) in inodes.values():
                    os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass
