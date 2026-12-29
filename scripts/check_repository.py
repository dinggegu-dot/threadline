#!/usr/bin/env python3
"""离线核对 Git 跟踪内容、隐私边界和 所有 Markdown 的本地链接。"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import subprocess
import sys
from urllib.parse import unquote, urlsplit


_LIMIT_BYTES = 8 * 1024 * 1024
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_PRIVATE_PARTS = {
    ".aws", ".claude", ".codex", ".dsh", ".gemini", ".gnupg", ".local", ".runtime", ".ssh", ".sessions",
    ".venv", "__pycache__", "archives", "credentials", "originals", "raw", "run-logs",
    "worktrees", "验收证据", "原件", "原始资料", "运行日志",
}
_PRIVATE_NAMES = {
    ".claude.json", ".credentials", ".ds_store", ".envrc", ".mcp.json", "auth.json", "credentials.json", "credentials.yml",
    "credentials.yaml", "harnesses.json", "master.key", "mcp_config.json", "private.json", "settings.json",
}
_PRIVATE_FILE = re.compile(
    r"(?:\.env(?:$|\.)|\.backup-threadline-|\.(?:db|sqlite3?|log)(?:$|[.-])"
    r"|\.(?:ndjson|jsonl|pem|key|p12|pfx|ppk|pdf|docx?|xlsx?|pptx?|rtf|zip|tar|gz|7z|mp[34]|mov|wav|gif|jpe?g|webp)$)"
)
_PROJECT_ART = {
    "docs/assets/threadline-ai-vs-code.png": "b9b1e8cac485fd05ef5677e1a67566a1c137d02b0fc7e3a6b18b874aa9066526",
    "docs/assets/threadline-architecture.png": "d2feac5e13cbddc1cf568684feefa23a2d0655c0b5f158922792b6aca69773bb",
    "docs/assets/threadline-multiturn-flow.png": "90a3b313444d1b8f9276c3ab96f60fa91f61eff17e6b606fd96e0a684bfb2a58",
    "docs/assets/threadline-shared-state.png": "fb72938045f523fbb938fa630d32152a2f1db833aecbd282ee90fe1cde125bb7",
}

_SECRET = (
    ("user_path", re.compile(r"(?:/(?:Users|home)/[\w.-]+|/root/[\w.-]+|/(?:private/)?var/folders/[\w/.-]+"
                             r"|[A-Za-z]:[\\/]+Users[\\/]+[\w.-]+)", re.I)),
    ("private_key", re.compile(r"-{5}(?:BEGIN|END) [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-{5}")),
    ("provider_key", re.compile(r"\b(?:sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{20,}"
                                r"|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
                                r"|AIza[0-9A-Za-z_-]{25,}|(?:AKIA|ASIA)[0-9A-Z]{16}|xox[baprs]-[0-9A-Za-z-]{15,})\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b")),
    ("secret_assignment", re.compile(
        r"""\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|csrf[_-]?token|"""
        r"""auth[_-]?token|password)["']?\s*[:=]\s*["']?([^\s"'\x60,;]{12,})""", re.I)),
)
# 只允许对应测试文件中已经存在的样例，私钥标记还需整行与合成示例完全一样。
_EXAMPLES = {
    "tests/test_evidence.py": {"a79d7262c1689767934a21be17b5342b07403078381d2589d458882a94f1ab1b"},
    "tests/test_readers.py": {
        "570945b67fe425d42f3439fe8908bd1f1ecea51a60af26d376f6dd46d9294ddc",
        "0d3c197921dd5e6dbb9a2b5528b0d98331a4b3f37fd9d35a7cfbc33f400a2956",
        "1885d28e48b864bb24e063be71829f9a84ac97015fa33d49ccecd2d77f93202c",
    },
    "tests/test_universal_mesh.py": {"f9c86c1d2465b6e940cbeeccbd08070c5746209d624c0175de38e3a4cca3b119"},
    "tests/test_v4_turbo_and_ux.py": {"570945b67fe425d42f3439fe8908bd1f1ecea51a60af26d376f6dd46d9294ddc"},
}

_LINK_DEST = r"(?:<(?P<angled>[^>]+)>|(?P<plain>(?:\\.|[^()\s]|\([^()]*\))+))"
_INLINE_LINK = re.compile(r"\]\(\s*" + _LINK_DEST + r"(?:\s+[\"'].*?[\"'])?\s*\)")
_REFERENCE_LINK = re.compile(r"^ {0,3}\[[^\]]+\]:\s*" + _LINK_DEST)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$")


def _git(root: Path, *args: str) -> bytes:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1",
               GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0")
    proc = subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, timeout=15)
    if proc.returncode:
        raise ValueError("Git 读取失败，请检查仓库、索引或历史是否完整")
    return proc.stdout


def _display(path: str) -> str:
    for _, pattern in _SECRET:
        path = pattern.sub("[隐藏]", path)
    return json.dumps(path, ensure_ascii=False)


def _path_issue(path: str, mode: str) -> str | None:
    parts = PurePosixPath(path).parts
    if not parts or path.startswith("/") or ".." in parts or mode not in ("100644", "100755"):
        return "仅允许跟踪常规文件"
    names = tuple(part.casefold() for part in parts)
    if (_PRIVATE_PARTS.intersection(names) or _PRIVATE_NAMES.intersection(names)
            or any(_PRIVATE_FILE.search(name) for name in names)):
        return "私有配置、原件或运行产物"
    if any(pattern.search(path) for _, pattern in _SECRET):
        return "路径含私人标识或凭据"
    return None


def _text_issue(path: str, data: bytes) -> tuple[int, str] | None:
    if path in _PROJECT_ART and sha256(data).hexdigest() == _PROJECT_ART[path]:
        return None
    if b"\x00" in data or data.startswith(b"%PDF-") or path in _PROJECT_ART:
        return 1, "未经登记的二进制文件"
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        return 1, "未经登记的二进制文件"
    allowed = _EXAMPLES.get(path, ())
    for line_number, line in enumerate(content.splitlines(), 1):
        for kind, pattern in _SECRET:
            for match in pattern.finditer(line):
                candidate = line if kind == "private_key" else match[0]
                if sha256(candidate.encode()).hexdigest() not in allowed:
                    return line_number, kind
    return None


def _worktree_data(root: Path, path: str) -> bytes:
    *parents, name = PurePosixPath(path).parts
    directory = os.open(root, _DIR_FLAGS)
    try:
        for part in parents:
            child = os.open(part, _DIR_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise ValueError("工作区路径不是独立的常规文件")
            data = stream.read(_LIMIT_BYTES + 1)
            if len(data) > _LIMIT_BYTES:
                raise ValueError("文件超过离线检查上限")
            return data
    finally:
        os.close(directory)


def _git_blob(root: Path, object_id: str) -> bytes:
    if int(_git(root, "cat-file", "-s", object_id)) > _LIMIT_BYTES:
        raise ValueError("文件超过离线检查上限")
    return _git(root, "cat-file", "blob", object_id)


def _markdown_lines(text: str):
    fence = ""
    for number, line in enumerate(text.splitlines(), 1):
        match = _FENCE.match(line)
        if match:
            mark, tail = match.groups()
            if not fence:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence) and not tail.strip():
                fence = ""
            continue
        if not fence:
            yield number, line


def _anchors(data: bytes) -> set[str]:
    anchors = set()
    counts: dict[str, int] = {}
    for _, line in _markdown_lines(data.decode("utf-8")):
        anchors.update(re.findall(r'<a\s+(?:id|name)=["\']([^"\']+)', line, re.I))
        match = _HEADING.match(line)
        if match:
            title = re.sub(r"<[^>]+>", "", match[1]).strip().lower()
            slug = "".join("-" if c.isspace() else c for c in title if c.isalnum() or c.isspace() or c in "_-")
            count = counts.get(slug, 0)
            anchors.add(f"{slug}-{count}" if count else slug)
            counts[slug] = count + 1
    return anchors


def _markdown_issues(files: dict[str, bytes]) -> list[str]:
    issues = [] if "README.md" in files else ["README.md 未跟踪或不可读"]
    known_anchors: dict[str, set[str]] = {}
    for path, data in files.items():
        if not path.lower().endswith((".md", ".markdown")):
            continue
        try:
            source = data.decode("utf-8")
        except UnicodeDecodeError:
            issues.append(f"{_display(path)} 无法按 UTF-8 读取")
            continue
        issues.extend(_document_links(path, source, files, known_anchors))
    return issues


def _document_links(path: str, source: str, files: dict[str, bytes],
                    known_anchors: dict[str, set[str]]) -> list[str]:
    issues = []
    base = posixpath.dirname(path)
    label = _display(path)
    for line_number, line in _markdown_lines(source):
        links = list(_INLINE_LINK.finditer(re.sub(r"(`+).*?\1", "", line)))
        reference = _REFERENCE_LINK.match(line)
        if reference:
            links.append(reference)
        for match in links:
            try:
                url = urlsplit(match["angled"] or match["plain"])
            except ValueError:
                issues.append(f"{label}:{line_number} 链接格式无法解析")
                continue
            if (url.scheme and url.scheme != "file") or (not url.scheme and url.netloc):
                continue
            target = posixpath.normpath(posixpath.join(base, unquote(url.path))) if url.path else path
            fragment = unquote(url.fragment)
            valid = not url.scheme and (target in files or (
                not fragment and (target == "." or any(path.startswith(target + "/") for path in files))
            ))
            if valid and fragment and target.lower().endswith((".md", ".markdown")):
                if target not in known_anchors:
                    try:
                        known_anchors[target] = _anchors(files[target])
                    except UnicodeDecodeError:
                        known_anchors[target] = set()
                valid = fragment in known_anchors[target]
            if not valid:
                issues.append(f"{label}:{line_number} 相对链接目标未跟踪或锚点不存在")
    return issues


def _history(root: Path, since: str):
    if not re.fullmatch(r"[a-fA-F0-9]{7,64}", since):
        raise ValueError("--since 需要可信提交的十六进制 SHA")
    base = _git(root, "rev-parse", "--verify", f"{since}^{{commit}}").decode().strip()
    _git(root, "merge-base", "--is-ancestor", base, "HEAD")
    for revision in _git(root, "rev-list", f"{base}..HEAD").decode().splitlines():
        changes = _git(root, "diff-tree", "-m", "-r", "--no-renames", "--no-commit-id", "--raw", "-z", revision).split(b"\0")
        for header, name in zip(changes[::2], changes[1::2]):
            _, mode, _, blob, _ = header.decode("ascii").split()
            if mode != "000000":
                yield os.fsdecode(name), mode, blob, f"历史 {revision[:12]}"


def check_repository(root: Path, *, since: str | None = None) -> list[str]:
    """检查当前索引、跟踪文件的工作副本，以及按需指定的历史增量。"""
    issues = []
    index_files: dict[str, bytes] = {}
    worktree_files: dict[str, bytes] = {}
    scanned = set()

    def inspect(path: str, data: bytes, location: str) -> None:
        issue = _text_issue(path, data)
        if issue:
            line, category = issue
            issues.append(f"{location} {_display(path)}:{line} {category}")

    def scan_blob(path: str, mode: str, blob: str, location: str) -> bytes | None:
        key = (path, mode, blob)
        problem = _path_issue(path, mode)
        if not problem:
            try:
                data = _git_blob(root, blob)
            except (ValueError, subprocess.SubprocessError):
                problem = "无法检查 Git 对象或文件超过上限"
            else:
                inspect(path, data, location)
                scanned.add(key)
                return data
        issues.append(f"{location} {_display(path)} {problem}")
        scanned.add(key)
        return None

    index = _git(root, "ls-files", "--stage", "-z").split(b"\0")
    for entry in filter(None, index):
        header, raw_path = entry.split(b"\t", 1)
        mode, blob, stage = header.decode("ascii").split()
        path = os.fsdecode(raw_path)
        if stage != "0":
            issues.append(f"索引 {_display(path)} 存在未解决的合并")
            continue
        data = scan_blob(path, mode, blob, "索引")
        if data is None:
            continue
        index_files[path] = data
        try:
            current = _worktree_data(root, path)
        except (OSError, ValueError):
            issues.append(f"工作区 {_display(path)} 无法读取常规文件")
        else:
            worktree_files[path] = current
            if data != current:
                inspect(path, current, "工作区")

    issues.extend(_markdown_issues(worktree_files))
    if worktree_files != index_files:
        issues.extend(f"索引 {issue}" for issue in _markdown_issues(index_files))
    if since is not None:
        for path, mode, blob, location in _history(root, since):
            if (path, mode, blob) not in scanned:
                scan_blob(path, mode, blob, location)
    return list(dict.fromkeys(issues))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", help="检查可信提交后的历史增量，需提供提交 SHA")
    args = parser.parse_args()
    try:
        issues = check_repository(Path(__file__).resolve().parents[1], since=args.since)
    except (OSError, ValueError, subprocess.SubprocessError):
        print("仓库检查未完成。请核对 Git 索引、历史和 --since 提交。", file=sys.stderr)
        return 1
    if issues:
        print("\n".join(issues), file=sys.stderr)
        return 1
    print("仓库隐私与 Markdown 本地链接检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
