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
    env = {key: value for key, value in os.environ.items() if key not in _REPOSITORY_ENV}
    # 只访问本机已有对象。部分克隆缺失对象时停止，不自动连接远端补取。
    env["GIT_NO_LAZY_FETCH"] = "1"
    if args[:1] == ("fetch",):
        if "file" not in env.get("GIT_ALLOW_PROTOCOL", "file").split(":"):
            raise ValueError("当前 Git 策略不允许读取本机仓库")
        env["GIT_ALLOW_PROTOCOL"] = "file"
    # status 不应刷新用户索引。差异采集、行号定位与隔离基线使用同一份原始字节。
    if args[:1] == ("diff",):
        args = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", *args[1:])
    return subprocess.run(
        # 内容改回原状但时间戳不同，diff 仍可能绕过可选锁刷新索引。
        ["git", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false",
         "-c", "diff.autoRefreshIndex=false", "-c", "core.hooksPath=/dev/null", *args],
        cwd=str(repo), env=env,
        input=input_bytes, capture_output=True, check=check, timeout=timeout,
    )


def changed_paths(repo: Path, base: str) -> list[str]:
    """比对内容及模式，避免 --name-only 把未刷新索引的时间戳变化算成修改。"""
    diff = git(repo, "diff", "--numstat", "--no-renames", "-z", base)
    if diff.returncode != 0:
        raise RuntimeError("无法相对基线提交计算 Git 变更集")
    # 禁用重命名折叠后每条只有一个路径。路径本身可以包含制表符和换行。
    return [record.split(b"\t", 2)[2].decode("utf-8")
            for record in diff.stdout.split(b"\0") if record]
