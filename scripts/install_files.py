"""安装器的文件快照、同目录原子替换和异常补偿。"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from datetime import datetime
import errno
import fcntl
import os
from pathlib import Path
import re
import stat
import sys
from typing import NamedTuple
import uuid


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

# Darwin SDK 的 acl.h / xattr.h。Python 3.9 在 macOS 上没有 os.listxattr。
_MAC_ACL_TYPE_EXTENDED = 0x100
_MAC_XATTR_SHOWCOMPRESSION = 0x20
if sys.platform == "darwin":
    _libc = ctypes.CDLL(None, use_errno=True)
    _libc.acl_get_fd_np.argtypes = (ctypes.c_int, ctypes.c_int)
    _libc.acl_get_fd_np.restype = ctypes.c_void_p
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
        raise OSError(ctypes.get_errno(), "无法检查文件扩展属性")
    if not size:
        return bool(acl), set()
    names = ctypes.create_string_buffer(size)
    size = _libc.flistxattr(fd, names, size, _MAC_XATTR_SHOWCOMPRESSION)
    if size < 0:
        raise OSError(ctypes.get_errno(), "无法读取文件扩展属性列表")
    return bool(acl), set(names.raw[:size].split(b"\0")) - {b"", b"com.apple.provenance"}


def _metadata_restrictions(fd: int, parent: int, info: os.stat_result) -> tuple[str, ...]:
    directory = os.fstat(parent)
    if sys.platform == "darwin":
        acl, attributes = _mac_metadata(fd)
        group = directory.st_gid
    else:
        attributes = set(os.listxattr(fd))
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


class Snapshot(NamedTuple):
    data: bytes
    mode: int
    identity: tuple[int, ...]
    restrictions: tuple[str, ...]


class Edit(NamedTuple):
    label: str
    parts: tuple[str, ...]
    original: Snapshot | None
    data: bytes
    parents: dict

    @property
    def action(self) -> str:
        if self.original is None:
            return "create"
        return "unchanged" if self.original.data == self.data else "update"


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid,
            info.st_gid, info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_flags", 0))


@contextmanager
def _directory(root_fd: int, parts: tuple[str, ...], created: dict | None = None,
               expected: dict | None = None):
    fd = os.dup(root_fd)
    try:
        for index, name in enumerate(parts):
            prefix = parts[:index + 1]
            required = expected is not None and prefix in expected
            identity = created.get(prefix) if created is not None else None
            if identity is None and required:
                identity = expected[prefix]
            try:
                child = os.open(name, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if identity is not None:
                    raise ValueError(f"计划中的目录已移走：{'/'.join(prefix)}")
                if created is None:
                    raise
                os.mkdir(name, mode=0o700, dir_fd=fd)
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                identity = created[prefix] = (info.st_dev, info.st_ino)
                child = os.open(name, _DIR_FLAGS, dir_fd=fd)
                required = True
            if required and _directory_identity(child) != identity:
                os.close(child)
                raise ValueError(f"目录在计划后已变化：{'/'.join(prefix)}")
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _directory_identity(fd: int) -> tuple[int, int]:
    info = os.fstat(fd)
    return info.st_dev, info.st_ino


@contextmanager
def open_home(home: Path, *, write: bool):
    # 从根目录逐层打开，所有目标读写都受目录描述符约束。
    root = os.open(home.anchor, _DIR_FLAGS)
    try:
        with _directory(root, home.parts[1:]) as fd:
            if write:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ValueError("已有安装程序使用该 HOME") from exc
            yield fd
    finally:
        os.close(root)


def directory_layout(root: int, parts: tuple[str, ...]) -> dict:
    parents = {}
    for depth in range(1, len(parts) + 1):
        prefix = parts[:depth]
        try:
            with _directory(root, prefix) as fd:
                parents[prefix] = _directory_identity(fd)
        except FileNotFoundError:
            parents[prefix] = None
    return parents

def is_directory(root: int, parts: tuple[str, ...]) -> bool:
    try:
        with _directory(root, parts):
            return True
    except FileNotFoundError:
        return False


def _snapshot(parent: int, name: str) -> Snapshot | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"仅安装到无硬链接的普通文件：{name}")
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) > 0o777:
            raise ValueError(f"文件所有者或权限不受支持：{name}")
        data = stream.read()
        restrictions = _metadata_restrictions(stream.fileno(), parent, info)
        after = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if _identity(info) != _identity(after):
            raise ValueError(f"读取期间发现并发改动：{name}")
        return Snapshot(data, stat.S_IMODE(info.st_mode), _identity(info), restrictions)


def snapshot(root: int, parts: tuple[str, ...]) -> Snapshot | None:
    try:
        with _directory(root, parts[:-1]) as parent:
            return _snapshot(parent, parts[-1])
    except FileNotFoundError:
        return None


def _recheck_parent(root: int, parts: tuple[str, ...], parent: int) -> None:
    with _directory(root, parts[:-1]) as current:
        if _directory_identity(current) != _directory_identity(parent):
            raise ValueError(f"目录在落盘前已变化：{'/'.join(parts[:-1])}")


def _match(parent: int, name: str, expected: Snapshot | None) -> None:
    if _snapshot(parent, name) != expected:
        raise ValueError(f"文件在落盘前已变化：{name}")


def _write(root: int, parts: tuple[str, ...], data: bytes | None,
           expected: Snapshot | None, mode: int, created: dict, parents: dict) -> Snapshot | None:
    name = parts[-1]
    with _directory(root, parts[:-1], created, parents) as parent:
        _match(parent, name, expected)
        if data is None:
            _recheck_parent(root, parts, parent)
            os.unlink(name, dir_fd=parent)
            return None
        tmp = f".threadline-install-{uuid.uuid4().hex}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        temp_exists = True
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fchmod(stream.fileno(), mode)
                staged = os.fstat(stream.fileno())
                inherited = _metadata_restrictions(stream.fileno(), parent, staged)
                if inherited:
                    details = "、".join(inherited)
                    raise ValueError(f"目标目录的新文件带有无法安全处理的元数据（{details}）：{'/'.join(parts)}")
                os.fsync(stream.fileno())
                _recheck_parent(root, parts, parent)
                _match(parent, name, expected)
                if expected is None:
                    # link 原子发布新文件，并在并发创建同名文件时失败。
                    os.link(tmp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                    try:
                        os.unlink(tmp, dir_fd=parent)
                    except OSError:
                        # 若临时硬链接清理失败，撤掉刚发布且仍属本次的文件。
                        published = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        same_file = (published.st_dev, published.st_ino) == (staged.st_dev, staged.st_ino)
                        untouched = (published.st_mode, published.st_mtime_ns) == (staged.st_mode, staged.st_mtime_ns)
                        if same_file and untouched and published.st_nlink == 2:
                            os.unlink(name, dir_fd=parent)
                        else:
                            raise RuntimeError(f"文件已发布但清理需人工检查：{'/'.join(parts)}")
                        raise
                else:
                    os.replace(tmp, name, src_dir_fd=parent, dst_dir_fd=parent)
                temp_exists = False
                return Snapshot(data, mode, _identity(os.fstat(stream.fileno())), ())
        finally:
            if temp_exists:
                try:
                    os.unlink(tmp, dir_fd=parent)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise OSError(f"清理安装临时文件失败：{'/'.join(parts[:-1] + (tmp,))}") from exc


def _prune_backups(parent: int, name: str, keep: str | None) -> None:
    pattern = re.compile(re.escape(name) + r"\.backup-threadline-\d{8}-\d{6}(?:-\d{6})?")
    backups = []
    for candidate in os.listdir(parent):
        if pattern.fullmatch(candidate):
            info = os.stat(candidate, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid():
                backups.append(candidate)
    keep = keep or max(backups, default=None)
    for candidate in backups:
        if candidate != keep:
            os.unlink(candidate, dir_fd=parent)


def commit(root: int, home: Path, edits: list[Edit]) -> tuple[str, list[str]]:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    for edit in edits:
        if (directory_layout(root, edit.parts[:-1]) != edit.parents
                or snapshot(root, edit.parts) != edit.original):
            raise ValueError(f"提交前文件已变化：{home.joinpath(*edit.parts)}")
    changes = [edit for edit in edits if edit.action != "unchanged"]
    created = {}
    backups = {}
    applied = []
    try:
        for edit in changes:
            if edit.original is not None:
                parts = edit.parts[:-1] + (f"{edit.parts[-1]}.backup-threadline-{stamp}",)
                saved = _write(root, parts, edit.original.data, None, 0o600, created, edit.parents)
                backups[edit.parts] = (parts, saved, edit.parents)
        for edit in changes:
            mode = edit.original.mode if edit.original is not None else 0o600
            installed = _write(root, edit.parts, edit.data, edit.original, mode, created, edit.parents)
            applied.append((edit, installed))
        for edit, installed in applied:
            with _directory(root, edit.parts[:-1], expected={
                part: created.get(part, identity) for part, identity in edit.parents.items()
            }) as parent:
                current = _snapshot(parent, edit.parts[-1])
            if current != installed:
                raise ValueError(f"写入后发现并发改动：{home.joinpath(*edit.parts)}")
    except BaseException as exc:
        failures = []
        retained = set()
        for edit, installed in reversed(applied):
            original = edit.original
            try:
                _write(root, edit.parts, original.data if original else None, installed,
                       original.mode if original else 0o600, created, edit.parents)
            except Exception:
                retained.add(edit.parts)
                backup = backups.get(edit.parts)
                recovery = f"（备份 {home.joinpath(*backup[0])}）" if backup else ""
                failures.append(str(home.joinpath(*edit.parts)) + recovery)
        for target, (parts, saved, parents) in backups.items():
            if target not in retained:
                try:
                    _write(root, parts, None, saved, 0o600, created, parents)
                except Exception:
                    failures.append(str(home.joinpath(*parts)))
        for parts, identity in reversed(list(created.items())):
            try:
                with _directory(root, parts[:-1]) as directory:
                    info = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
                    if (info.st_dev, info.st_ino) == identity:
                        os.rmdir(parts[-1], dir_fd=directory)
            except FileNotFoundError:
                pass
            except OSError:
                failures.append(str(home.joinpath(*parts)))
        if failures:
            raise RuntimeError(f"安装失败：{exc}。部分文件或目录需检查：{', '.join(failures)}") from exc
        raise RuntimeError(f"安装失败，已恢复本次已修改的文件：{exc}") from exc

    warnings = []
    for edit in changes:
        try:
            parents = {part: created.get(part, identity) for part, identity in edit.parents.items()}
            with _directory(root, edit.parts[:-1], expected=parents) as parent:
                backup = backups.get(edit.parts)
                _prune_backups(parent, edit.parts[-1], backup[0][-1] if backup else None)
        except (OSError, ValueError) as exc:
            warnings.append(f"备份清理失败：{home.joinpath(*edit.parts)}（{exc}）")
    return stamp, warnings
