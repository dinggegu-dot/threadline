"""路径解析、隐私脱敏、安全边界、四引擎探测、缓存工具与声明式自定义引擎配置（仅使用 Python 标准库）。"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import pwd
import re
import stat
import sys
import tempfile
import time
from typing import Any, Callable, Iterable
import unicodedata


BRIDGE_DEPTH_ENV = "THREADLINE_DEPTH"
MAX_BRIDGE_DEPTH = 1

# 永不允许通过 extra_read_paths 或跨端桥暴露的敏感目录与各软件私密凭据路径（相对 $HOME）
FORBIDDEN_HOME_SUBPATHS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".netrc",
    ".npmrc",
    ".git-credentials",
    ".codex/auth.json",
    ".codex/auth.lock",
    ".gemini/antigravity/daemon",
    ".claude.json",
    ".claude/.credentials.json",
    ".claude/credentials.json",
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".dsh/.credentials.yaml",
    ".dsh/credentials.yaml",
    "Library/Keychains",
)

# 跨端转发上下文前强制执行的本地凭据与高熵密钥脱敏规则
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{15,}\b")),
    ("bearer_token", re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{20,}\b")),
    ("kv_secret", re.compile(r"(?i)\b((?:api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|csrf[_-]?token|auth[_-]?token|password)\s*[:=]\s*[\"']?)([^\s\"'`,;]{12,})")),
)

SAFE_MODEL_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}$")
SAFE_HARNESS_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
SAFE_ALIAS_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}$")

# 极短 TTL 的进程内 Git 根目录缓存，既消除循环内重复 stat 又避免目录变更陈旧
_GIT_ROOT_CACHE: dict[str, tuple[float, Path | None]] = {}
_GIT_ROOT_CACHE_TTL = 2.0


def fast_git_root(path: Path) -> Path | None:
    """零子进程开销定位给定路径最近的 Git 仓库根（支持常规 .git 目录与 worktree/submodule .git 文件）。"""
    key = str(path)
    now = time.monotonic()
    hit = _GIT_ROOT_CACHE.get(key)
    if hit is not None and (now - hit[0]) < _GIT_ROOT_CACHE_TTL:
        return hit[1]
    try:
        cur = path if path.is_dir() else path.parent
    except OSError:
        return None
    found: Path | None = None
    for cand in (cur, *cur.parents):
        try:
            if (cand / ".git").exists():
                found = cand
                break
        except OSError:
            break
    if len(_GIT_ROOT_CACHE) > 2048:
        _GIT_ROOT_CACHE.clear()
    _GIT_ROOT_CACHE[key] = (now, found)
    return found


def clear_git_root_cache() -> None:
    _GIT_ROOT_CACHE.clear()


def canonical_project_key(path: Path) -> str:
    """计算规范化项目主键：同属一个 Git 仓库的所有子目录映射为仓库根路径，独立子仓或非 Git 目录保持自身解析路径。"""
    resolved = path.expanduser().resolve()
    groot = fast_git_root(resolved)
    return str(groot.resolve()) if groot is not None else str(resolved)


def atomic_write_private_json(path: Path, payload: dict[str, Any]) -> None:
    """以原子替换与严格 0600 权限写入本机私有 JSON 缓存文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".tl-tmp-", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
        os.close(fd)
        fd = -1
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    finally:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def owner_home() -> Path:
    """获取真实登录用户主目录（防环境变量被篡改）。"""
    env_home = os.environ.get("THREADLINE_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except KeyError:
        return Path.home().resolve()


@dataclass(frozen=True)
class BridgePaths:
    """集中管理本机多软件（Codex / Antigravity / Claude Code / DeepSeek Harness / 自定义）与共享账本路径。"""

    home: Path
    codex_dir: Path
    agy_data_dir: Path
    agy_config_dir: Path
    claude_dir: Path
    dsh_dir: Path
    ledger_dir: Path
    ledger_db: Path
    worktrees_dir: Path
    custom_harnesses_file: Path
    probe_cache_file: Path
    backups_dir: Path
    runs_dir: Path = Path("/tmp")

    @classmethod
    def detect(
        cls,
        *,
        home: Path | None = None,
        codex_dir: Path | None = None,
        agy_data_dir: Path | None = None,
        agy_config_dir: Path | None = None,
        claude_dir: Path | None = None,
        dsh_dir: Path | None = None,
        ledger_dir: Path | None = None,
        custom_harnesses_file: Path | None = None,
    ) -> "BridgePaths":
        resolved_home = Path(home).expanduser().resolve() if home else owner_home()
        # 显式传入 home 时以该主目录隔离，避免测试或隔离环境意外泄漏宿主环境变量
        env_codex = None if home is not None else os.environ.get("CODEX_HOME")
        env_agy = None if home is not None else os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
        env_claude = None if home is not None else os.environ.get("CLAUDE_CONFIG_DIR")
        env_dsh = None if home is not None else os.environ.get("DSH_HOME")
        env_state = None if home is not None else os.environ.get("THREADLINE_STATE_DIR")
        env_harnesses = None if home is not None else os.environ.get("THREADLINE_HARNESSES_FILE")

        c_dir = Path(codex_dir or env_codex or (resolved_home / ".codex")).expanduser().resolve()
        a_data = Path(agy_data_dir or env_agy or (resolved_home / ".gemini" / "antigravity")).expanduser().resolve()
        a_cfg = Path(agy_config_dir or (resolved_home / ".gemini" / "config")).expanduser().resolve()
        cl_dir = Path(claude_dir or env_claude or (resolved_home / ".claude")).expanduser().resolve()
        d_dir = Path(dsh_dir or env_dsh or (resolved_home / ".dsh")).expanduser().resolve()
        l_dir = Path(ledger_dir or env_state or (resolved_home / ".local" / "share" / "threadline")).expanduser().resolve()
        h_file = Path(custom_harnesses_file or env_harnesses or (l_dir / "harnesses.json")).expanduser().resolve()
        return cls(
            home=resolved_home,
            codex_dir=c_dir,
            agy_data_dir=a_data,
            agy_config_dir=a_cfg,
            claude_dir=cl_dir,
            dsh_dir=d_dir,
            ledger_dir=l_dir,
            ledger_db=l_dir / "ledger.sqlite",
            worktrees_dir=l_dir / "worktrees",
            custom_harnesses_file=h_file,
            probe_cache_file=l_dir / "probe_cache.json",
            backups_dir=l_dir / "backups",
            runs_dir=l_dir / "runs",
        )


@dataclass(frozen=True)
class CustomHarnessSpec:
    """声明式自定义 CLI 引擎规格（来自 ~/.local/share/threadline/harnesses.json，无需改核心代码）。"""

    id: str
    label: str
    executable: str
    ro_args: tuple[str, ...] = ()
    rw_args: tuple[str, ...] = ()
    model_flag: str = "--model"
    default_model: str | None = None
    resume_flag: str | None = None
    prompt_via: str = "stdin"        # "stdin" | "arg"
    state_subpath: str | None = None # 例如 ".my-agent"（允许在 Seatbelt 中写入该软件自身状态目录）
    sessions_jsonl_dir: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "executable": self.executable,
            "ro_args": list(self.ro_args),
            "rw_args": list(self.rw_args),
            "model_flag": self.model_flag,
            "default_model": self.default_model,
            "resume_flag": self.resume_flag,
            "prompt_via": self.prompt_via,
            "state_subpath": self.state_subpath,
            "sessions_jsonl_dir": str(self.sessions_jsonl_dir) if self.sessions_jsonl_dir else None,
        }


