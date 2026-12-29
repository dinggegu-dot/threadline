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


def _validate_destination(parent: int, dst: Path, expected: str | None, mode: int | None) -> None:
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


def _recheck_parent(parent: int, dst: Path) -> None:
    with open_directory(dst.parent) as current:
        original, resolved = os.fstat(parent), os.fstat(current)
        if (original.st_dev, original.st_ino) != (resolved.st_dev, resolved.st_ino):
            raise ValueError(f"落盘前目标目录已变化：{dst.parent}")


def replace_file(dst: Path, src: Path | None, mode: int, expected: str | None,
                 incoming: str | None, *, expected_mode: int | None = None) -> None:
    """校对同目录暂存文件、目标权限与内容，再发布。新路径使用排他创建。"""
    if src is None and expected is None:
        # 撤回时若文件本已不存在，不删除此后出现的同名文件。
        return
    with open_directory(dst.parent) as parent:
        if src is None:
            _recheck_parent(parent, dst)
            _validate_destination(parent, dst, expected, expected_mode)
            os.unlink(dst.name, dir_fd=parent)
            return

        name = ".tl-write-" + uuid.uuid4().hex
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        staged = True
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
                _validate_destination(parent, dst, expected, expected_mode)
                staged_info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (outgoing.st_dev, outgoing.st_ino, outgoing.st_ctime_ns) != (
                    staged_info.st_dev, staged_info.st_ino, staged_info.st_ctime_ns
                ):
                    raise ValueError(f"暂存文件已变化：{dst}")
                if expected is None:
                    try:
                        os.link(name, dst.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                    except FileExistsError as exc:
                        raise ValueError(f"落盘前文件已变化：{dst}") from exc
                    staged = False
                    try:
                        os.unlink(name, dir_fd=parent)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        raise RecoveryRequired(f"文件已发布，但暂存项需人工检查：{dst.parent / name}") from exc
                else:
                    os.replace(name, dst.name, src_dir_fd=parent, dst_dir_fd=parent)
                    staged = False
        finally:
            if staged:
                try:
                    os.unlink(name, dir_fd=parent)
                except FileNotFoundError:
                    pass


class RecoveryRequired(RuntimeError):
    """补偿失败时保留原始副本，禁止当作成功或自动清空。"""


def commit_files(root: Path, files: dict, originals: Path, expected: dict, before_write=None, *,
                 expected_modes: dict[str, int] | None = None,
                 after_write: Callable[[], None] | None = None) -> list[str]:
    """files[相对路径] = (新文件或 None, 权限, 新指纹)。调用方持有存储锁。"""
    saved = {}
    created = []
    completed = []
    for rel in files:
        dst = checked_path(root, rel)
        if file_hash(dst) != expected[rel]:
            raise ValueError(f"文件在操作期间已变化：{rel}")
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
    try:
        for rel, (src, mode, digest) in files.items():
            dst = checked_path(root, rel)
            if src is not None:
                for parent in reversed(dst.parents):
                    if root in parent.parents and not parent.exists():
                        parent.mkdir()
                        created.append(str(parent.relative_to(root)))
            replace_file(dst, src, mode, expected[rel], digest, expected_mode=saved[rel][1])
            completed.append(rel)
        # 账本更新也处在可补偿范围内。调用方只在这一回调内提交单一状态变更。
        if after_write:
            after_write()
        return created
    except BaseException:
        failures = []
        for rel in reversed(completed):
            try:
                src, mode, digest = saved[rel]
                replace_file(checked_path(root, rel), src, mode, files[rel][2], digest,
                             expected_mode=files[rel][1] & 0o777)
            except Exception:
                failures.append(rel)
        remove_empty_dirs(root, created)
        if failures:
            raise RecoveryRequired(f"部分文件需人工恢复 {failures}，原件位于 {originals}")
        raise


def remove_empty_dirs(root: Path, created: list[str]) -> None:
    for rel in reversed(created):
        try:
            checked_path(root, rel).rmdir()
        except (OSError, ValueError):
            pass
