"""多引擎本地会话读取器（v4 极速零拷贝 WAL、尾部倒读、惰性脱敏、批量 Zstd 解码与并行检索）。

核心优化：
1. SQLite 活跃 WAL 默认直接 `?mode=ro` 零拷贝直读（仅遇真实锁/权限异常时回退临时拷贝），消除每轮数百 MB 整库复制；
2. Codex `thread_items` 倒序 `LIMIT` 截断、AGY `transcript.jsonl` 尾部块读取，且凭据脱敏仅作用于最终保留的 `max_turns` 条消息；
3. 新增轻量 `latest_session_header` 供 `bridge_status` 与智能路由使用，零正文解析开销；
4. Claude / DeepSeek / 自定义 JSONL 会话头按 `(path, dev, ino, mtime_ns, size)` 内存缓存；DeepSeek 多帧 `.zstd` 缓存未命中时合并为**单次批量 Node 解码**；
5. `search_sessions` 并发跨引擎执行，对 SQLite 和 JSONL 预筛后核对实际可见的消息。
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

from . import BUILTIN_RUNTIMES, normalize_runtime
from .config import BridgePaths, CustomHarnessSpec, fast_git_root, load_custom_harness_specs, redact_secrets
from .history_match import LiteralQuery


SESSION_SEARCH_WINDOW = 20
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
_INTERNAL_PREFIXES = (
    "<heartbeat",
    "<environment_context>",
    "<turn_aborted>",
    "<CONTEXT_SUMMARY>",
    "<local-command-",
    "<command-name>",
)

_CACHE_LOCK = threading.Lock()
# (path_str) -> ((dev, ino, mtime_ns, size), parsed_meta_dict)
_FILE_HEADER_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]] = {}
# (dsh_marker_str) -> ((dev, ino, mtime_ns, size), (title, [(role, text, ts_str), ...]))
_DSH_TURNS_CACHE: dict[str, tuple[tuple[int, int, int, int], tuple[str, list[tuple[str, str, str]]]]] = {}
# (projects_dir_str) -> (dir_mtime_ns, file_count, mapping)
_AGY_PROJECTS_CACHE: dict[str, tuple[int, int, dict[str, list[str]]]] = {}
# (home_str, path_env) -> bool
_DSH_ZSTD_CAP_CACHE: dict[tuple[str, str], bool] = {}


def _stat_sig(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


@dataclass
class MessageTurn:
    role: str           # "user" | "assistant"
    text: str
    timestamp: str = ""
    index: int = 0


@dataclass
class SessionSnapshot:
    runtime: str
    session_id: str
    title: str
    workspace: str
    updated_at: float   # Unix timestamp (seconds)
    updated_iso: str
    message_count: int
    turns: list[MessageTurn] = field(default_factory=list)
    artifacts: list[dict[str, str]] = field(default_factory=list)
    redacted_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "runtime": self.runtime,
            "session_id": self.session_id,
            "title": self.title,
            "workspace": self.workspace,
            "updated_at": self.updated_at,
            "updated_iso": self.updated_iso,
            "message_count": self.message_count,
            "turns": [
                {"index": t.index, "role": t.role, "timestamp": t.timestamp, "text": t.text}
                for t in self.turns
            ],
            "artifacts": self.artifacts,
            "redacted_count": self.redacted_count,
        }


def _iso_from_ts(ts: float) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    except (OSError, ValueError, OverflowError):
        return ""


def _parse_iso_to_ts(raw: str | int | float | None) -> float:
    if raw is None:
        return 0.0
    try:
        if isinstance(raw, (int, float)) or str(raw).strip().isdigit():
            val = float(raw)
            ts = val / 1000.0 if val > 1e12 else val
            datetime.fromtimestamp(ts, tz=timezone.utc)  # 隔离非有限数或超出日期范围的旧记录
            return ts
        text = str(raw).strip()
        if not text:
            return 0.0
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (OSError, ValueError, OverflowError):
        return 0.0


def _decode_file_uri(uri: str) -> str:
    if not uri:
        return ""
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        return str(Path(unquote(parsed.path)).expanduser())
    return str(Path(uri).expanduser())


def _normalize_workspace_group(primary: Path, linked: Iterable[Path] = ()) -> tuple[Path, ...]:
    out: list[Path] = [primary.expanduser().resolve()]
    seen = {out[0]}
    for item in linked:
        rp = Path(item).expanduser().resolve()
        if rp not in seen:
            seen.add(rp)
            out.append(rp)
    return tuple(out)


def _make_group_scorer(workspaces: tuple[Path, ...]):
    """构建带路径级缓存的工作区匹配打分器（精确同目录=1000，关联精确=920，同 Git 仓=800，跨仓=0）。"""
    targets = [(idx, ws, fast_git_root(ws)) for idx, ws in enumerate(workspaces)]
    memo: dict[str, int] = {}

    def _score(candidate_path: str) -> int:
        if not isinstance(candidate_path, str) or not candidate_path:
            return 0
        hit = memo.get(candidate_path)
        if hit is not None:
            return hit
        try:
            path = Path(candidate_path).expanduser()
            if not path.is_absolute():
                return 0
            cand = path.resolve()
        except (OSError, ValueError, RuntimeError):
            memo[candidate_path] = 0
            return 0
        cand_git = fast_git_root(cand)
        best = 0
        for idx, ws, ws_git in targets:
            sc = 0
            if cand == ws:
                sc = 1000 if idx == 0 else 920
            elif ws_git is not None and cand_git is not None and ws_git == cand_git:
                sc = 800
            if sc > best:
                best = sc
        memo[candidate_path] = best
        return best

    return _score


def _open_sqlite_safe(db_path: Path):
    """零拷贝优先只读打开 SQLite（原生支持活跃 WAL 并发读取；仅在真实锁或目录只读异常时回退瞬时拷贝）。"""
    try:
        if not db_path.is_file():
            return None, None
    except OSError:
        return None, None
    try:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0.6)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("SELECT 1").fetchone()
        return conn, None
    except (sqlite3.Error, OSError):
        pass

    wal = Path(str(db_path) + "-wal")
    shm = Path(str(db_path) + "-shm")
    tmp = tempfile.TemporaryDirectory(prefix="threadline-db-ro-")
    try:
        dst = Path(tmp.name) / db_path.name
        shutil.copy2(db_path, dst)
        if wal.is_file():
            shutil.copy2(wal, Path(str(dst) + "-wal"))
        if shm.is_file():
            shutil.copy2(shm, Path(str(dst) + "-shm"))
        try:
            conn = sqlite3.connect(dst.as_uri() + "?mode=ro", uri=True, timeout=1.0)
            conn.execute("SELECT 1").fetchone()
            return conn, tmp
        except sqlite3.Error:
            conn = sqlite3.connect(dst.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1.0)
            return conn, tmp
    except (sqlite3.Error, OSError):
        tmp.cleanup()
        return None, None


def _truncate_text(text: str, max_chars: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    head = max_chars * 2 // 3
    tail = max_chars - head
    return f"{cleaned[:head]}\n...[省略 {len(cleaned) - max_chars} 字]...\n{cleaned[-tail:]}"


def _extract_content_blocks(content: Any) -> str:
    """统一提取字符串或 Anthropic/OpenAI/DSH 消息 content 数组中的可见文本块。"""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                itype = str(item.get("type") or "")
                if itype == "text" and item.get("text"):
                    parts.append(str(item["text"]))
                elif itype in ("image", "localImage"):
                    parts.append("[附图见原会话]")
        return "\n".join(p.strip() for p in parts if p and p.strip()).strip()
    return ""


def _read_tail_lines(file_path: Path, max_bytes: int) -> tuple[list[str], bool]:
    """高效读取大文件尾部最多 max_bytes 字节并按行切分，返回 (lines, is_complete_file)。"""
    try:
        size = file_path.stat().st_size
    except OSError:
        return [], True
    if size <= max_bytes:
        try:
            return file_path.read_text(encoding="utf-8", errors="replace").splitlines(), True
        except OSError:
            return [], True
    try:
        with file_path.open("rb") as fh:
            fh.seek(size - max_bytes)
            chunk = fh.read(max_bytes)
        nl = chunk.find(b"\n")
        if nl != -1:
            chunk = chunk[nl + 1:]
        return chunk.decode("utf-8", errors="replace").splitlines(), False
    except OSError:
        return [], False


# ---------------------------------------------------------------------------
# 1. OpenAI Codex 本机 SQLite 读取器
# ---------------------------------------------------------------------------

def list_codex_sessions(
    paths: BridgePaths,
    workspace: Path,
    *,
    linked_workspaces: Iterable[Path] = (),
    limit: int = 10,
    include_archived: bool = False,
    exclude_session_id: str | None = None,
) -> list[dict[str, Any]]:
    ws_group = _normalize_workspace_group(workspace, linked_workspaces)
    scorer = _make_group_scorer(ws_group)
    db_path = paths.codex_dir / "state_5.sqlite"
    conn, tmp = _open_sqlite_safe(db_path)
    if conn is None:
        return []
    matches: list[tuple[int, float, dict[str, Any]]] = []
    try:
        where = "WHERE (thread_source IS NULL OR thread_source NOT IN ('guardian_review', 'subagent'))"
        if not include_archived:
            where += " AND (archived IS NULL OR archived = 0)"
        rows = conn.execute(
            f"SELECT id, name, title, cwd, updated_at FROM threads {where}"
        ).fetchall()
        for tid, name, title, cwd, updated_at in rows:
            if exclude_session_id and tid == exclude_session_id:
                continue
            score = scorer(cwd or "")
            if score <= 0:
                continue
            ts = _parse_iso_to_ts(updated_at)
            clean_title = " ".join(str(name or title or "未命名 Codex 线程").split())[:160]
            matches.append((
                score,
                ts,
                {
                    "runtime": "codex",
                    "session_id": str(tid),
                    "title": clean_title,
                    "workspace": str(cwd or ""),
                    "updated_at": ts,
                    "updated_iso": _iso_from_ts(ts),
                    "match_score": score,
                },
            ))
    except sqlite3.Error:
        return []
    finally:
        conn.close()
        if tmp is not None:
            tmp.cleanup()

    matches.sort(key=lambda item: (item[1] + (300.0 if item[0] >= 900 else 0.0)), reverse=True)
    return [item[2] for item in matches[:limit]]


def _parse_codex_item(raw_json: str) -> tuple[str, str] | None:
    try:
        msg = json.loads(raw_json)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(msg, dict):
        return None
    if msg.get("type") == "userMessage":
        bits = []
        for part in msg["content"] if isinstance(msg.get("content"), list) else []:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                body = str(part.get("text") or "")
                if body.lstrip().startswith(_INTERNAL_PREFIXES):
                    continue
                bits.append(body)
            elif ptype in ("image", "localImage"):
                bits.append("[附图见原会话]")
        text = "\n".join(bits).strip()
        return ("user", text) if text else None
    if msg.get("text") and msg.get("phase") != "commentary":
        text = str(msg["text"]).strip()
        return ("assistant", text) if text else None
    return None


def read_codex_session(
    paths: BridgePaths,
    session_meta: dict[str, Any],
    *,
    max_turns: int = 8,
    max_chars_per_turn: int = 1800,
) -> SessionSnapshot:
    db_path = paths.codex_dir / "thread_history_1.sqlite"
    conn, tmp = _open_sqlite_safe(db_path)
    raw_kept: list[tuple[str, str, float]] = []
    total = 0
    redacted_total = 0
    if conn is not None:
        try:
            fetch_limit = max(max_turns * 8, 60)
            rows = conn.execute(
                "SELECT item_json, created_at_ms FROM thread_items "
                "WHERE thread_id=? AND item_type IN ('userMessage','agentMessage') "
                "ORDER BY rollout_ordinal DESC, created_at_ms DESC LIMIT ?",
                (session_meta["session_id"], fetch_limit),
            ).fetchall()
            valid_in_window: list[tuple[str, str, float]] = []
            for raw_json, created_ms in rows:
                parsed = _parse_codex_item(raw_json)
                if parsed is None:
                    continue
                role, text = parsed
                ts = (float(created_ms) / 1000.0) if created_ms else 0.0
                valid_in_window.append((role, text, ts))
            if len(rows) < fetch_limit:
                total = len(valid_in_window)
            else:
                cnt_row = conn.execute(
                    "SELECT COUNT(*) FROM thread_items WHERE thread_id=? AND item_type IN ('userMessage','agentMessage')",
                    (session_meta["session_id"],),
                ).fetchone()
                total = int(cnt_row[0]) if cnt_row else len(valid_in_window)
            raw_kept = list(reversed(valid_in_window[:max_turns]))
        except sqlite3.Error:
            pass
        finally:
            conn.close()
            if tmp is not None:
                tmp.cleanup()

    turns: list[MessageTurn] = []
    start_idx = max(1, total - len(raw_kept) + 1)
    for offset, (role, text, ts) in enumerate(raw_kept):
        safe_text, hits = redact_secrets(text)
        redacted_total += hits
        turns.append(MessageTurn(
            role=role,
            text=_truncate_text(safe_text, max_chars_per_turn),
            timestamp=_iso_from_ts(ts),
            index=start_idx + offset,
        ))

    return SessionSnapshot(
        runtime="codex",
        session_id=session_meta["session_id"],
        title=session_meta["title"],
        workspace=session_meta["workspace"],
        updated_at=session_meta["updated_at"],
        updated_iso=session_meta["updated_iso"],
        message_count=total,
        turns=turns,
        artifacts=[],
        redacted_count=redacted_total,
    )


# ---------------------------------------------------------------------------
# 2. Google Antigravity 本机 DB + 尾部快读 Transcript + Artifacts 读取器
# ---------------------------------------------------------------------------

def _load_agy_project_roots(paths: BridgePaths) -> dict[str, list[str]]:
    pdir = paths.agy_config_dir / "projects"
    key = str(pdir)
    try:
        if not pdir.is_dir():
            return {}
        st = pdir.stat()
        files = list(pdir.glob("*.json"))
        fcount = len(files)
    except OSError:
        return {}
    with _CACHE_LOCK:
        hit = _AGY_PROJECTS_CACHE.get(key)
        if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == fcount:
            return hit[2]

    mapping: dict[str, list[str]] = {}
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        pid = str(data.get("id") or f.stem)
        roots: list[str] = []
        resources = ((data.get("projectResources") or {}).get("resources")) or []
        for res in resources:
            if not isinstance(res, dict):
                continue
            uri = res.get("folderUri") or (res.get("gitFolder") or {}).get("folderUri")
            if uri:
                roots.append(_decode_file_uri(str(uri)))
        if roots:
            mapping[pid] = roots
    with _CACHE_LOCK:
        _AGY_PROJECTS_CACHE[key] = (st.st_mtime_ns, fcount, mapping)
    return mapping


def list_agy_sessions(
    paths: BridgePaths,
    workspace: Path,
    *,
    linked_workspaces: Iterable[Path] = (),
    limit: int = 10,
    exclude_session_id: str | None = None,
) -> list[dict[str, Any]]:
    ws_group = _normalize_workspace_group(workspace, linked_workspaces)
    scorer = _make_group_scorer(ws_group)
    db_path = paths.agy_data_dir / "conversation_summaries.db"
    conn, tmp = _open_sqlite_safe(db_path)
    if conn is None:
        return []
    project_roots = _load_agy_project_roots(paths)
    matches: list[tuple[int, float, dict[str, Any]]] = []
    try:
        rows = conn.execute(
            "SELECT conversation_id, title, preview, workspace_uris, project_id, "
            "last_modified_time, step_count "
            "FROM conversation_summaries "
            "WHERE (parent_conversation_id IS NULL OR parent_conversation_id = '') "
            "AND (killed IS NULL OR killed = 0)"
        ).fetchall()
        for cid, title, preview, ws_uris_raw, project_id, last_mod, step_count in rows:
            if exclude_session_id and cid == exclude_session_id:
                continue
            cand_paths: list[str] = []
            if ws_uris_raw:
                try:
                    parsed = json.loads(ws_uris_raw)
                    if isinstance(parsed, list):
                        cand_paths.extend(_decode_file_uri(str(u)) for u in parsed if u)
                except ValueError:
                    cand_paths.append(_decode_file_uri(str(ws_uris_raw)))
            if project_id and project_id in project_roots:
                cand_paths.extend(project_roots[project_id])

            best_score = 0
            best_ws = ""
            for cp in cand_paths:
                sc = scorer(cp)
                if sc > best_score:
                    best_score = sc
                    best_ws = cp
            if best_score <= 0:
                continue

            ts = _parse_iso_to_ts(last_mod)
            transcript = paths.agy_data_dir / "brain" / str(cid) / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                t_mtime = transcript.stat().st_mtime
                if t_mtime > ts:
                    ts = t_mtime
            except OSError:
                pass

            clean_title = " ".join(str(title or preview or "未命名 Antigravity 对话").split())[:160]
            matches.append((
                best_score,
                ts,
                {
                    "runtime": "antigravity",
                    "session_id": str(cid),
                    "title": clean_title,
                    "workspace": best_ws,
                    "updated_at": ts,
                    "updated_iso": _iso_from_ts(ts),
                    "step_count": int(step_count or 0),
                    "message_count": int(step_count or 0),
                    "match_score": best_score,
                },
            ))
    except sqlite3.Error:
        return []
    finally:
        conn.close()
        if tmp is not None:
            tmp.cleanup()

    matches.sort(key=lambda item: (item[1] + (300.0 if item[0] >= 900 else 0.0)), reverse=True)
    return [item[2] for item in matches[:limit]]


def _extract_agy_user_text(raw: str) -> str:
    m = _USER_REQ_RE.search(raw)
    if m:
        return m.group(1).strip()
    cleaned = raw.strip()
    if cleaned.startswith(_INTERNAL_PREFIXES):
        return ""
    return cleaned


def _read_agy_artifacts(brain_dir: Path, *, max_artifacts: int = 3, max_chars: int = 800) -> tuple[list[dict[str, str]], int]:
    artifacts: list[dict[str, str]] = []
    redacted_hits = 0
    if not brain_dir.is_dir():
        return artifacts, 0
    md_files = sorted(
        (p for p in brain_dir.glob("*.md") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for f in md_files[:max_artifacts]:
        try:
            body = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        safe, hits = redact_secrets(body)
        redacted_hits += hits
        artifacts.append({
            "name": f.name,
            "path": str(f),
            "updated_iso": _iso_from_ts(f.stat().st_mtime),
            "excerpt": _truncate_text(safe, max_chars),
        })
    return artifacts, redacted_hits


def _parse_agy_lines_to_turns(lines: list[str], max_turns: int) -> tuple[list[tuple[str, str, str]], int]:
    recent: deque[tuple[str, str, str]] = deque(maxlen=max_turns)
    total = 0
    for line in lines:
        if '"USER_INPUT"' not in line and '"PLANNER_RESPONSE"' not in line:
            continue
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        stype = obj.get("type")
        role = ""
        text = ""
        if stype == "USER_INPUT":
            text = _extract_agy_user_text(str(obj.get("content") or ""))
            role = "user"
        elif stype == "PLANNER_RESPONSE":
            body = str(obj.get("content") or "").strip()
            if body:
                text = body
                role = "assistant"
        if not role or not text:
            continue
        total += 1
        recent.append((role, text, str(obj.get("created_at") or "")))
    return list(recent), total


def read_agy_session(
    paths: BridgePaths,
    session_meta: dict[str, Any],
    *,
    max_turns: int = 8,
    max_chars_per_turn: int = 1800,
    include_artifacts: bool = True,
) -> SessionSnapshot:
    cid = session_meta["session_id"]
    brain_dir = paths.agy_data_dir / "brain" / cid
    transcript = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
    kept_raw: list[tuple[str, str, str]] = []
    total = 0
    redacted_total = 0

    if transcript.is_file():
        # 超大 transcript 优先尾部读取（256KB -> 1MB -> 全量），避免把几十 MB 旧工具日志全量解析
        for window in (256 * 1024, 1024 * 1024, 64 * 1024 * 1024):
            lines, is_complete = _read_tail_lines(transcript, window)
            kept_raw, total = _parse_agy_lines_to_turns(lines, max_turns)
            if is_complete or len(kept_raw) >= max_turns:
                if not is_complete and int(session_meta.get("step_count") or 0) > total:
                    total = max(total, len(kept_raw))
                break

    turns: list[MessageTurn] = []
    start_idx = max(1, total - len(kept_raw) + 1)
    for offset, (role, text, ts_str) in enumerate(kept_raw):
        safe_text, hits = redact_secrets(text)
        redacted_total += hits
        turns.append(MessageTurn(
            role=role,
            text=_truncate_text(safe_text, max_chars_per_turn),
            timestamp=ts_str,
            index=start_idx + offset,
        ))

    if include_artifacts:
        artifacts, art_hits = _read_agy_artifacts(brain_dir)
        redacted_total += art_hits
    else:
        artifacts = []

    return SessionSnapshot(
        runtime="antigravity",
        session_id=cid,
        title=session_meta["title"],
        workspace=session_meta["workspace"],
        updated_at=session_meta["updated_at"],
        updated_iso=session_meta["updated_iso"],
        message_count=total,
        turns=turns,
        artifacts=artifacts,
        redacted_count=redacted_total,
    )


# ---------------------------------------------------------------------------
# 3. Anthropic Claude Code 本机 JSONL 会话读取器（带文件 mtime 头缓存）
# ---------------------------------------------------------------------------

def _read_claude_header_cached(jf: Path) -> dict[str, Any] | None:
    sig = _stat_sig(jf)
    if sig is None:
        return None
    key = f"claude:{jf}"
    with _CACHE_LOCK:
        hit = _FILE_HEADER_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]

    sid = jf.stem
    cwd = ""
    first_user_title = ""
    is_sidechain = False
    try:
        with jf.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 40 and cwd and first_user_title:
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("isSidechain") is True:
                    is_sidechain = True
                    break
                if not cwd and isinstance(obj.get("cwd"), str):
                    cwd = obj["cwd"]
                if obj.get("sessionId"):
                    sid = str(obj["sessionId"])
                if not first_user_title and obj.get("type") == "user":
                    msg = obj.get("message") or {}
                    raw_txt = _extract_content_blocks(msg.get("content"))
                    if raw_txt and not raw_txt.lstrip().startswith(_INTERNAL_PREFIXES):
                        safe_t, _ = redact_secrets(raw_txt)
                        first_user_title = " ".join(safe_t.split())[:120]
    except OSError:
        return None

    parsed = {
        "session_id": sid,
        "cwd": cwd,
        "title": first_user_title or "未命名 Claude Code 会话",
        "is_sidechain": is_sidechain,
        "mtime": sig[2] / 1e9,
    }
    with _CACHE_LOCK:
        if len(_FILE_HEADER_CACHE) > 2048:
            _FILE_HEADER_CACHE.clear()
        _FILE_HEADER_CACHE[key] = (sig, parsed)
    return parsed


def list_claude_sessions(
    paths: BridgePaths,
    workspace: Path,
    *,
    linked_workspaces: Iterable[Path] = (),
    limit: int = 10,
    exclude_session_id: str | None = None,
) -> list[dict[str, Any]]:
    """按事件内部真实 cwd 精准匹配中文/多级目录的 Claude Code 会话（自动排除 sidechain 子代理）。"""
    ws_group = _normalize_workspace_group(workspace, linked_workspaces)
    scorer = _make_group_scorer(ws_group)
    projects_dir = paths.claude_dir / "projects"
    try:
        if not projects_dir.is_dir():
            return []
        candidates = sorted(
            (
                p for p in projects_dir.glob("*/*.jsonl")
                if p.is_file() and not p.name.startswith("agent-")
            ),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:120]
    except OSError:
        return []

    matches: list[tuple[int, float, dict[str, Any]]] = []
    for jf in candidates:
        if exclude_session_id and jf.stem == exclude_session_id:
            continue
        hdr = _read_claude_header_cached(jf)
        if not hdr or hdr["is_sidechain"]:
            continue
        sid = hdr["session_id"]
        if exclude_session_id and sid == exclude_session_id:
            continue
        score = scorer(hdr["cwd"])
        if score <= 0:
            continue
        mtime = hdr["mtime"]
        matches.append((
            score,
            mtime,
            {
                "runtime": "claude_code",
                "session_id": sid,
                "title": hdr["title"],
                "workspace": hdr["cwd"],
                "updated_at": mtime,
                "updated_iso": _iso_from_ts(mtime),
                "file_path": str(jf),
                "match_score": score,
            },
        ))

    matches.sort(key=lambda item: (item[1] + (300.0 if item[0] >= 900 else 0.0)), reverse=True)
    return [item[2] for item in matches[:limit]]


def read_claude_session(
    paths: BridgePaths,
    session_meta: dict[str, Any],
    *,
    max_turns: int = 8,
    max_chars_per_turn: int = 1800,
) -> SessionSnapshot:
    del paths
    jf = Path(str(session_meta.get("file_path") or ""))
    recent_raw: deque[tuple[str, str, str]] = deque(maxlen=max_turns)
    total = 0
    redacted_total = 0
    if jf.is_file():
        lines, _ = _read_tail_lines(jf, 512 * 1024)
        for line in lines:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("isSidechain") is True:
                continue
            etype = obj.get("type")
            if etype not in ("user", "assistant"):
                continue
            msg = obj.get("message") or {}
            text = _extract_content_blocks(msg.get("content"))
            if not text or text.lstrip().startswith(_INTERNAL_PREFIXES):
                continue
            total += 1
            recent_raw.append((str(etype), text, str(obj.get("timestamp") or "")))

    turns: list[MessageTurn] = []
    start_idx = max(1, total - len(recent_raw) + 1)
    for offset, (role, text, ts_str) in enumerate(recent_raw):
        safe_text, hits = redact_secrets(text)
        redacted_total += hits
        turns.append(MessageTurn(
            role=role,
            text=_truncate_text(safe_text, max_chars_per_turn),
            timestamp=ts_str,
            index=start_idx + offset,
        ))

    return SessionSnapshot(
        runtime="claude_code",
        session_id=session_meta["session_id"],
        title=session_meta["title"],
        workspace=session_meta["workspace"],
        updated_at=session_meta["updated_at"],
        updated_iso=session_meta["updated_iso"],
        message_count=total,
        turns=turns,
        artifacts=[],
        redacted_count=redacted_total,
    )


# ---------------------------------------------------------------------------
# 4. DeepSeek Harness（DSH）本机会话读取器（批量单进程 Node Zstd + mtime 缓存）
# ---------------------------------------------------------------------------

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def _find_node_with_zstd(home: Path) -> Path | None:
    """定位本机支持 node:zlib zstdDecompressSync 的 Node.js（Node >= 22.15）。"""
    candidates: list[Path] = []
    which_node = shutil.which("node")
    if which_node:
        candidates.append(Path(which_node))
    local_dir = home / ".local"
    if local_dir.is_dir():
        for p in sorted(local_dir.glob("node-*/bin/node"), reverse=True):
            candidates.append(p)
    candidates.extend([
        Path("/opt/homebrew/bin/node"),
        Path("/usr/local/bin/node"),
    ])
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def can_decode_dsh_zstd(home: Path) -> bool:
    """检查并缓存当前本机环境是否具备解码 DSH 多帧 Zstd 会话的能力（进程内仅探测一次）。"""
    cache_key = (str(home), os.environ.get("PATH", ""))
    with _CACHE_LOCK:
        hit = _DSH_ZSTD_CAP_CACHE.get(cache_key)
        if hit is not None:
            return hit

    ok = False
    try:
        from compression import zstd as _py_zstd  # type: ignore[import-not-found]
        del _py_zstd
        ok = True
    except Exception:
        pass
    if not ok and shutil.which("zstd"):
        ok = True
    if not ok:
        node_bin = _find_node_with_zstd(home)
        if node_bin is not None:
            try:
                res = subprocess.run(
                    [str(node_bin), "-e", 'process.exit(typeof require("node:zlib").zstdDecompressSync==="function"?0:1)'],
                    capture_output=True,
                    timeout=3,
                    check=False,
                )
                ok = res.returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False

    with _CACHE_LOCK:
        _DSH_ZSTD_CAP_CACHE[cache_key] = ok
    return ok


def _decode_dsh_zstd_lines(file_path: Path, *, home: Path, max_frames: int = 0) -> list[str]:
    """解码 DeepSeek Harness 多帧拼接的 session.v4.jsonl.zstd（Python 3.14+ 标准库 -> Node -> zstd CLI）。"""
    try:
        raw = file_path.read_bytes()
    except OSError:
        return []
    if not raw:
        return []

    try:
        from compression import zstd as py_zstd  # type: ignore[import-not-found]
        positions: list[int] = []
        idx = 0
        while True:
            pos = raw.find(_ZSTD_MAGIC, idx)
            if pos == -1:
                break
            positions.append(pos)
            idx = pos + 4
            if max_frames and len(positions) > max_frames:
                break
        lines: list[str] = []
        limit_n = max_frames if max_frames else len(positions)
        for k in range(min(limit_n, len(positions))):
            end = positions[k + 1] if k + 1 < len(positions) else len(raw)
            chunk = py_zstd.decompress(raw[positions[k]:end]).decode("utf-8", errors="replace")
            lines.extend(ln for ln in chunk.splitlines() if ln.strip())
        return lines
    except Exception:
        pass

    node_bin = _find_node_with_zstd(home)
    if node_bin is not None:
        js = (
            'const fs=require("node:fs"),zlib=require("node:zlib");'
            'if(typeof zlib.zstdDecompressSync!=="function")process.exit(2);'
            'const buf=fs.readFileSync(process.argv[1]);'
            'const maxF=parseInt(process.argv[2]||"0",10);'
            'const magic=Buffer.from([0x28,0xb5,0x2f,0xfd]);'
            'const offs=[];let i=0;'
            'while((i=buf.indexOf(magic,i))!==-1){offs.push(i);i+=4;if(maxF>0&&offs.length>maxF)break;}'
            'const lim=maxF>0?Math.min(maxF,offs.length):offs.length;'
            'for(let k=0;k<lim;k++){'
            'const end=k+1<offs.length?offs[k+1]:buf.length;'
            'try{process.stdout.write(zlib.zstdDecompressSync(buf.subarray(offs[k],end)).toString("utf8")+"\\n");}catch(e){}'
            '}'
        )
        try:
            proc = subprocess.run(
                [str(node_bin), "-e", js, str(file_path), str(max_frames)],
                capture_output=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return [ln for ln in proc.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        except (OSError, subprocess.SubprocessError):
            pass

    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        try:
            proc = subprocess.run([zstd_bin, "-dc", str(file_path)], capture_output=True, timeout=6, check=False)
            if proc.returncode == 0 and proc.stdout:
                all_lines = [ln for ln in proc.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
                return all_lines[:max_frames] if max_frames else all_lines
        except (OSError, subprocess.SubprocessError):
            pass
    return []


def _decode_dsh_zstd_headers_batch(zfiles: list[Path], *, home: Path, max_frames: int = 20) -> dict[str, list[str]]:
    """一次子进程批量解码多个 DSH `.zstd` 会话的前 max_frames 帧（彻底消灭 45× Node 启动风暴）。"""
    if not zfiles:
        return {}
    # 1. Python 3.14+ 原生零子进程
    try:
        from compression import zstd as _py_zstd  # type: ignore[import-not-found]
        del _py_zstd
        return {str(zf): _decode_dsh_zstd_lines(zf, home=home, max_frames=max_frames) for zf in zfiles}
    except Exception:
        pass

    # 2. 单次 Node 批量解码所有未命中缓存的 zstd 文件
    node_bin = _find_node_with_zstd(home)
    if node_bin is not None:
        js = (
            'const fs=require("node:fs"),zlib=require("node:zlib");'
            'if(typeof zlib.zstdDecompressSync!=="function")process.exit(2);'
            'const req=JSON.parse(fs.readFileSync(0,"utf8"));'
            'const maxF=req.max_frames||20;'
            'const magic=Buffer.from([0x28,0xb5,0x2f,0xfd]);'
            'const out={};'
            'for(const fp of req.files){'
            '  try{'
            '    const buf=fs.readFileSync(fp);'
            '    const offs=[];let i=0;'
            '    while((i=buf.indexOf(magic,i))!==-1){offs.push(i);i+=4;if(offs.length>maxF)break;}'
            '    const lim=Math.min(maxF,offs.length);'
            '    const lines=[];'
            '    for(let k=0;k<lim;k++){'
            '      const end=k+1<offs.length?offs[k+1]:buf.length;'
            '      try{'
            '        const txt=zlib.zstdDecompressSync(buf.subarray(offs[k],end)).toString("utf8");'
            '        for(const ln of txt.split(/\\r?\\n/)){if(ln.trim())lines.push(ln);}'
            '      }catch(e){}'
            '    }'
            '    out[fp]=lines;'
            '  }catch(e){out[fp]=[];}'
            '}'
            'process.stdout.write(JSON.stringify(out));'
        )
        payload = json.dumps({"max_frames": max_frames, "files": [str(z) for z in zfiles]}).encode("utf-8")
        try:
            proc = subprocess.run(
                [str(node_bin), "-e", js],
                input=payload,
                capture_output=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                parsed = json.loads(proc.stdout.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    return {str(k): list(v) for k, v in parsed.items() if isinstance(v, list)}
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    return {str(zf): _decode_dsh_zstd_lines(zf, home=home, max_frames=max_frames) for zf in zfiles}


def _parse_dsh_head_lines(sdir: Path, head_lines: list[str], mtime: float) -> dict[str, Any]:
    sid = sdir.name
    cwd = ""
    title = ""
    first_user = ""
    is_subagent = False
    for ln in head_lines:
        if not ln.startswith("{"):
            continue
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        otype = obj.get("type")
        if otype == "session":
            sid = str(obj.get("id") or sid)
            cwd = str(obj.get("cwd") or "")
            if int(obj.get("delegationDepth") or 0) > 0:
                is_subagent = True
                break
        elif otype == "session/title":
            raw_t = str((obj.get("data") or {}).get("title") or "").strip()
            if raw_t:
                safe_t, _ = redact_secrets(raw_t)
                title = " ".join(safe_t.split())[:140]
        elif otype == "user/message" and not first_user:
            raw_u = _extract_content_blocks((obj.get("data") or {}).get("content"))
            if raw_u:
                safe_u, _ = redact_secrets(raw_u)
                first_user = " ".join(safe_u.split())[:120]
    return {
        "session_id": sid,
        "cwd": cwd,
        "title": title or first_user or "未命名 DeepSeek Harness 会话",
        "is_subagent": is_subagent,
        "mtime": mtime,
    }


def _read_dsh_event_lines(session_dir: Path, *, home: Path, max_frames: int = 0) -> tuple[list[str], float]:
    """读取单个 DSH 会话目录下的事件行（优先明文 session*.jsonl，其次 session.v4.jsonl.zstd）。"""
    for plain_name in ("session.jsonl", "session.v4.jsonl"):
        plain = session_dir / plain_name
        if plain.is_file():
            try:
                mtime = plain.stat().st_mtime
                lines = [ln for ln in plain.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                return (lines[:max_frames] if max_frames else lines), mtime
            except OSError:
                return [], 0.0
    zfile = session_dir / "session.v4.jsonl.zstd"
    if zfile.is_file():
        try:
            mtime = zfile.stat().st_mtime
        except OSError:
            mtime = 0.0
        return _decode_dsh_zstd_lines(zfile, home=home, max_frames=max_frames), mtime
    return [], 0.0


def list_dsh_sessions(
    paths: BridgePaths,
    workspace: Path,
    *,
    linked_workspaces: Iterable[Path] = (),
    limit: int = 10,
    exclude_session_id: str | None = None,
) -> list[dict[str, Any]]:
    """按事件头中的真实 cwd 列出 DeepSeek Harness（~/.dsh/sessions）匹配当前项目组的会话（带 mtime 缓存 + 单次批量解码）。"""
    ws_group = _normalize_workspace_group(workspace, linked_workspaces)
    scorer = _make_group_scorer(ws_group)
    sess_root = paths.dsh_dir / "sessions"
    try:
        if not sess_root.is_dir():
            return []
        cand_items: list[tuple[float, Path, Path, bool, tuple[int, int, int, int]]] = []
        for sdir in sess_root.glob("*/session-*"):
            if not sdir.is_dir():
                continue
            plain = sdir / "session.jsonl"
            if not plain.is_file():
                plain = sdir / "session.v4.jsonl"
            if plain.is_file():
                sig = _stat_sig(plain)
                if sig is not None:
                    cand_items.append((sig[2] / 1e9, sdir, plain, False, sig))
                continue
            zfile = sdir / "session.v4.jsonl.zstd"
            if zfile.is_file():
                sig = _stat_sig(zfile)
                if sig is not None:
                    cand_items.append((sig[2] / 1e9, sdir, zfile, True, sig))
        cand_items.sort(key=lambda x: x[0], reverse=True)
    except OSError:
        return []

    top_items = cand_items[:45]
    parsed_by_dir: dict[Path, dict[str, Any]] = {}
    zstd_misses: list[tuple[Path, Path, float, tuple[int, int, int, int]]] = []

    for mtime, sdir, marker, is_zstd, sig in top_items:
        if exclude_session_id and sdir.name == exclude_session_id:
            continue
        cache_key = f"dsh:{marker}"
        with _CACHE_LOCK:
            hit = _FILE_HEADER_CACHE.get(cache_key)
            if hit is not None and hit[0] == sig:
                parsed_by_dir[sdir] = hit[1]
                continue
        if not is_zstd:
            try:
                lines = [ln for ln in marker.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()][:20]
            except OSError:
                lines = []
            hdr = _parse_dsh_head_lines(sdir, lines, mtime)
            with _CACHE_LOCK:
                _FILE_HEADER_CACHE[cache_key] = (sig, hdr)
            parsed_by_dir[sdir] = hdr
        else:
            zstd_misses.append((sdir, marker, mtime, sig))

    if zstd_misses:
        batch = _decode_dsh_zstd_headers_batch([m for _, m, _, _ in zstd_misses], home=paths.home, max_frames=20)
        for sdir, marker, mtime, sig in zstd_misses:
            lines = batch.get(str(marker)) or []
            hdr = _parse_dsh_head_lines(sdir, lines, mtime)
            with _CACHE_LOCK:
                if len(_FILE_HEADER_CACHE) > 2048:
                    _FILE_HEADER_CACHE.clear()
                _FILE_HEADER_CACHE[f"dsh:{marker}"] = (sig, hdr)
            parsed_by_dir[sdir] = hdr

    matches: list[tuple[int, float, dict[str, Any]]] = []
    for mtime, sdir, _, _, _ in top_items:
        hdr = parsed_by_dir.get(sdir)
        if not hdr or hdr["is_subagent"]:
            continue
        sid = hdr["session_id"]
        if exclude_session_id and sid == exclude_session_id:
            continue
        score = scorer(hdr["cwd"])
        if score <= 0:
            continue
        matches.append((
            score,
            mtime,
            {
                "runtime": "deepseek",
                "session_id": sid,
                "title": hdr["title"],
                "workspace": hdr["cwd"],
                "updated_at": mtime,
                "updated_iso": _iso_from_ts(mtime),
                "session_dir": str(sdir),
                "match_score": score,
            },
        ))

    matches.sort(key=lambda item: (item[1] + (300.0 if item[0] >= 900 else 0.0)), reverse=True)
    return [item[2] for item in matches[:limit]]


def _load_dsh_raw_turns_cached(sdir: Path, *, home: Path, fallback_title: str) -> tuple[str, list[tuple[str, str, str]]]:
    """按 (marker_path, stat_sig) 缓存 DSH 会话已解析轮次，彻底消除搜索时重复起 Node 解压 Zstd。"""
    marker: Path | None = None
    for name in ("session.jsonl", "session.v4.jsonl", "session.v4.jsonl.zstd"):
        cand = sdir / name
        if cand.is_file():
            marker = cand
            break
    if marker is None:
        return fallback_title, []

    sig = _stat_sig(marker)
    key = str(marker)
    if sig is not None:
        with _CACHE_LOCK:
            hit = _DSH_TURNS_CACHE.get(key)
            if hit is not None and hit[0] == sig:
                return hit[1]

    lines, _ = _read_dsh_event_lines(sdir, home=home, max_frames=0)
    title = fallback_title
    all_raw: list[tuple[str, str, str]] = []
    for ln in lines:
        if not ln.startswith("{"):
            continue
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        otype = obj.get("type")
        if otype == "session/title":
            raw_t = str((obj.get("data") or {}).get("title") or "").strip()
            if raw_t:
                safe_t, _ = redact_secrets(raw_t)
                title = " ".join(safe_t.split())[:140]
        elif otype == "user/message":
            text = _extract_content_blocks((obj.get("data") or {}).get("content"))
            if not text or text.lstrip().startswith(_INTERNAL_PREFIXES):
                continue
            all_raw.append(("user", text, _iso_from_ts(_parse_iso_to_ts(obj.get("time")))))
        elif otype == "assistant/message":
            msg = ((obj.get("data") or {}).get("message")) or {}
            text = _extract_content_blocks(msg.get("content"))
            if not text:
                continue
            all_raw.append(("assistant", text, _iso_from_ts(_parse_iso_to_ts(obj.get("time")))))

    if sig is not None:
        with _CACHE_LOCK:
            if len(_DSH_TURNS_CACHE) > 64:
                _DSH_TURNS_CACHE.clear()
            _DSH_TURNS_CACHE[key] = (sig, (title, all_raw))
    return title, all_raw


def read_dsh_session(
    paths: BridgePaths,
    session_meta: dict[str, Any],
    *,
    max_turns: int = 8,
    max_chars_per_turn: int = 1800,
) -> SessionSnapshot:
    sdir = Path(str(session_meta.get("session_dir") or ""))
    fallback_title = str(session_meta.get("title") or "未命名 DeepSeek Harness 会话")
    title, all_raw = _load_dsh_raw_turns_cached(sdir, home=paths.home, fallback_title=fallback_title)
    total = len(all_raw)
    recent_raw = all_raw[-max_turns:] if max_turns > 0 else []
    redacted_total = 0

    turns: list[MessageTurn] = []
    start_idx = max(1, total - len(recent_raw) + 1)
    for offset, (role, text, ts_str) in enumerate(recent_raw):
        safe_text, hits = redact_secrets(text)
        redacted_total += hits
        turns.append(MessageTurn(
            role=role,
            text=_truncate_text(safe_text, max_chars_per_turn),
            timestamp=ts_str,
            index=start_idx + offset,
        ))

    return SessionSnapshot(
        runtime="deepseek",
        session_id=session_meta["session_id"],
        title=title,
        workspace=session_meta["workspace"],
        updated_at=session_meta["updated_at"],
        updated_iso=session_meta["updated_iso"],
        message_count=total,
        turns=turns,
        artifacts=[],
        redacted_count=redacted_total,
    )


# ---------------------------------------------------------------------------
# 5. 通用自定义引擎 JSONL 读取器（供 harnesses.json 接入任意未来软件）
# ---------------------------------------------------------------------------

def _read_custom_header_cached(spec: CustomHarnessSpec, jf: Path) -> dict[str, Any] | None:
    sig = _stat_sig(jf)
    if sig is None:
        return None
    key = f"custom:{spec.id}:{jf}"
    with _CACHE_LOCK:
        hit = _FILE_HEADER_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]

    sid = jf.stem
    cwd = ""
    title = ""
    try:
        with jf.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, ln in enumerate(fh):
                if idx >= 30 and cwd and title:
                    break
                ln = ln.strip()
                if not ln.startswith("{"):
                    continue
                try:
                    obj = json.loads(ln)
                except ValueError:
                    continue
                sid = str(obj.get("session_id") or obj.get("sessionId") or obj.get("id") or sid)
                if not cwd:
                    cwd = str(obj.get("cwd") or obj.get("workspace") or "")
                if not title and obj.get("title"):
                    safe_t, _ = redact_secrets(str(obj["title"]))
                    title = " ".join(safe_t.split())[:120]
                if not title and obj.get("role") == "user":
                    raw_u = _extract_content_blocks(obj.get("content") or obj.get("text") or "")
                    if raw_u:
                        safe_u, _ = redact_secrets(raw_u)
                        title = " ".join(safe_u.split())[:120]
    except OSError:
        return None

    parsed = {
        "session_id": sid,
        "cwd": cwd,
        "title": title or f"未命名 {spec.label} 会话",
        "mtime": sig[2] / 1e9,
    }
    with _CACHE_LOCK:
        if len(_FILE_HEADER_CACHE) > 2048:
            _FILE_HEADER_CACHE.clear()
        _FILE_HEADER_CACHE[key] = (sig, parsed)
    return parsed


def list_custom_jsonl_sessions(
    spec: CustomHarnessSpec,
    workspace: Path,
    *,
    linked_workspaces: Iterable[Path] = (),
    limit: int = 10,
    exclude_session_id: str | None = None,
) -> list[dict[str, Any]]:
    if spec.sessions_jsonl_dir is None or not spec.sessions_jsonl_dir.is_dir():
        return []
    ws_group = _normalize_workspace_group(workspace, linked_workspaces)
    scorer = _make_group_scorer(ws_group)
    try:
        files = sorted(
            (p for p in spec.sessions_jsonl_dir.rglob("*.jsonl") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:80]
    except OSError:
        return []

    matches: list[tuple[int, float, dict[str, Any]]] = []
    for jf in files:
        if exclude_session_id and jf.stem == exclude_session_id:
            continue
        hdr = _read_custom_header_cached(spec, jf)
        if not hdr:
            continue
        score = scorer(hdr["cwd"])
        if score <= 0:
            continue
        mtime = hdr["mtime"]
        matches.append((
            score,
            mtime,
            {
                "runtime": spec.id,
                "session_id": hdr["session_id"],
                "title": hdr["title"],
                "workspace": hdr["cwd"],
                "updated_at": mtime,
                "updated_iso": _iso_from_ts(mtime),
                "file_path": str(jf),
                "match_score": score,
            },
        ))

    matches.sort(key=lambda item: (item[1] + (300.0 if item[0] >= 900 else 0.0)), reverse=True)
    return [item[2] for item in matches[:limit]]


def read_custom_jsonl_session(
    spec: CustomHarnessSpec,
    session_meta: dict[str, Any],
    *,
    max_turns: int = 8,
    max_chars_per_turn: int = 1800,
) -> SessionSnapshot:
    jf = Path(str(session_meta.get("file_path") or ""))
    recent_raw: deque[tuple[str, str, str]] = deque(maxlen=max_turns)
    total = 0
    redacted_total = 0
    if jf.is_file():
        lines, _ = _read_tail_lines(jf, 512 * 1024)
        for ln in lines:
            ln = ln.strip()
            if not ln.startswith("{"):
                continue
            try:
                obj = json.loads(ln)
            except ValueError:
                continue
            role = str(obj.get("role") or obj.get("type") or "").lower()
            if role not in ("user", "assistant"):
                continue
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            text = _extract_content_blocks(msg.get("content") if "content" in msg else msg.get("text") or "")
            if not text:
                continue
            total += 1
            recent_raw.append((role, text, str(obj.get("timestamp") or "")))

    turns: list[MessageTurn] = []
    start_idx = max(1, total - len(recent_raw) + 1)
    for offset, (role, text, ts_str) in enumerate(recent_raw):
        safe_text, hits = redact_secrets(text)
        redacted_total += hits
        turns.append(MessageTurn(
            role=role,
            text=_truncate_text(safe_text, max_chars_per_turn),
            timestamp=ts_str,
            index=start_idx + offset,
        ))

    return SessionSnapshot(
        runtime=spec.id,
        session_id=session_meta["session_id"],
        title=session_meta["title"],
        workspace=session_meta["workspace"],
        updated_at=session_meta["updated_at"],
        updated_iso=session_meta["updated_iso"],
        message_count=total,
        turns=turns,
        artifacts=[],
        redacted_count=redacted_total,
    )


# ---------------------------------------------------------------------------
# 统一多引擎分发读取、轻量会话头读取与并行跨全网历史检索
# ---------------------------------------------------------------------------

def list_runtime_sessions(
    paths: BridgePaths,
    runtime: str,
    workspace: Path,
    *,
    linked_workspaces: Iterable[Path] = (),
    limit: int = 10,
    exclude_session_id: str | None = None,
) -> list[dict[str, Any]]:
    rt = normalize_runtime(runtime)
    if rt == "codex":
        return list_codex_sessions(paths, workspace, linked_workspaces=linked_workspaces, limit=limit, exclude_session_id=exclude_session_id)
    if rt == "antigravity":
        return list_agy_sessions(paths, workspace, linked_workspaces=linked_workspaces, limit=limit, exclude_session_id=exclude_session_id)
    if rt == "claude_code":
        return list_claude_sessions(paths, workspace, linked_workspaces=linked_workspaces, limit=limit, exclude_session_id=exclude_session_id)
    if rt == "deepseek":
        return list_dsh_sessions(paths, workspace, linked_workspaces=linked_workspaces, limit=limit, exclude_session_id=exclude_session_id)
    for spec in load_custom_harness_specs(paths):
        if spec.id == rt:
            return list_custom_jsonl_sessions(spec, workspace, linked_workspaces=linked_workspaces, limit=limit, exclude_session_id=exclude_session_id)
    raise ValueError(f"Unsupported runtime: {runtime!r}")


def latest_session_header(
    paths: BridgePaths,
    runtime: str,
    workspace: Path,
    *,
    linked_workspaces: Iterable[Path] = (),
    exclude_session_id: str | None = None,
) -> dict[str, Any] | None:
    """极速获取指定运行时最新一条会话的元信息头（不读取聊天正文与 Artifacts，供 bridge_status 与路由零开销使用）。"""
    items = list_runtime_sessions(
        paths,
        runtime,
        workspace,
        linked_workspaces=linked_workspaces,
        limit=1,
        exclude_session_id=exclude_session_id,
    )
    return items[0] if items else None


def read_runtime_session(
    paths: BridgePaths,
    runtime: str,
    session_meta: dict[str, Any],
    *,
    max_turns: int = 8,
    max_chars_per_turn: int = 1800,
    include_artifacts: bool = True,
) -> SessionSnapshot:
    rt = normalize_runtime(runtime)
    if rt == "codex":
        return read_codex_session(paths, session_meta, max_turns=max_turns, max_chars_per_turn=max_chars_per_turn)
    if rt == "antigravity":
        return read_agy_session(paths, session_meta, max_turns=max_turns, max_chars_per_turn=max_chars_per_turn, include_artifacts=include_artifacts)
    if rt == "claude_code":
        return read_claude_session(paths, session_meta, max_turns=max_turns, max_chars_per_turn=max_chars_per_turn)
    if rt == "deepseek":
        return read_dsh_session(paths, session_meta, max_turns=max_turns, max_chars_per_turn=max_chars_per_turn)
    for spec in load_custom_harness_specs(paths):
        if spec.id == rt:
            return read_custom_jsonl_session(spec, session_meta, max_turns=max_turns, max_chars_per_turn=max_chars_per_turn)
    raise ValueError(f"Unsupported runtime: {runtime!r}")


def latest_session_snapshot(
    paths: BridgePaths,
    runtime: str,
    workspace: Path,
    *,
    linked_workspaces: Iterable[Path] = (),
    max_turns: int = 8,
    max_chars_per_turn: int = 1800,
    exclude_session_id: str | None = None,
    include_artifacts: bool = True,
) -> SessionSnapshot | None:
    """获取指定运行时在当前项目工作区组下最新活跃的一条会话快照。"""
    rt = normalize_runtime(runtime)
    items = list_runtime_sessions(
        paths,
        rt,
        workspace,
        linked_workspaces=linked_workspaces,
        limit=1,
        exclude_session_id=exclude_session_id,
    )
    if not items:
        return None
    return read_runtime_session(
        paths,
        rt,
        items[0],
        max_turns=max_turns,
        max_chars_per_turn=max_chars_per_turn,
        include_artifacts=include_artifacts,
    )


def _extract_snippet(text: str, q_low: str, role: str) -> str | None:
    pos = text.casefold().find(q_low)
    if pos == -1:
        return None
    safe_text, _ = redact_secrets(text)
    folded = safe_text.casefold()
    begin = folded.find(q_low)
    if begin == -1:
        return None
    end = begin + len(q_low)
    if len(folded) != len(safe_text):
        # ß 等字符可折叠为多个字符。只在长度变化时把命中区间映回原文坐标。
        offset = 0
        for index, char in enumerate(safe_text):
            next_offset = offset + len(char.casefold())
            if offset <= begin < next_offset:
                begin = index
            if next_offset >= end:
                end = index + 1
                break
            offset = next_offset
    return f"[{role}] {safe_text[max(0, begin - 90):end + 150].strip()}"


def _search_codex_fast(paths: BridgePaths, metas: list[dict[str, Any]], needle: LiteralQuery) -> list[dict[str, Any]]:
    """一次打开只读会话库。以可见正文命中数限流，忽略元数据、内部消息和坏行。"""
    if not metas:
        return []
    snippets_by_tid: dict[str, list[str]] = {meta["session_id"]: [] for meta in metas}
    remaining = len(snippets_by_tid)
    q_low = needle.text

    db_path = paths.codex_dir / "thread_history_1.sqlite"
    conn, tmp = _open_sqlite_safe(db_path)
    if conn is not None:
        try:
            tids = list(snippets_by_tid)
            ph = ",".join("?" for _ in tids)
            conn.create_function("tl_json_candidate", 1, needle.json_candidate)
            rows = conn.execute(
                f"SELECT thread_id, item_json FROM thread_items "
                f"WHERE thread_id IN ({ph}) AND item_type IN ('userMessage','agentMessage') "
                "AND tl_json_candidate(item_json) ORDER BY created_at_ms DESC",
                tids,
            )
            for tid, raw_json in rows:
                bucket = snippets_by_tid.get(str(tid))
                if bucket is None or len(bucket) >= 2:
                    continue
                parsed = _parse_codex_item(raw_json)
                if parsed is None:
                    continue
                snip = _extract_snippet(parsed[1], q_low, parsed[0])
                if snip:
                    bucket.append(snip)
                    if len(bucket) == 2:
                        remaining -= 1
                        if not remaining:
                            break
        except sqlite3.Error:
            pass
        finally:
            conn.close()
            if tmp is not None:
                tmp.cleanup()

    out: list[dict[str, Any]] = []
    for meta in metas:
        tid = meta["session_id"]
        title_hit = q_low in meta["title"].casefold()
        snips = snippets_by_tid.get(tid) or []
        if title_hit or snips:
            out.append({
                "runtime": "codex",
                "session_id": tid,
                "title": meta["title"],
                "workspace": meta["workspace"],
                "updated_at": meta["updated_at"],
                "updated_iso": meta["updated_iso"],
                "snippets": snips,
            })
    return out


def _search_one_runtime(
    paths: BridgePaths,
    rt: str,
    workspace: Path,
    linked_workspaces: tuple[Path, ...],
    needle: LiteralQuery,
) -> list[dict[str, Any]]:
    metas = list_runtime_sessions(paths, rt, workspace, linked_workspaces=linked_workspaces, limit=SESSION_SEARCH_WINDOW)
    if not metas:
        return []
    if rt == "codex":
        return _search_codex_fast(paths, metas, needle)

    q_low = needle.text
    hits: list[dict[str, Any]] = []
    for meta in metas:
        title_hit = q_low in meta["title"].casefold()
        matched_snippets: list[str] = []
        # 文本文件快速预筛：同时兼容 UTF-8 原文与 \uXXXX 转义 JSONL
        if rt == "antigravity":
            tf = paths.agy_data_dir / "brain" / meta["session_id"] / ".system_generated" / "logs" / "transcript.jsonl"
            if tf.is_file():
                lines, _ = _read_tail_lines(tf, 512 * 1024)
                for ln in reversed(lines):
                    if not needle.json_candidate(ln):
                        continue
                    try:
                        obj = json.loads(ln)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(obj, dict):
                        continue
                    stype = obj.get("type")
                    role, text = "", ""
                    if stype == "USER_INPUT":
                        role, text = "user", _extract_agy_user_text(str(obj.get("content") or ""))
                    elif stype == "PLANNER_RESPONSE":
                        role, text = "assistant", str(obj.get("content") or "").strip()
                    if role and text:
                        snip = _extract_snippet(text, q_low, role)
                        if snip:
                            matched_snippets.append(snip)
                            if len(matched_snippets) >= 2:
                                break
        elif rt in ("claude_code",) or meta.get("file_path"):
            fp = Path(str(meta.get("file_path") or ""))
            if fp.is_file():
                lines, _ = _read_tail_lines(fp, 512 * 1024)
                for ln in reversed(lines):
                    if not needle.json_candidate(ln):
                        continue
                    try:
                        obj = json.loads(ln)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("isSidechain") is True:
                        continue
                    role = str(obj.get("role") or obj.get("type") or "").lower()
                    if role not in ("user", "assistant"):
                        continue
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
                    text = _extract_content_blocks(msg.get("content") if "content" in msg else msg.get("text") or "")
                    if text and not text.lstrip().startswith(_INTERNAL_PREFIXES):
                        snip = _extract_snippet(text, q_low, role)
                        if snip:
                            matched_snippets.append(snip)
                            if len(matched_snippets) >= 2:
                                break
        else:
            snap = read_runtime_session(paths, rt, meta, max_turns=12, max_chars_per_turn=800, include_artifacts=False)
            for turn in reversed(snap.turns):
                snip = _extract_snippet(turn.text, q_low, turn.role)
                if snip:
                    matched_snippets.append(snip)
                    if len(matched_snippets) >= 2:
                        break

        if title_hit or matched_snippets:
            hits.append({
                "runtime": rt,
                "session_id": meta["session_id"],
                "title": meta["title"],
                "workspace": meta["workspace"],
                "updated_at": meta["updated_at"],
                "updated_iso": meta["updated_iso"],
                "snippets": matched_snippets,
            })
    return hits


def search_sessions(
    paths: BridgePaths,
    workspace: Path,
    query: str,
    *,
    linked_workspaces: Iterable[Path] = (),
    runtime: str = "all",
    limit: int = 8,
) -> list[dict[str, Any]]:
    """按关键词并发跨全部已接入引擎（或指定引擎）极速检索同项目组历史决定。"""
    needle = LiteralQuery(query)
    if not needle.text or limit <= 0:
        return []
    custom_ids = tuple(s.id for s in load_custom_harness_specs(paths))
    all_rts = (*BUILTIN_RUNTIMES, *custom_ids)
    if runtime in ("all", "both"):
        targets = all_rts
    else:
        norm = normalize_runtime(runtime)
        if norm not in all_rts:
            raise ValueError(f"Unsupported runtime filter: {runtime!r}")
        targets = (norm,)

    linked_tuple = tuple(linked_workspaces)
    hits: list[dict[str, Any]] = []
    if len(targets) == 1:
        hits.extend(_search_one_runtime(paths, targets[0], workspace, linked_tuple, needle))
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
            futs = [
                pool.submit(_search_one_runtime, paths, rt, workspace, linked_tuple, needle)
                for rt in targets
            ]
            for fut in as_completed(futs):
                try:
                    hits.extend(fut.result())
                except Exception:
                    continue

    hits.sort(key=lambda h: (-h["updated_at"], h["runtime"], h["session_id"]))
    return hits[:limit]