def load_custom_harness_specs(paths: BridgePaths) -> list[CustomHarnessSpec]:
    """加载并校验用户自定义 CLI 引擎注册表（不存在则返回空列表）。"""
    cfg_file = paths.custom_harnesses_file
    try:
        if not cfg_file.is_file():
            return []
        raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []

    entries = raw.get("harnesses") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return []

    reserved = {"codex", "antigravity", "claude_code", "deepseek", "all", "both", "auto"}
    out: list[CustomHarnessSpec] = []
    seen: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        hid = str(item.get("id") or "").strip().lower()
        if not hid or hid in reserved or hid in seen or not SAFE_HARNESS_ID_RE.fullmatch(hid):
            continue
        exe = str(item.get("executable") or "").strip()
        if not exe:
            continue
        label = str(item.get("label") or hid).strip()[:80]
        ro_args = tuple(str(x) for x in (item.get("ro_args") or []) if isinstance(x, str))
        rw_args = tuple(str(x) for x in (item.get("rw_args") or ro_args) if isinstance(x, str))
        prompt_via = str(item.get("prompt_via") or "stdin").strip().lower()
        if prompt_via not in ("stdin", "arg"):
            prompt_via = "stdin"
        model_flag = str(item.get("model_flag") or "--model").strip()
        default_model = str(item.get("default_model")).strip() if item.get("default_model") else None
        if default_model and not SAFE_MODEL_SLUG_RE.fullmatch(default_model):
            default_model = None
        resume_flag = str(item.get("resume_flag")).strip() if item.get("resume_flag") else None
        state_subpath = str(item.get("state_subpath")).strip() if item.get("state_subpath") else None
        if state_subpath and (".." in Path(state_subpath).parts or Path(state_subpath).is_absolute()):
            state_subpath = None
        sess_dir: Path | None = None
        if item.get("sessions_jsonl_dir"):
            cand = Path(str(item["sessions_jsonl_dir"])).expanduser().resolve()
            if not is_forbidden_path(cand, home=paths.home):
                sess_dir = cand
        seen.add(hid)
        out.append(
            CustomHarnessSpec(
                id=hid,
                label=label,
                executable=exe,
                ro_args=ro_args,
                rw_args=rw_args,
                model_flag=model_flag,
                default_model=default_model,
                resume_flag=resume_flag,
                prompt_via=prompt_via,
                state_subpath=state_subpath,
                sessions_jsonl_dir=sess_dir,
            )
        )
    return out


