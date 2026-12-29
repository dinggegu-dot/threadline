"""检查可由逐文件原子替换保留的本地文件元数据。"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import errno
import os
from pathlib import Path
import stat
import sys


# Darwin SDK 的 acl.h / xattr.h。Python 3.9 在 macOS 上没有 os.listxattr。
_MAC_ACL_TYPE_EXTENDED = 0x100
_MAC_ACL_ENTRY_FILE_INHERIT = 1 << 5
_MAC_XATTR_SHOWCOMPRESSION = 0x20
if sys.platform == "darwin":
    _libc = ctypes.CDLL(None, use_errno=True)
    _libc.acl_get_fd_np.argtypes = (ctypes.c_int, ctypes.c_int)
    _libc.acl_get_fd_np.restype = ctypes.c_void_p
    _libc.acl_get_entry.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
    _libc.acl_get_entry.restype = ctypes.c_int
    _libc.acl_get_flagset_np.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    _libc.acl_get_flagset_np.restype = ctypes.c_int
    _libc.acl_get_flag_np.argtypes = (ctypes.c_void_p, ctypes.c_int)
    _libc.acl_get_flag_np.restype = ctypes.c_int
    _libc.acl_free.argtypes = (ctypes.c_void_p,)
    _libc.acl_free.restype = ctypes.c_int
    _libc.flistxattr.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int)
    _libc.flistxattr.restype = ctypes.c_ssize_t


def _mac_metadata(fd: int) -> tuple[bool, set[bytes]]:
    acl = _libc.acl_get_fd_np(fd, _MAC_ACL_TYPE_EXTENDED)
    if acl:
        _libc.acl_free(acl)
    elif ctypes.get_errno() not in (errno.ENOENT, errno.ENOTSUP):
        raise OSError(ctypes.get_errno(), "无法检查文件 ACL")

    size = _libc.flistxattr(fd, None, 0, _MAC_XATTR_SHOWCOMPRESSION)
    if size < 0:
        reason = ctypes.get_errno()
        if reason not in (errno.ENOTSUP, errno.EOPNOTSUPP):
            raise OSError(reason, "无法检查文件扩展属性")
        return bool(acl), set()
    if not size:
        return bool(acl), set()
    names = ctypes.create_string_buffer(size)
    size = _libc.flistxattr(fd, names, size, _MAC_XATTR_SHOWCOMPRESSION)
    if size < 0:
        raise OSError(ctypes.get_errno(), "无法读取文件扩展属性列表")
    return bool(acl), set(names.raw[:size].split(b"\0")) - {b"", b"com.apple.provenance"}


def metadata_restrictions(fd: int, parent: int, info: os.stat_result) -> tuple[str, ...]:
    directory = os.fstat(parent)
    if sys.platform == "darwin":
        acl, attributes = _mac_metadata(fd)
        group = directory.st_gid
    else:
        try:
            attributes = set(os.listxattr(fd))
        except OSError as exc:
            if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
                raise
            attributes = set()
        acl = any(name.startswith("system.posix_acl_") for name in attributes)
        group = directory.st_gid if directory.st_mode & stat.S_ISGID else os.getegid()
    reasons = []
    if acl:
        reasons.append("访问控制列表 ACL")
    if attributes:
        reasons.append("扩展属性 xattr")
    if info.st_gid != group:
        reasons.append("非默认文件所属组")
    if getattr(info, "st_flags", 0):
        reasons.append("文件标志")
    return tuple(reasons)


def _check_regular(info: os.stat_result, name: str) -> None:
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"拒绝替换符号链接：{name}")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"仅可替换无硬链接的普通文件：{name}")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) > 0o777:
        raise ValueError(f"文件所有者或权限不受支持：{name}")


def open_regular_fd(parent: int, name: str) -> int:
    """从已校验的父目录打开候选原件，调用方负责关闭描述符。"""
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    _check_regular(before, name)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        after = os.fstat(fd)
        _check_regular(after, name)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError(f"文件在检查期间已变化：{name}")
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def open_directory(path: Path):
    """逐层打开目录，调用方以 dir_fd 完成相对路径操作。"""
    path = Path(os.path.abspath(path))
    if sys.platform == "darwin" and len(path.parts) > 1 and path.parts[1] in ("tmp", "var"):
        # 接受 macOS 的系统路径别名，其余目录逐层拒绝软链。
        path = Path("/private").joinpath(*path.parts[1:])
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _inherits_file_acl(parent: int) -> bool:
    acl = _libc.acl_get_fd_np(parent, _MAC_ACL_TYPE_EXTENDED)
    if not acl:
        reason = ctypes.get_errno()
        if reason in (errno.ENOENT, errno.ENOTSUP, errno.EOPNOTSUPP):
            return False
        raise OSError(reason, "无法检查目录 ACL")
    try:
        entry, flags = ctypes.c_void_p(), ctypes.c_void_p()
        selector = 0  # ACL_FIRST_ENTRY
        while _libc.acl_get_entry(acl, selector, ctypes.byref(entry)) == 0:
            if _libc.acl_get_flagset_np(entry, ctypes.byref(flags)) != 0:
                raise OSError(ctypes.get_errno(), "无法检查目录 ACL 条目的继承标志")
            inherited = _libc.acl_get_flag_np(flags, _MAC_ACL_ENTRY_FILE_INHERIT)
            if inherited < 0:
                raise OSError(ctypes.get_errno(), "无法检查目录 ACL 条目的继承标志")
            if inherited:
                return True
            selector = -1  # ACL_NEXT_ENTRY
        reason = ctypes.get_errno()
        if reason != errno.EINVAL:  # Darwin 遍历到最后一个条目后返回 EINVAL。
            raise OSError(reason, "无法读取目录 ACL 条目")
        return False
    finally:
        _libc.acl_free(acl)


def check_creation_metadata(path: Path) -> None:
    """只读检查已存在的直接父目录是否会向新普通文件继承 Darwin ACL。"""
    if sys.platform != "darwin":
        return
    try:
        with open_directory(path.parent) as parent:
            if _inherits_file_acl(parent):
                raise ValueError(f"目标目录会给新文件继承 ACL，无法安全替换：{path.parent}")
    except FileNotFoundError:
        # 有缺失的父目录时，以真实暂存文件的元数据为准。
        return


def check_file_metadata(fd: int, parent: int) -> os.stat_result:
    """核对打开文件的模式和可表示的元数据。对准备发布的新 inode 也适用。"""
    info = os.fstat(fd)
    restrictions = metadata_restrictions(fd, parent, info)
    if restrictions:
        raise ValueError(f"无法安全保留文件元数据（{'、'.join(restrictions)}）")
    return info


def check_replaceable(path: Path) -> None:
    """只读核对路径和现有文件的可替换性，缺失路径可在后续创建。"""
    if not path.name:
        raise ValueError(f"仅可替换普通文件：{path}")
    try:
        with open_directory(path.parent) as parent:
            fd = open_regular_fd(parent, path.name)
            try:
                info = check_file_metadata(fd, parent)
                current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if (info.st_dev, info.st_ino, info.st_ctime_ns) != (
                    current.st_dev, current.st_ino, current.st_ctime_ns
                ):
                    raise ValueError("文件在检查期间已变化")
            finally:
                os.close(fd)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path}：{exc}") from exc
