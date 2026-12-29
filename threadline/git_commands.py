"""在明确指定的仓库里执行 Git，避免继承启动宿主的其他工作树。"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess


# 保留系统配置、PATH、签名和本机身份配置。项目位置只由本次已校验的 cwd 决定。
_REPOSITORY_ENV = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_QUARANTINE_PATH",
    "GIT_SHALLOW_FILE", "GIT_NAMESPACE", "GIT_REPLACE_REF_BASE",
})


def git(repo: Path, *args: str, input_bytes: bytes | None = None, check: bool = False,
        timeout: int = 20) -> subprocess.CompletedProcess[bytes]:
    # status 不应刷新用户索引。差异采集、行号定位与隔离基线使用同一份原始字节。
    if args[:1] == ("diff",):
        args = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", *args[1:])
    return subprocess.run(
        ["git", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false", *args],
        cwd=str(repo), env={key: value for key, value in os.environ.items() if key not in _REPOSITORY_ENV},
        input=input_bytes, capture_output=True, check=check, timeout=timeout,
    )