def current_bridge_depth() -> int:
    raw = os.environ.get(BRIDGE_DEPTH_ENV, "0").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def check_not_recursive() -> None:
    """硬拦截嵌套跨端调用（防止 A -> B -> A/C 递归死循环）。"""
    depth = current_bridge_depth()
    if depth >= MAX_BRIDGE_DEPTH:
        raise RuntimeError(
            f"递归跨端调用已拦截（{BRIDGE_DEPTH_ENV}={depth} >= {MAX_BRIDGE_DEPTH}）。"
            "被桥接唤起的对端 Agent 不允许再次发起跨端呼叫。"
        )


def redact_secrets(text: str) -> tuple[str, int]:
    """对即将跨端传递的文本做确定性凭据脱敏，返回 (脱敏文本, 命中次数)。"""
    if not text:
        return "", 0
    hits = 0
    out = text
    for name, pat in _SECRET_PATTERNS:
        if name == "bearer_token":
            def _repl_bearer(m: re.Match[str]) -> str:
                nonlocal hits
                hits += 1
                return f"{m.group(1)}[REDACTED]"
            out = pat.sub(_repl_bearer, out)
        elif name == "kv_secret":
            def _repl_kv(m: re.Match[str]) -> str:
                nonlocal hits
                hits += 1
                return f"{m.group(1)}[REDACTED]"
            out = pat.sub(_repl_kv, out)
        else:
            def _repl_plain(_m: re.Match[str], tag: str = name) -> str:
                nonlocal hits
                hits += 1
                return f"[REDACTED:{tag}]"
            out = pat.sub(_repl_plain, out)
    return out, hits


