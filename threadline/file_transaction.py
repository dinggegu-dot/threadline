"""主工作区的逐文件原子替换、失败补偿和备份目录互斥。"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import stat
import uuid
from typing import Callable

from . import atomic_publish
from .file_metadata import check_file_metadata, open_directory, open_regular_fd


def checked_path(root: Path, rel: str) -> Path:
    """拒绝穿过软链，避免在验证边界之前创建任何目录。"""
    path = Path(rel)
    if (not path.parts or path.is_absolute() or ".." in path.parts
            or any(p.casefold() == ".git" for p in path.parts)):
        raise ValueError(f"非法相对路径：{rel}")
    cursor = root
    for part in path.parts:
        cursor /= part
        if cursor.is_symlink():
            raise ValueError(f"拒绝经过符号链接：{rel}")
    return cursor


def file_hash(path: Path) -> str | None:
    if path.is_symlink():
        raise ValueError(f"拒绝符号链接：{path}")
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"不是普通文件：{path}")
    with path.open("rb") as stream:
        return _stream_hash(stream)


def _stream_hash(stream) -> str:
    sha = hashlib.sha256()
    for chunk in iter(lambda: stream.read(256 * 1024), b""):
        sha.update(chunk)
    return sha.hexdigest()



@contextmanager
def storage_lock(directory: Path):
    # 锁目录本身，无永久锁文件。争用时立即返回，让宿主稍后重试。
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BlockingIOError("另一个合入、撤回或清理任务正在使用备份目录") from exc
        yield
    finally:
        os.close(fd)


def _validate_destination(parent: int, dst: Path, expected: str | None,
                          mode: int | None) -> os.stat_result | None:
    try:
        fd = open_regular_fd(parent, dst.name)
    except FileNotFoundError:
        if expected is None:
            return
        raise ValueError(f"落盘前文件已变化：{dst}") from None
    with os.fdopen(fd, "rb") as current:
        info = os.fstat(fd)
        if expected is None or _stream_hash(current) != expected:
            raise ValueError(f"落盘前文件已变化：{dst}")
        # 内容和元数据检查期间若 inode 或 ctime 改变，不继续替换。
        checked = check_file_metadata(fd, parent)
        named = os.stat(dst.name, dir_fd=parent, follow_symlinks=False)
        if not all((s.st_dev, s.st_ino, s.st_ctime_ns) == (info.st_dev, info.st_ino, info.st_ctime_ns)
                   for s in (checked, named)):
            raise ValueError(f"落盘前文件已变化：{dst}")
        if mode is not None and stat.S_IMODE(checked.st_mode) != mode:
            raise ValueError(f"落盘前文件权限已变化：{dst}")
        return checked


def _recheck_parent(parent: int, dst: Path) -> None:
    with open_directory(dst.parent) as current:
        original, resolved = os.fstat(parent), os.fstat(current)
        if (original.st_dev, original.st_ino) != (resolved.st_dev, resolved.st_ino):
            raise ValueError(f"落盘前目标目录已变化：{dst.parent}")


def _inode(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _verified_move(parent: int, path: Path, digest: str, mode: int | None,
                   before: os.stat_result) -> os.stat_result:
    actual = _validate_destination(parent, path, digest, mode)
    # 原子移动可改变 ctime。仍须为同一 inode，且内容、权限与 mtime 匹配。
    if _inode(actual) != _inode(before) or actual.st_mtime_ns != before.st_mtime_ns:
        raise ValueError(f"文件在实际发布时已变化：{path}")
    return actual


def _remove_verified(parent: int, name: str, verified: os.stat_result) -> None:
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if _inode(current) != _inode(verified) or current.st_ctime_ns != verified.st_ctime_ns:
        raise ValueError("待清理目录项已变化")
    os.unlink(name, dir_fd=parent)


def _unresolved_move(parent: int, dst: Path, displaced: Path) -> RecoveryRequired:
    directory = atomic_publish.directory_path(parent, dst.parent)
    return RecoveryRequired(
        f"目标再次变化，保留相关目录项供人工检查：{directory / dst.name}、{directory / displaced.name}"
    )


def finish_file_creation(parent: int, dst: Path, staged: os.stat_result, digest: str, mode: int, *,
                         recheck_parent: Callable[[], None] | None = None) -> os.stat_result:
    """排他创建之后，验证同一目录和实际发布的字节，不能把改名后的旧目录当作成功。"""
    try:
        published = _verified_move(parent, dst, digest, mode, staged)
        if recheck_parent:
            recheck_parent()
        else:
            _recheck_parent(parent, dst)
        return published
    except BaseException as exc:
        actual = atomic_publish.directory_path(parent, dst.parent) / dst.name
        raise RecoveryRequired(f"新增文件发布后路径或内容变化，请核对：{actual}") from exc


def finish_file_exchange(parent: int, dst: Path, displaced: Path,
                         before: os.stat_result, outgoing: os.stat_result,
                         expected: str, expected_mode: int | None, incoming: str, mode: int,
                         *, recheck_parent: Callable[[], None] | None = None) -> os.stat_result:
    """核对已交换的两个 inode，遇到并发改动时还原或保留双方。"""
    check_parent = recheck_parent or (lambda: _recheck_parent(parent, dst))
    try:
        old = _verified_move(parent, displaced, expected, expected_mode, before)
        installed = _verified_move(parent, dst, incoming, mode, outgoing)
        check_parent()
        _remove_verified(parent, displaced.name, old)
        return installed
    except BaseException as exc:
        # 如果目标也在交换后发生变化，保存两边。不能用补偿覆盖后来的编辑。
        try:
            check_parent()
            _verified_move(parent, dst, incoming, mode, outgoing)
            atomic_publish.exchange(parent, displaced.name, dst.name)
            staged = _verified_move(parent, displaced, incoming, mode, outgoing)
            _remove_verified(parent, displaced.name, staged)
        except (OSError, ValueError) as restore:
            raise _unresolved_move(parent, dst, displaced) from restore
        if not isinstance(exc, (OSError, ValueError)):
            raise
        raise ValueError(f"落盘时发现并发改动，已保留原路径上的较新版本：{dst}") from exc


def delete_checked_file(parent: int, dst: Path, expected: str, mode: int | None, *,
                        before: os.stat_result | None = None,
                        recheck_parent: Callable[[], None] | None = None) -> None:
    """先排他移开目标再核对，拒绝删除实际移入的并发修改。"""
    check_parent = recheck_parent or (lambda: _recheck_parent(parent, dst))
    check_parent()
    if before is None:
        before = _validate_destination(parent, dst, expected, mode)
    displaced = dst.with_name(".tl-write-" + uuid.uuid4().hex)
    moved = False
    try:
        atomic_publish.move_exclusive(parent, dst.name, displaced.name)
        moved = True
        old = _verified_move(parent, displaced, expected, mode, before)
        _validate_destination(parent, dst, None, None)
        check_parent()
        _remove_verified(parent, displaced.name, old)
    except BaseException as exc:
        try:
            os.stat(displaced.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if moved:
                raise _unresolved_move(parent, dst, displaced) from exc
            raise exc
        try:
            check_parent()
            atomic_publish.move_exclusive(parent, displaced.name, dst.name)
        except (OSError, ValueError) as restore:
            raise _unresolved_move(parent, dst, displaced) from restore
        if not isinstance(exc, (OSError, ValueError)):
            raise
        raise ValueError(f"删除时发现并发改动，已保留原路径上的较新版本：{dst}") from exc


def replace_file(dst: Path, src: Path | None, mode: int, expected: str | None,
                 incoming: str | None, *, expected_mode: int | None = None) -> None:
    """校对同目录暂存文件、目标权限与内容，再发布。新路径使用排他创建。"""
    if src is None and expected is None:
        # 撤回时若文件本已不存在，不删除此后出现的同名文件。
        return
    with open_directory(dst.parent) as parent:
        if src is None:
            delete_checked_file(parent, dst, expected, expected_mode)
            return

        name = ".tl-write-" + uuid.uuid4().hex
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        staged = True
        initial_inode = _inode(os.fstat(fd))
        outgoing = None
        try:
            with os.fdopen(fd, "w+b") as out, open_directory(src.parent) as source_parent:
                # 保密检查在任何源字节写入前执行。
                check_file_metadata(out.fileno(), parent)
                source_fd = os.open(src.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_parent)
                with os.fdopen(source_fd, "rb") as source:
                    if not stat.S_ISREG(os.fstat(source_fd).st_mode):
                        raise ValueError(f"待写入源不是普通文件：{src}")
                    shutil.copyfileobj(source, out)
                out.flush()
                os.fchmod(out.fileno(), mode & 0o777)
                # 父目录可为新 inode 自动继承 ACL 或属性，即使原件没有。
                outgoing = check_file_metadata(out.fileno(), parent)
                out.seek(0)
                if _stream_hash(out) != incoming:
                    raise ValueError(f"落盘前文件已变化：{dst}")
                _recheck_parent(parent, dst)
                before = _validate_destination(parent, dst, expected, expected_mode)
                staged_info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (outgoing.st_dev, outgoing.st_ino, outgoing.st_ctime_ns) != (
                    staged_info.st_dev, staged_info.st_ino, staged_info.st_ctime_ns
                ):
                    raise ValueError(f"暂存文件已变化：{dst}")
                if expected is None:
                    try:
                        atomic_publish.move_exclusive(parent, name, dst.name)
                    except FileExistsError as exc:
                        raise ValueError(f"落盘前文件已变化：{dst}") from exc
                    staged = False
                    finish_file_creation(parent, dst, outgoing, incoming, mode & 0o777)
                else:
                    atomic_publish.exchange(parent, name, dst.name)
                    staged = False
                    finish_file_exchange(parent, dst, dst.with_name(name), before, outgoing,
                                         expected, expected_mode, incoming, mode & 0o777)
        finally:
            if staged:
                try:
                    named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    if (_inode(named) != initial_inode
                            or outgoing is not None and named.st_ctime_ns != outgoing.st_ctime_ns):
                        raise _unresolved_move(parent, dst, dst.with_name(name))
                    os.unlink(name, dir_fd=parent)
                except FileNotFoundError:
                    pass


class RecoveryRequired(RuntimeError):
    """补偿失败时保留原始副本，禁止当作成功或自动清空。"""


class CommitRejected(RuntimeError):
    """回读确认账本仍在操作前的状态，可以安全补偿文件。"""


def commit_files(root: Path, files: dict, originals: Path, expected: dict, before_write=None, *,
                 expected_modes: dict[str, int] | None = None,
                 after_write: Callable[[], None] | None = None) -> list[str]:
    """files[相对路径] = (新文件或 None, 权限, 新指纹)。调用方持有存储锁。"""
    saved = {}
    created = []
    completed = []
    volumes: set[int] = set()
    checked_directories: set[Path] = set()
    for rel, (incoming, _, _) in files.items():
        dst = checked_path(root, rel)
        if file_hash(dst) != expected[rel]:
            raise ValueError(f"文件在操作期间已变化：{rel}")
        # 回滚新增文件也需要排他移动。即使其父目录尚未建立也先检查所属卷。
        if incoming is not None or expected[rel] is not None:
            directory = next(parent for parent in dst.parents if parent.exists())
            if directory not in checked_directories:
                with open_directory(directory) as parent:
                    device = os.fstat(parent).st_dev
                    if device not in volumes:
                        atomic_publish.verify_volume(parent, directory)
                        volumes.add(device)
                checked_directories.add(directory)
        if expected[rel] is None:
            saved[rel] = (None, 0, None)
            continue
        copy = checked_path(originals, rel)
        copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open_directory(dst.parent) as parent, os.fdopen(open_regular_fd(parent, dst.name), "rb") as source:
            mode = stat.S_IMODE(check_file_metadata(source.fileno(), parent).st_mode)
            if expected_modes is not None and expected_modes.get(rel) != mode:
                raise ValueError(f"备份前文件权限已变化：{rel}")
            with open_directory(copy.parent) as backup_parent:
                flags = os.O_CREAT | os.O_WRONLY | os.O_EXCL
                with os.fdopen(os.open(copy.name, flags, 0o600, dir_fd=backup_parent), "wb") as stream:
                    check_file_metadata(stream.fileno(), backup_parent)
                    shutil.copyfileobj(source, stream)
        if file_hash(copy) != expected[rel]:
            raise ValueError(f"备份内容与原件不符：{rel}")
        saved[rel] = (copy, mode, expected[rel])

    if before_write:
        before_write(saved)
    committing = False
    in_flight = None
    try:
        for rel, (src, mode, digest) in files.items():
            dst = checked_path(root, rel)
            if src is not None:
                for parent in reversed(dst.parents):
                    if root in parent.parents and not parent.exists():
                        parent.mkdir()
                        created.append(str(parent.relative_to(root)))
            in_flight = rel
            replace_file(dst, src, mode, expected[rel], digest, expected_mode=saved[rel][1])
            completed.append(rel)
            in_flight = None
        # 进入状态提交后，只有确认未提交才可以补偿文件。中断可能发生在 SQLite 提交之后。
        if after_write:
            committing = True
            after_write()
        return created
    except BaseException as exc:
        if committing and not isinstance(exc, CommitRejected):
            raise RecoveryRequired(f"无法确认账本提交结果，请保留现场并核对原件：{originals}") from exc
        failures = []
        if in_flight is not None and in_flight not in completed and not isinstance(exc, RecoveryRequired):
            # 文件可能已经发布，但调用在返回与登记之间被中断。此时不能清理唯一的原件。
            try:
                unknown = (not isinstance(exc, Exception)
                           or file_hash(checked_path(root, in_flight)) == files[in_flight][2])
            except (OSError, ValueError):
                unknown = True
            if unknown:
                failures.append(in_flight)
        for rel in reversed(completed):
            try:
                src, mode, digest = saved[rel]
                replace_file(checked_path(root, rel), src, mode, files[rel][2], digest,
                             expected_mode=files[rel][1] & 0o777)
            except BaseException as recovery_error:
                detail = f"{rel}（{recovery_error}）" if isinstance(recovery_error, RecoveryRequired) else rel
                failures.append(detail)
        remove_empty_dirs(root, created)
        if failures:
            prior = f"。{exc}" if isinstance(exc, RecoveryRequired) else ""
            raise RecoveryRequired(f"部分文件需人工恢复 {failures}，原件位于 {originals}{prior}") from exc
        if isinstance(exc, CommitRejected) and exc.__cause__ is not None:
            raise exc.__cause__ from None
        raise


def remove_empty_dirs(root: Path, created: list[str]) -> None:
    for rel in reversed(created):
        try:
            checked_path(root, rel).rmdir()
        except (OSError, ValueError):
            pass
