"""安装器的文件快照、同目录原子替换和异常补偿。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from typing import NamedTuple
import uuid

from threadline import atomic_publish
from threadline.file_metadata import metadata_restrictions, open_regular_fd
from threadline.file_transaction import (
    RecoveryRequired, delete_checked_file, finish_file_creation, finish_file_exchange,
)


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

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


def check_home(root: int, home: Path) -> None:
    try:
        with open_home(home, write=False) as current:
            same_home = _directory_identity(current) == _directory_identity(root)
    except OSError as exc:
        raise ValueError(f"安装期间 HOME 路径已变化：{home}") from exc
    if not same_home:
        raise ValueError(f"安装期间 HOME 路径已变化：{home}")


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
        fd = open_regular_fd(parent, name)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        data = stream.read()
        restrictions = metadata_restrictions(stream.fileno(), parent, info)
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


def _checked_before(parent: int, name: str, expected: Snapshot | None) -> os.stat_result | None:
    _match(parent, name, expected)
    if expected is None:
        return None
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if _identity(info) != expected.identity:
        raise ValueError(f"文件在落盘前已变化：{name}")
    return info


def _write(root: int, parts: tuple[str, ...], data: bytes | None,
           expected: Snapshot | None, mode: int, created: dict, parents: dict, *,
           home: Path | None = None) -> Snapshot | None:
    if home is not None:
        check_home(root, home)
    name = parts[-1]
    with _directory(root, parts[:-1], created, parents) as parent:
        def recheck_parent() -> None:
            # 回滚必须使用已持有的原始 HOME，不能切换到同名的新目录。
            _recheck_parent(root, parts, parent)

        directory = atomic_publish.directory_path(parent, (home or Path("/")).joinpath(*parts[:-1]))
        destination = directory / name
        _match(parent, name, expected)
        if data is None:
            if expected is not None:
                before = _checked_before(parent, name, expected)
                delete_checked_file(parent, destination, sha256(expected.data).hexdigest(),
                                    expected.mode, before=before, recheck_parent=recheck_parent)
            return None

        tmp = f".threadline-install-{uuid.uuid4().hex}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        original_inode = _directory_identity(fd)
        staged = None
        temp_exists = True
        try:
            def checked_staging(fd: int) -> os.stat_result:
                info = os.fstat(fd)
                inherited = metadata_restrictions(fd, parent, info)
                if inherited:
                    details = "、".join(inherited)
                    raise ValueError(f"目标目录的新文件带有无法安全处理的元数据（{details}）：{'/'.join(parts)}")
                return info

            with os.fdopen(fd, "wb") as stream:
                checked_staging(stream.fileno())  # 在任何原件字节写入前拦截继承元数据。
                stream.write(data)
                stream.flush()
                os.fchmod(stream.fileno(), mode)
                staged = checked_staging(stream.fileno())
                os.fsync(stream.fileno())
                if home is not None:
                    check_home(root, home)
                recheck_parent()
                before = _checked_before(parent, name, expected)
                if _identity(os.stat(tmp, dir_fd=parent, follow_symlinks=False)) != _identity(staged):
                    raise ValueError(f"安装暂存文件在发布前已变化：{'/'.join(parts)}")

                if expected is None:
                    atomic_publish.move_exclusive(parent, tmp, name)
                    temp_exists = False
                    installed = finish_file_creation(
                        parent, destination, staged, sha256(data).hexdigest(), mode, recheck_parent=recheck_parent,
                    )
                else:
                    atomic_publish.exchange(parent, tmp, name)
                    temp_exists = False  # 从此刻起暂存路径可能保存用户原件。
                    installed = finish_file_exchange(
                        parent, destination, directory / tmp, before, staged,
                        sha256(expected.data).hexdigest(), expected.mode, sha256(data).hexdigest(), mode,
                        recheck_parent=recheck_parent,
                    )
                return Snapshot(data, mode, _identity(installed), ())
        finally:
            if temp_exists:
                try:
                    current = os.stat(tmp, dir_fd=parent, follow_symlinks=False)
                    if (current.st_dev, current.st_ino) != original_inode or (
                        staged is not None and current.st_ctime_ns != staged.st_ctime_ns
                    ):
                        raise RecoveryRequired(f"安装暂存文件已变化，已保留供人工核对：{directory / tmp}")
                    os.unlink(tmp, dir_fd=parent)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise RecoveryRequired(f"安装暂存文件清理失败，请核对：{directory / tmp}") from exc


def _prune_backups(parent: int, directory: Path, name: str, keep: str | None,
                   recheck_parent) -> None:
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
            expected = _snapshot(parent, candidate)
            if expected is not None:
                before = _checked_before(parent, candidate, expected)
                delete_checked_file(parent, directory / candidate, sha256(expected.data).hexdigest(),
                                    expected.mode, before=before, recheck_parent=recheck_parent)


def commit(root: int, home: Path, edits: list[Edit]) -> tuple[str, list[str]]:
    check_home(root, home)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    for edit in edits:
        if (directory_layout(root, edit.parts[:-1]) != edit.parents
                or snapshot(root, edit.parts) != edit.original):
            raise ValueError(f"提交前文件已变化：{home.joinpath(*edit.parts)}")
    changes = [edit for edit in edits if edit.action != "unchanged"]
    volumes: set[int] = set()
    for edit in changes:
        existing_parent = max((parts for parts, identity in edit.parents.items() if identity is not None),
                              key=len, default=())
        with _directory(root, existing_parent, expected=edit.parents) as parent:
            device, _ = _directory_identity(parent)
            if device not in volumes:
                atomic_publish.verify_volume(parent, home.joinpath(*existing_parent))
                volumes.add(device)
    created = {}
    backups = {}
    applied = []
    in_flight = None
    try:
        for edit in changes:
            if edit.original is not None:
                # 安装全部完成前，这份原件属于恢复点，不能被后续安装滚动清理。
                parts = edit.parts[:-1] + (f"{edit.parts[-1]}.backup-threadline-{stamp}.recovery",)
                saved = _write(root, parts, edit.original.data, None, 0o600, created, edit.parents, home=home)
                backups[edit.parts] = (parts, saved, edit.parents)
        for edit in changes:
            mode = edit.original.mode if edit.original is not None else 0o600
            in_flight = edit
            installed = _write(root, edit.parts, edit.data, edit.original, mode, created, edit.parents, home=home)
            applied.append((edit, installed))
            in_flight = None
        for edit, installed in applied:
            with _directory(root, edit.parts[:-1], expected={
                part: created.get(part, identity) for part, identity in edit.parents.items()
            }) as parent:
                current = _snapshot(parent, edit.parts[-1])
            if current != installed:
                raise ValueError(f"写入后发现并发改动：{home.joinpath(*edit.parts)}")
        check_home(root, home)
    except BaseException as exc:
        failures = []
        retained = set()
        if isinstance(exc, RecoveryRequired):
            failures.append(str(exc))
        if in_flight is not None and not any(edit is in_flight for edit, _ in applied):
            # 发布返回时中断，不能将尚未登记的文件当成未改动，也不能用备份覆盖新编辑。
            try:
                current = snapshot(root, in_flight.parts)
                unknown = (isinstance(exc, RecoveryRequired) or not isinstance(exc, Exception)
                           or current is not None and current.data == in_flight.data)
            except (OSError, ValueError):
                unknown = True
            if unknown:
                retained.add(in_flight.parts)
                failures.append(str(home.joinpath(*in_flight.parts)))
                backup = backups.get(in_flight.parts)
                if backup:
                    failures.append(f"原件备份 {home.joinpath(*backup[0])}")
        for edit, installed in reversed(applied):
            original = edit.original
            try:
                _write(root, edit.parts, original.data if original else None, installed,
                       original.mode if original else 0o600, created, edit.parents)
            except Exception as restore:
                retained.add(edit.parts)
                if isinstance(restore, RecoveryRequired):
                    failures.append(str(restore))
                backup = backups.get(edit.parts)
                recovery = f"（备份 {home.joinpath(*backup[0])}）" if backup else ""
                failures.append(str(home.joinpath(*edit.parts)) + recovery)
        for target, (parts, saved, parents) in backups.items():
            if target not in retained:
                try:
                    _write(root, parts, None, saved, 0o600, created, parents)
                except Exception as cleanup:
                    failures.append(str(cleanup) if isinstance(cleanup, RecoveryRequired)
                                    else str(home.joinpath(*parts)))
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
        check_home(root, home)
        try:
            parents = {part: created.get(part, identity) for part, identity in edit.parents.items()}
            with _directory(root, edit.parts[:-1], expected=parents) as parent:
                backup = backups.get(edit.parts)
                keep = None
                if backup:
                    parts, saved, _ = backup
                    recovery = parts[-1]
                    keep = recovery.removesuffix(".recovery")
                    try:
                        _match(parent, recovery, saved)
                        atomic_publish.move_exclusive(parent, recovery, keep)
                    except (OSError, ValueError) as exc:
                        warnings.append(f"安装完成，原件备份需检查：{home.joinpath(*parts)}（{exc}）")
                        continue
                _prune_backups(parent, home.joinpath(*edit.parts[:-1]), edit.parts[-1], keep,
                               lambda: _recheck_parent(root, edit.parts, parent))
        except (OSError, ValueError, RecoveryRequired) as exc:
            warnings.append(f"备份清理失败：{home.joinpath(*edit.parts)}（{exc}）")
    check_home(root, home)
    return stamp, warnings