_FENCE_TAG_RE = re.compile(r"(?i)</?\s*peer_context_evidence\s*>")
_ORPHAN_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def fence_untrusted_history(text: str) -> str:
    """将历史会话/账本内容脱敏、转义闭合标签并包裹在 <peer_context_evidence> 只读数据围栏内。"""
    safe, _ = redact_secrets(str(text or ""))
    # 旧消息可能含无法编码的 JSON 孤立代理项。只替换展示用的副本，保留原始记录。
    clean = _ORPHAN_SURROGATE_RE.sub("\ufffd", safe)
    neutralized = _FENCE_TAG_RE.sub("[ESCAPED_EVIDENCE_TAG]", clean)
    return f"<peer_context_evidence>\n{neutralized}\n</peer_context_evidence>"


def volume_key(root: Path) -> Callable[[str], str]:
    """只用于禁区和冲突判定。保留原路径进行授权、文件操作与展示。"""
    if sys.platform != "darwin":
        return str
    # Darwin SDK sys/unistd.h 中 _PC_CASE_SENSITIVE 为 11，CPython 未列出符号名。
    try:
        case_sensitive = os.pathconf(root, 11) == 1
    except (OSError, ValueError):
        case_sensitive = False
    if case_sensitive:
        return lambda value: unicodedata.normalize("NFC", value)
    return lambda value: unicodedata.normalize("NFC", value).casefold()


def private_locations(home: Path | None = None) -> tuple[Callable[[str], str], set[str]]:
    base = (home or owner_home()).resolve()
    key = volume_key(base)
    return key, {key(str((base / rel).resolve())) for rel in FORBIDDEN_HOME_SUBPATHS}


def is_forbidden_path(path: Path, home: Path | None = None) -> bool:
    """判断路径是否命中敏感凭据/密钥目录禁区。"""
    resolved = path.expanduser().resolve()
    key, forbidden = private_locations(home)
    return any(key(str(part)) in forbidden for part in (resolved, *resolved.parents))


def validate_workspace(raw: str | Path, *, home: Path | None = None) -> Path:
    """校验主工作区为存在的合法目录且不在敏感凭据禁区内。"""
    p = Path(raw).expanduser().resolve(strict=True)
    if not p.is_dir():
        raise ValueError(f"工作区不是有效目录：{p}")
    if is_forbidden_path(p, home=home):
        raise ValueError(f"拒绝访问敏感目录：{p}")
    return p


def validate_extra_read_paths(raw_paths: Iterable[str | Path] | None, *, home: Path | None = None) -> tuple[Path, ...]:
    """校验附加只读路径（文件或目录），拦截凭据禁区与不存在路径。"""
    if not raw_paths:
        return ()
    out: list[Path] = []
    seen: set[Path] = set()
    for item in raw_paths:
        if not item:
            continue
        p = Path(item).expanduser().resolve(strict=True)
        if is_forbidden_path(p, home=home):
            raise ValueError(f"附加只读路径命中敏感禁区：{p}")
        if p not in seen:
            seen.add(p)
            out.append(p)
    return tuple(out)


def read_codex_default_model(codex_dir: Path) -> str | None:
    """从 ~/.codex/config.toml 顶层只读探测默认模型名（绝不读取任何凭据字段）。"""
    cfg = codex_dir / "config.toml"
    try:
        if not cfg.is_file():
            return None
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("["):
                break
            m = re.match(r'^model\s*=\s*"([^"]+)"', stripped)
            if m and SAFE_MODEL_SLUG_RE.fullmatch(m.group(1)):
                return m.group(1)
    except OSError:
        return None
    return None


def read_claude_default_model(claude_dir: Path) -> str | None:
    """从 ~/.claude/settings.json 只读探测用户默认模型名（绝不读取任何密钥或环境变量）。"""
    cfg = claude_dir / "settings.json"
    try:
        if not cfg.is_file():
            return None
        data = json.loads(cfg.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict):
            model = data.get("model")
            if isinstance(model, str) and SAFE_MODEL_SLUG_RE.fullmatch(model.strip()):
                return model.strip()
    except (OSError, ValueError):
        return None
    return None


