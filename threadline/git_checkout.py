"""在仓外建立只有一份基线提交的独立 Git 工作树，不共享原仓可写对象。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil

from .config import atomic_write_private_json
from .git_commands import git
from .sandbox_state import identity


_MARKER = "threadline-checkout.json"
_LOCAL_SETTINGS = r"^core\.(autocrlf|eol|filemode|ignorecase|precomposeunicode|symlinks)$"


def crlf_paths(root: Path) -> list[str]:
    """在对端写入前记录 Git 实际将 LF 检出为 CRLF 的路径，不能事后猜测。"""
    lines = git(root, "ls-files", "--eol", "-z", check=True).stdout
    paths = []
    for record in lines.split(b"\0"):
        flags, _, path = record.partition(b"\t")
        if flags.split()[:2] == [b"i/lf", b"w/crlf"]:
            paths.append(path.decode("utf-8"))
    return paths


def original_bytes(root: Path, base: str, rel: str, crlf: list[str] | None) -> bytes | None:
    blob = git(root, "cat-file", "blob", f"{base}:{rel}")
    if blob.returncode:
        return None
    # 不运行外部过滤器。调用方仍需将完整的工作树字节与派单时的原件指纹逐一核对。
    return blob.stdout.replace(b"\n", b"\r\n") if crlf and rel in crlf else blob.stdout


def _local_layout(repo: Path, dest: Path, common: Path) -> None:
    # 只带入检出文件所需的设置。不复制远端、凭据、钩子或用户的整个 Git 配置。
    config = git(repo, "config", "--local", "--null", "--get-regexp", _LOCAL_SETTINGS)
    if config.returncode not in (0, 1):
        raise ValueError("无法读取 Git 工作树的换行及文件模式设置")
    for record in config.stdout.split(b"\0"):
        if record:
            name, _, value = record.partition(b"\n")
            git(dest, "config", "--local", name.decode("ascii"), os.fsdecode(value), check=True)
    info = dest / ".git/info"
    info.mkdir(mode=0o700, exist_ok=True)
    for name in ("exclude", "attributes"):
        source = common / "info" / name
        if source.is_symlink() or source.parent.is_symlink():
            raise ValueError(f"不能跟随主仓的 Git 规则软链：info/{name}")
        if source.is_file():
            shutil.copyfile(source, info / name)


def initialize(repo: Path, dest: Path, ref: str) -> str:
    """只在新建目录中初始化。主仓不登记 worktree，用户未提交的内容也不会进入其对象库。"""
    target = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    sha = target.stdout.decode("ascii", "replace").strip()
    if target.returncode or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha):
        raise ValueError(f"无法解析隔离基线提交：{ref}")
    location = git(repo, "rev-parse", "--git-common-dir", check=True).stdout.removesuffix(b"\n")
    common = (repo / os.fsdecode(location)).resolve(strict=True)
    # 不允许已有目录、符号链接或主仓内路径充当私有 Git 管理区。
    if dest == repo or repo in dest.parents:
        raise ValueError("隔离工作树必须位于主仓外")
    dest.mkdir(mode=0o700, parents=True, exist_ok=False)
    owner = identity(dest)
    try:
        object_format = "sha256" if len(sha) == 64 else "sha1"
        git(dest, "init", "-q", "--template=", f"--object-format={object_format}", check=True)
        private = dest / ".git"
        atomic_write_private_json(private / _MARKER, {"source": str(repo), "identity": owner})
        # alternates 甚至会在 git add 时刷新原仓同内容对象的 mtime。仅从本机读取一个提交，
        # 不建立硬链接、共享对象目录或远端登记，原仓之后的清理不会破坏在途工单。
        fetch = git(dest, "fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules",
                    "--no-write-fetch-head", "--no-auto-maintenance", str(repo), sha, timeout=60)
        if fetch.returncode:
            raise ValueError("不能从本机原仓读取完整的隔离基线，请检查提交及对象是否可用")
        _local_layout(repo, dest, common)
        git(dest, "checkout", "--quiet", "--detach", "--no-recurse-submodules", sha, check=True, timeout=30)
        return sha
    except BaseException:
        if identity(dest) == owner:
            shutil.rmtree(dest)
        raise


def remove_private(repo: Path, dest: Path) -> None:
    """独立工作树由创建时的目录身份和来源共同确认，兼容入口不得删普通仓库。"""
    marker = dest / ".git" / _MARKER
    if (not dest.is_dir() or dest.is_symlink() or dest == repo or dest in repo.parents
            or repo in dest.parents or marker.parent.is_symlink() or marker.is_symlink()
            or not marker.is_file() or marker.stat().st_size > 8192):
        raise ValueError("无法确认独立 Git 工作树的归属，请人工核对")
    data = json.loads(marker.read_bytes())
    if data != {"source": str(repo), "identity": identity(dest)}:
        raise ValueError("独立 Git 工作树已变化，请人工核对")
    shutil.rmtree(dest)
