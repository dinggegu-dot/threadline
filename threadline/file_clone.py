"""用已打开的文件描述符创建独立沙箱文件。"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import errno
import os
from pathlib import Path
import shutil
import stat
import sys


def _darwin_file_functions():
    if sys.platform != "darwin":
        return None, None
    libc = ctypes.CDLL(None, use_errno=True)
    clone = getattr(libc, "fclonefileat", None)
    if clone is not None:
        clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        clone.restype = ctypes.c_int
    copy = getattr(libc, "fcopyfile", None)
    if copy is not None:
        copy.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
        copy.restype = ctypes.c_int
    return clone, copy


_FCLONEFILEAT, _FCOPYFILE = _darwin_file_functions()
_CLONE_NOFOLLOW = 1 << 0
_CLONE_ACL = 1 << 2
_COPYFILE_ALL = 0b1111  # COPYFILE_ACL | COPYFILE_STAT | COPYFILE_XATTR | COPYFILE_DATA
_FS_UNSUPPORTED = {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _open_parent(path: Path, *, create: bool = False):
    # 逐段相对已打开的目录解析，拒绝复制期间被换成软链接的父目录。
    root, *parts = path.absolute().parent.parts
    fd = os.open(root, _DIR_FLAGS)
    try:
        for part in parts:
            try:
                inner_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                inner_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = inner_fd
        yield fd
    finally:
        os.close(fd)


def _copy_contents(src_fd: int, dst_fd: int, info: os.stat_result, dst: Path) -> None:
    if _FCOPYFILE is not None:
        if _FCOPYFILE(src_fd, dst_fd, None, _COPYFILE_ALL) == 0:
            return
        err = ctypes.get_errno()
        if err not in _FS_UNSUPPORTED:
            raise OSError(err, os.strerror(err), dst)
        # 部分卷不支持扩展属性或 ACL，重置可能发生过的部分复制。
        os.lseek(src_fd, 0, os.SEEK_SET)
        os.lseek(dst_fd, 0, os.SEEK_SET)
        os.ftruncate(dst_fd, 0)

    with os.fdopen(src_fd, "rb", closefd=False) as source, os.fdopen(dst_fd, "wb", closefd=False) as target:
        shutil.copyfileobj(source, target)
    if hasattr(os, "listxattr"):
        # 与 copy2 一样，尽力保留支持的扩展属性。
        try:
            for name in os.listxattr(src_fd):
                try:
                    os.setxattr(dst_fd, name, os.getxattr(src_fd, name))
                except OSError as error:
                    if error.errno not in (errno.EPERM, errno.EINVAL, errno.ENOTSUP, errno.ENODATA):
                        raise
        except OSError as error:
            if error.errno not in (errno.ENOTSUP, errno.ENODATA, errno.EINVAL):
                raise
    os.fchmod(dst_fd, stat.S_IMODE(info.st_mode) & ~(stat.S_ISUID | stat.S_ISGID))
    os.utime(dst_fd, ns=(info.st_atime_ns, info.st_mtime_ns))


def copy_entry_cow(src: Path, dst: Path) -> None:
    """从无软链接的源路径复制普通文件，要求目标不存在。"""
    with _open_parent(src) as src_parent:
        # O_NONBLOCK 避免误打开 FIFO 时阻塞，之后仍只接受普通文件。
        src_fd = os.open(src.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_parent)
        try:
            info = os.fstat(src_fd)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(errno.EINVAL, "源不是普通文件", src)
            with _open_parent(dst, create=True) as dst_parent:
                if _FCLONEFILEAT is not None:
                    # Darwin 也会解析指向不存在目标的软链接，须明确要求不跟随。
                    flags = _CLONE_NOFOLLOW | _CLONE_ACL
                    if _FCLONEFILEAT(src_fd, dst_parent, os.fsencode(dst.name), flags) == 0:
                        return
                    err = ctypes.get_errno()
                    if err != errno.EXDEV and err not in _FS_UNSUPPORTED:
                        raise OSError(err, os.strerror(err), dst)

                dst_fd = os.open(dst.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=dst_parent)
                try:
                    _copy_contents(src_fd, dst_fd, info, dst)
                except BaseException:
                    os.unlink(dst.name, dir_fd=dst_parent)
                    raise
                finally:
                    os.close(dst_fd)
        finally:
            os.close(src_fd)