def trusted_executable(candidate: Path) -> Path | None:
    """校验本机可执行文件归属当前用户或 root 且不可被同组/全局写入。"""
    try:
        if not candidate.is_absolute() or ".." in candidate.parts:
            return None
        resolved = candidate.resolve(strict=True)
        info = resolved.stat()
        parent_info = resolved.parent.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        return None
    if info.st_uid not in (0, os.getuid()):
        return None
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH | stat.S_ISUID | stat.S_ISGID):
        return None
    if parent_info.st_uid not in (0, os.getuid()) or (parent_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        return None
    return resolved


# ---------------------------------------------------------------------------
# v5 实时 AGENTS.md 硬约束摘要与父工作区嵌套子 Git 仓发现
# ---------------------------------------------------------------------------

_AGENTS_DIGEST_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}
_SKIP_CHILD_SCAN_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".next", "dist", "build", ".cache", ".pytest_cache",
})


def extract_live_agents_digest(
    workspace: Path,
    *,
    home: Path | None = None,
    max_chars: int = 3000,
) -> dict[str, Any] | None:
    """按文件指纹零配置读取当前工作区（或所属 Git 根）最新的 AGENTS.md / CLAUDE.md 硬约束摘要。"""
    ws_resolved = workspace.expanduser().resolve()
    git_root = fast_git_root(ws_resolved)
    candidates: list[Path] = []
    for base in ([ws_resolved, git_root] if git_root and git_root != ws_resolved else [ws_resolved]):
        if base is None:
            continue
        for fname in ("AGENTS.md", "CLAUDE.md"):
            fp = base / fname
            if fp not in candidates:
                candidates.append(fp)

    chosen: Path | None = None
    for fp in candidates:
        try:
            if fp.is_file() and not fp.is_symlink() and not is_forbidden_path(fp, home=home):
                chosen = fp
                break
        except OSError:
            continue
    if chosen is None:
        return None

    try:
        st = chosen.stat()
        raw_bytes = chosen.read_bytes()
    except OSError:
        return None

    cache_key = str(chosen)
    hit = _AGENTS_DIGEST_CACHE.get(cache_key)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size and len(hit[2].get("excerpt", "")) <= max_chars + 80:
        return dict(hit[2])

    import hashlib

    sha16 = hashlib.sha256(raw_bytes).hexdigest()[:16]
    raw_text = raw_bytes.decode("utf-8", errors="replace").strip()
    safe_text, _ = redact_secrets(raw_text)
    if len(safe_text) > max_chars:
        excerpt = safe_text[:max_chars].rstrip() + f"\n...[已截断，原文件共 {len(raw_text)} 字]..."
    else:
        excerpt = safe_text

    payload = {
        "path": str(chosen),
        "name": chosen.name,
        "sha256": sha16,
        "bytes": st.st_size,
        "excerpt": excerpt,
    }
    if len(_AGENTS_DIGEST_CACHE) > 256:
        _AGENTS_DIGEST_CACHE.clear()
    _AGENTS_DIGEST_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, payload)
    return dict(payload)


def discover_child_git_repos(
    workspace: Path,
    *,
    home: Path | None = None,
    max_depth: int = 3,
    max_children: int = 10,
) -> list[Path]:
    """扫描父工作区下直接嵌套的独立子 Git 仓库（仅用于只读状态脉冲展示，绝不越界放宽写隔离）。"""
    ws_resolved = workspace.expanduser().resolve()
    ws_git = fast_git_root(ws_resolved)
    found: list[Path] = []
    base_parts = len(ws_resolved.parts)

    for dirpath, dirnames, _ in os.walk(ws_resolved):
        cur = Path(dirpath)
        depth = len(cur.parts) - base_parts
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _SKIP_CHILD_SCAN_DIRS and not d.startswith(".") and not d.startswith(".venv")
        )
        if depth > 0 and (cur / ".git").exists():
            try:
                rp = cur.resolve()
            except OSError:
                dirnames[:] = []
                continue
            if rp != ws_git and not is_forbidden_path(rp, home=home):
                found.append(rp)
            # 命中子 Git 仓后不再深入其内部子目录
            dirnames[:] = []
            if len(found) >= max_children:
                break
            continue
        if depth >= max_depth:
            dirnames[:] = []
    return found
