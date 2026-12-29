"""主工作区的逐文件原子替换、失败补偿和备份目录互斥。"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import stat
import tempfile
from typing import Callable

from .file_metadata import check_replaceable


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
    sha = hashlib.sha256()
    with path.open("rb") as stream:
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


def replace_file(dst: Path, src: Path | None, mode: int, expected: str | None,
                 incoming: str | None, *, expected_mode: int | None = None) -> None:
    """先写同目录临时文件，最后一次核对目标和来源，再原子替换。"""
    def validate() -> None:
        if file_hash(dst) != expected:
            raise ValueError(f"落盘前文件已变化：{dst}")
        if expected is not None:
            check_replaceable(dst)
            if expected_mode is not None and stat.S_IMODE(dst.stat().st_mode) != expected_mode:
                raise ValueError(f"落盘前文件权限已变化：{dst}")

    if src is None:
        validate()
        dst.unlink(missing_ok=True)
        return
    fd, name = tempfile.mkstemp(dir=dst.parent, prefix=".tl-write-")
    try:
        with os.fdopen(fd, "wb") as out, src.open("rb") as source:
            shutil.copyfileobj(source, out)
            out.flush()
            if file_hash(Path(name)) != incoming:
                raise ValueError(f"落盘前文件已变化：{dst}")
            os.fchmod(out.fileno(), mode & 0o777)
        validate()
        os.replace(name, dst)
    finally:
        Path(name).unlink(missing_ok=True)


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
        check_replaceable(dst)
        copy = checked_path(originals, rel)
        copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = stat.S_IMODE(dst.stat().st_mode)
        if expected_modes is not None and expected_modes.get(rel) != mode:
            raise ValueError(f"备份前文件权限已变化：{rel}")
        with os.fdopen(os.open(copy, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "wb") as stream:
            with dst.open("rb") as source:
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
