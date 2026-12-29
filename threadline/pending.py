"""在对端尚未返回、正式工单尚未登记时，串行检查并暂存派单范围。"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import fcntl
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Callable, Iterator


_PREFIX = ".pending-"


def _active(directory: Path) -> Iterator[dict]:
    for path in directory.glob(f"{_PREFIX}*.claim"):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if info.st_nlink == 0:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                raise ValueError("未能核对正在派发的工单，请检查本机运行目录")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield json.load(stream)
            else:
                # 文件锁已随异常退出的进程释放。只回收同一份受管文件。
                if path.exists() and os.path.samestat(path.lstat(), info):
                    path.unlink(missing_ok=True)


@contextmanager
def reserve_work(
    directory: Path, request: dict, check: Callable[[list[dict]], None], *, check_only: bool = False,
) -> Iterator[None]:
    """持有目录锁的时间仅包括查重和登记，运行模型时只持有自己的文件锁。"""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with ExitStack() as lifetime:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            # 先取正在执行的请求，再读正式账本。两者交接的瞬间至多看见重复项。
            check(list(_active(directory)))
            if not check_only:
                handle, name = tempfile.mkstemp(prefix=_PREFIX, suffix=".claim", dir=directory)
                stream = lifetime.enter_context(os.fdopen(handle, "w", encoding="utf-8"))
                lifetime.callback(Path(name).unlink, missing_ok=True)
                fcntl.flock(handle, fcntl.LOCK_EX)
                json.dump(request, stream, ensure_ascii=True)
                stream.flush()
        finally:
            os.close(fd)
        yield
