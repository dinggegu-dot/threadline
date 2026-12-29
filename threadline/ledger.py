"""本机共享多软件协同账本（0600 严格私有 SQLite，项目索引与字面检索）。

承载六大跨软件通用状态（无损向后兼容 v2/v3 已有账本记录）：
1. exchanges：跨端审计 / 优化 / 多轮追问（含 snapshot_json 支持增量 Delta Diff）/ 并发会诊 / 隔离试改；
2. project_pins：跨所有软件置顶共享的硬约束、关键架构决定与里程碑（支持 project / global 双层作用域、upsert 幂等覆盖与可选 TTL）；
3. inbox_messages：定向或广播（*）异步交接信箱（支持 project / global 作用域与按 runtime 独立已读状态）；
4. workspace_links：跨平行/兄弟目录的逻辑项目组绑定；
5. project_aliases：项目短别名注册表（如 afr / threadline / finance），免除反复手填长绝对路径；
6. async_jobs：非阻塞后台跨端任务状态表（10ms 派单、完成后自动落账与收件箱脉冲提醒）。
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import time
from typing import Any, Callable, Iterable
import uuid

from .config import SAFE_ALIAS_RE, canonical_project_key, fast_git_root
from .history_match import LiteralQuery, ascii_fold_suffices


GLOBAL_PROJECT_KEY = "__global__"
VALID_PIN_CATEGORIES = ("constraint", "decision", "milestone", "note")
VALID_SCOPES = ("project", "global")
_BUSY_SECONDS = 5

# 部分索引与查询使用同一条件，工单元数据查询无需读取大段模型响应。
_DELEGATION_SQL = "kind IN ('delegate', 'iterate', 'try_worktree', 'elevate') AND worktree_path != ''"
_DELEGATION_ORDER = "created_at DESC, round_index DESC, id DESC"
_DELEGATION_COLUMNS = "id, workspace, project_key, worktree_path, status, task_slug, round_index, undo_bundle_path"
_CLOSED_DELEGATION_STATUSES = {"applied", "discarded", "undone"}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS exchanges (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    created_iso TEXT NOT NULL,
    workspace TEXT NOT NULL,
    project_key TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    source_runtime TEXT NOT NULL,
    target_runtime TEXT NOT NULL,
    target_model TEXT NOT NULL DEFAULT '',
    target_session_id TEXT NOT NULL DEFAULT '',
    sandbox_mode TEXT NOT NULL DEFAULT 'read-only',
    task TEXT NOT NULL,
    dissatisfaction TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    response_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    worktree_path TEXT NOT NULL DEFAULT '',
    worktree_digest TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    parent_exchange_id TEXT NOT NULL DEFAULT '',
    round_index INTEGER NOT NULL DEFAULT 1,
    resumed_from_session TEXT NOT NULL DEFAULT '',
    snapshot_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_exchanges_ws_time ON exchanges(workspace, created_at DESC);

CREATE TABLE IF NOT EXISTS project_pins (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    created_iso TEXT NOT NULL,
    workspace TEXT NOT NULL,
    project_key TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'project',
    slug TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'decision',
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    author_runtime TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0,
    supersedes_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_pins_ws_active ON project_pins(workspace, active, created_at DESC);

CREATE TABLE IF NOT EXISTS inbox_messages (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    created_iso TEXT NOT NULL,
    workspace TEXT NOT NULL,
    project_key TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'project',
    from_runtime TEXT NOT NULL,
    to_runtime TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    related_exchange_id TEXT NOT NULL DEFAULT '',
    read_by_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_inbox_ws_time ON inbox_messages(workspace, created_at DESC);

CREATE TABLE IF NOT EXISTS workspace_links (
    ws_a TEXT NOT NULL,
    ws_b TEXT NOT NULL,
    created_at REAL NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (ws_a, ws_b)
);

CREATE TABLE IF NOT EXISTS project_aliases (
    alias TEXT PRIMARY KEY,
    workspace TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS async_jobs (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    created_iso TEXT NOT NULL,
    workspace TEXT NOT NULL,
    project_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    source_runtime TEXT NOT NULL,
    target_runtime TEXT NOT NULL,
    status TEXT NOT NULL,
    task TEXT NOT NULL,
    result_exchange_id TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    error_json TEXT NOT NULL DEFAULT '{}',
    duration_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_jobs_proj_time ON async_jobs(project_key, created_at DESC);
"""

_EXCHANGE_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("parent_exchange_id", "TEXT NOT NULL DEFAULT ''"),
    ("round_index", "INTEGER NOT NULL DEFAULT 1"),
    ("resumed_from_session", "TEXT NOT NULL DEFAULT ''"),
    ("project_key", "TEXT NOT NULL DEFAULT ''"),
    ("snapshot_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("task_slug", "TEXT NOT NULL DEFAULT ''"),
    ("spec_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("verify_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("undo_bundle_path", "TEXT NOT NULL DEFAULT ''"),
    ("auto_fix_used", "INTEGER NOT NULL DEFAULT 0"),
    ("response_ascii_fold", "INTEGER NOT NULL DEFAULT 0"),
)

_JOB_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("worker_pid", "INTEGER NOT NULL DEFAULT 0"),
    ("stage", "TEXT NOT NULL DEFAULT ''"),
    ("task_slug", "TEXT NOT NULL DEFAULT ''"),
    ("run_log_path", "TEXT NOT NULL DEFAULT ''"),
)

_PIN_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("project_key", "TEXT NOT NULL DEFAULT ''"),
    ("scope", "TEXT NOT NULL DEFAULT 'project'"),
    ("slug", "TEXT NOT NULL DEFAULT ''"),
    ("updated_at", "REAL NOT NULL DEFAULT 0"),
    ("expires_at", "REAL NOT NULL DEFAULT 0"),
    ("supersedes_id", "TEXT NOT NULL DEFAULT ''"),
)

_INBOX_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("project_key", "TEXT NOT NULL DEFAULT ''"),
    ("scope", "TEXT NOT NULL DEFAULT 'project'"),
)


def _iso_now(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _normalize_pin_slug(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(raw or "").strip().casefold())
    return cleaned[:160]


def _safe_project_key(raw_ws: str, scope: str = "project") -> str:
    if scope == "global":
        return GLOBAL_PROJECT_KEY
    try:
        return canonical_project_key(Path(raw_ws))
    except (OSError, ValueError, RuntimeError):
        return str(raw_ws)


def _same_canonical_project(path_a: Path, path_b: Path) -> bool:
    """严格项目边界判定：精确同目录，或同属一个 Git 仓库根（自动隔离嵌套但独立的子 Git 仓库及未绑定的子项目）。"""
    ra = path_a.resolve()
    rb = path_b.resolve()
    if ra == rb:
        return True
    git_a = fast_git_root(ra)
    git_b = fast_git_root(rb)
    if git_a is not None and git_b is not None:
        return git_a == git_b
    return False


def _make_group_authorizer(group: tuple[Path, ...]) -> Callable[[str], bool]:
    """构建带路径级缓存的严格项目组授权校验闭包，万行记录扫描零重复磁盘/路径开销。"""
    group_targets = [(ws, fast_git_root(ws)) for ws in group]
    memo: dict[str, bool] = {}

    def _check(record_ws_raw: str) -> bool:
        if not isinstance(record_ws_raw, str) or not record_ws_raw.startswith("/"):
            return False
        hit = memo.get(record_ws_raw)
        if hit is not None:
            return hit
        try:
            rec_ws = Path(record_ws_raw).resolve()
        except (OSError, ValueError, RuntimeError):
            memo[record_ws_raw] = False
            return False
        rec_git = fast_git_root(rec_ws)
        ok = any(
            rec_ws == ws or (rec_git is not None and ws_git is not None and rec_git == ws_git)
            for ws, ws_git in group_targets
        )
        memo[record_ws_raw] = ok
        return ok

    return _check


def _ws_authorized_in_group(record_ws_raw: str, group: tuple[Path, ...]) -> bool:
    """严格授权判定：用于 peer_reply 跨轮访问、remove_pin 删除及 list_pins/count_active_pins 项目共识归属。"""
    return _make_group_authorizer(group)(record_ws_raw)


def _group_project_keys(group: tuple[Path, ...], *, include_global: bool = False) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    for ws in group:
        for cand in (canonical_project_key(ws), str(ws.resolve())):
            if cand and cand not in seen:
                seen.add(cand)
                keys.append(cand)
    if include_global and GLOBAL_PROJECT_KEY not in seen:
        keys.append(GLOBAL_PROJECT_KEY)
    return keys


class BridgeLedger:
    """线程安全的本地 0600 SQLite 多端协同账本（按项目键查询）。"""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.db_path.parent, 0o700)
        self._init_db()

    def _ensure_private_permissions(self) -> None:
        """原子创建并强制核验账本主库及 SQLite 辅助文件权限严格为 0600，不达标则拒绝写入。"""
        if not self.db_path.exists():
            try:
                fd = os.open(str(self.db_path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            except FileExistsError:
                pass  # 并发首次打开时，已有另一连接创建此文件。
            else:
                os.close(fd)
        os.chmod(self.db_path, 0o600)
        actual = stat.S_IMODE(self.db_path.stat().st_mode)
        if actual != 0o600:
            raise PermissionError(f"共享账本权限核验失败（期望 0600，实际 {oct(actual)}）：{self.db_path}")
        for suffix in ("-wal", "-shm", "-journal"):
            aux = Path(str(self.db_path) + suffix)
            try:
                os.chmod(aux, 0o600)
            except FileNotFoundError:
                pass  # 最后一个并发连接关闭时会删除这些文件

    def _connect(self) -> sqlite3.Connection:
        self._ensure_private_permissions()
        conn = sqlite3.connect(str(self.db_path), timeout=_BUSY_SECONDS)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _enable_wal(conn: sqlite3.Connection) -> None:
        # 从普通日志切换为 WAL 需要独占锁，多个首次连接之间的锁升级可能直接失败。
        deadline = time.monotonic() + _BUSY_SECONDS
        pause = 0.005
        while True:
            try:
                conn.execute("PRAGMA journal_mode=WAL").fetchone()
                return
            except sqlite3.OperationalError as exc:
                remaining = deadline - time.monotonic()
                if str(exc) != "database is locked" or remaining <= 0:
                    raise
                time.sleep(min(remaining, pause))
                pause = min(0.1, pause * 2)

    def _migrate_table(self, conn: sqlite3.Connection, table: str, migrations: tuple[tuple[str, str], ...]) -> None:
        existing_cols = {
            str(r["name"])
            for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        for col_name, col_def in migrations:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            self._enable_wal(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            # 在检查旧列之前持有 SQLite 写锁。多宿主首次同时启动时，后到者需看到前一次完整迁移。
            conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_SQL)
            self._migrate_table(conn, "exchanges", _EXCHANGE_MIGRATIONS)
            self._migrate_table(conn, "project_pins", _PIN_MIGRATIONS)
            self._migrate_table(conn, "inbox_messages", _INBOX_MIGRATIONS)
            self._migrate_table(conn, "async_jobs", _JOB_MIGRATIONS)

            conn.execute("CREATE INDEX IF NOT EXISTS idx_exchanges_proj_time ON exchanges(project_key, created_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_exchanges_proj_slug ON exchanges(project_key, task_slug, created_at DESC)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_delegation_time ON exchanges("
                f"project_key, {_DELEGATION_ORDER}, worktree_path, workspace, status, task_slug, undo_bundle_path)"
                f" WHERE {_DELEGATION_SQL}"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_delegation_path ON exchanges("
                f"project_key, worktree_path, {_DELEGATION_ORDER}, workspace, status, undo_bundle_path)"
                f" WHERE {_DELEGATION_SQL}"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pins_proj_active ON project_pins(project_key, active, created_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pins_proj_slug ON project_pins(project_key, slug, active)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_inbox_proj_time ON inbox_messages(project_key, created_at DESC)")

            # 无损回填既有 v2/v3 记录的 project_key 与 slug
            for tbl in ("exchanges", "project_pins", "inbox_messages"):
                missing = conn.execute(f"SELECT id, workspace FROM {tbl} WHERE project_key = ''").fetchall()
                if missing:
                    updates = [(_safe_project_key(str(r["workspace"])), str(r["id"])) for r in missing]
                    conn.executemany(f"UPDATE {tbl} SET project_key = ? WHERE id = ?", updates)
            missing_slugs = conn.execute("SELECT id, title FROM project_pins WHERE slug = ''").fetchall()
            if missing_slugs:
                conn.executemany(
                    "UPDATE project_pins SET slug = ? WHERE id = ?",
                    [(_normalize_pin_slug(str(r["title"])), str(r["id"])) for r in missing_slugs],
                )

            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            raise
        finally:
            conn.close()
        self._ensure_private_permissions()

    def _workspace_group(self, workspace: Path, linked_workspaces: Iterable[Path] = ()) -> tuple[Path, ...]:
        base = workspace.resolve()
        auto_linked = self.linked_workspaces_for(base)
        out: list[Path] = [base]
        seen = {base}
        for p in (*linked_workspaces, *auto_linked):
            rp = Path(p).resolve()
            if rp not in seen:
                seen.add(rp)
                out.append(rp)
        return tuple(out)

    def workspace_in_group(
        self,
        record_ws_raw: str,
        workspace: Path,
        *,
        linked_workspaces: Iterable[Path] = (),
    ) -> bool:
        """严格校验某条记录所属工作区是否与当前主目录（或显式绑定的关联目录）同属一个规范化项目，拒绝嵌套独立项目越权。"""
        group = self._workspace_group(workspace, linked_workspaces)
        return _ws_authorized_in_group(record_ws_raw, group)

    # ------------------------------------------------------------------
    # 1. 跨端会话交互记录（支持多轮 parent_exchange_id 追问链路与快照）
    # ------------------------------------------------------------------
    def record(
        self,
        *,
        workspace: Path,
        kind: str,
        source_runtime: str,
        target_runtime: str,
        task: str,
        response: dict[str, Any],
        target_model: str = "",
        target_session_id: str = "",
        sandbox_mode: str = "read-only",
        dissatisfaction: str = "",
        summary: str = "",
        evidence: list[dict[str, Any]] | None = None,
        worktree_path: str = "",
        worktree_digest: str = "",
        status: str = "ok",
        parent_exchange_id: str = "",
        round_index: int = 1,
        resumed_from_session: str = "",
        snapshot: dict[str, Any] | None = None,
        task_slug: str = "",
        spec: dict[str, Any] | None = None,
        verify_report: dict[str, Any] | None = None,
        undo_bundle_path: str = "",
        auto_fix_used: int = 0,
    ) -> dict[str, Any]:
        ex_id = f"ex-{uuid.uuid4().hex[:12]}"
        ts = time.time()
        iso = _iso_now(ts)
        ws_resolved = workspace.resolve()
        ws_str = str(ws_resolved)
        proj_key = canonical_project_key(ws_resolved)
        resp_str = json.dumps(response, ensure_ascii=False)
        ev_str = json.dumps(evidence or [], ensure_ascii=False)
        snap_str = json.dumps(snapshot or {}, ensure_ascii=False)
        spec_str = json.dumps(spec or {}, ensure_ascii=False)
        ver_str = json.dumps(verify_report or {}, ensure_ascii=False)
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO exchanges (
                    id, created_at, created_iso, workspace, project_key, kind,
                    source_runtime, target_runtime, target_model, target_session_id,
                    sandbox_mode, task, dissatisfaction, summary,
                    response_json, evidence_json, worktree_path, worktree_digest, status,
                    parent_exchange_id, round_index, resumed_from_session, snapshot_json,
                    task_slug, spec_json, verify_json, undo_bundle_path, auto_fix_used, response_ascii_fold
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ex_id, ts, iso, ws_str, proj_key, kind,
                    source_runtime, target_runtime, target_model, target_session_id,
                    sandbox_mode, task, dissatisfaction, summary,
                    resp_str, ev_str,
                    worktree_path, worktree_digest, status,
                    parent_exchange_id, int(round_index), resumed_from_session, snap_str,
                    str(task_slug or ""), spec_str, ver_str, str(undo_bundle_path or ""), int(auto_fix_used),
                    ascii_fold_suffices(resp_str),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return {
            "id": ex_id,
            "created_at": ts,
            "created_iso": iso,
            "workspace": ws_str,
            "project_key": proj_key,
            "kind": kind,
            "source_runtime": source_runtime,
            "target_runtime": target_runtime,
            "target_model": target_model,
            "target_session_id": target_session_id,
            "sandbox_mode": sandbox_mode,
            "summary": summary,
            "worktree_path": worktree_path,
            "worktree_digest": worktree_digest,
            "status": status,
            "parent_exchange_id": parent_exchange_id,
            "round_index": int(round_index),
            "resumed_from_session": resumed_from_session,
            "snapshot": snapshot or {},
            "task_slug": str(task_slug or ""),
            "spec": spec or {},
            "verify_report": verify_report or {},
            "undo_bundle_path": str(undo_bundle_path or ""),
            "auto_fix_used": int(auto_fix_used),
        }

    def active_sandbox_paths(self) -> set[str]:
        """共享 worktrees 目录保护所有项目的活跃链头。"""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT project_key, worktree_path, status, workspace FROM exchanges INDEXED BY idx_delegation_path "
                f"WHERE {_DELEGATION_SQL} ORDER BY project_key, worktree_path, {_DELEGATION_ORDER}"
            )
            active_paths: set[str] = set()
            previous = None
            workspace_projects: dict[str, str] = {}
            seen_projects: set[str] = set()
            for row in rows:
                key = (row["project_key"], row["worktree_path"])
                if key != previous:
                    seen_projects.clear()
                    previous = key
                # 历史项目键可能失准。未授权的异项目行不能让 GC 把仍在用的沙箱视作已结单。
                raw_workspace = row["workspace"]
                if raw_workspace not in workspace_projects:
                    workspace_projects[raw_workspace] = _safe_project_key(raw_workspace) if raw_workspace else ""
                project = workspace_projects[raw_workspace]
                if project not in seen_projects:
                    seen_projects.add(project)
                    if row["status"] not in _CLOSED_DELEGATION_STATUSES:
                        active_paths.add(row["worktree_path"])
            return active_paths
        finally:
            conn.close()

    def update_exchange_status(
        self, exchange_id: str, status: str, *, undo_bundle_path: str = "",
        task_slug: str = "", project_key: str = "", expected_status: str | None = None,
    ) -> bool:
        conn = self._connect()
        try:
            cur = conn.execute(
                "UPDATE exchanges SET status = ?, undo_bundle_path = COALESCE(NULLIF(?, ''), undo_bundle_path) "
                "WHERE id = ? AND (? IS NULL OR status = ?)",
                (status, undo_bundle_path, exchange_id, expected_status, expected_status),
            )
            if not cur.rowcount:
                return False
            # 同步更新同一 task_slug 链路上的前序轮次状态，防止多轮迭代后前序节点残留在活跃列表
            if task_slug and project_key:
                conn.execute(
                    "UPDATE exchanges SET status = ? WHERE project_key = ? AND task_slug = ? "
                    f"AND {_DELEGATION_SQL} AND worktree_path = (SELECT worktree_path FROM exchanges WHERE id = ?) "
                    "AND status NOT IN ('applied', 'discarded', 'undone')",
                    (status, project_key, task_slug, exchange_id),
                )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        snap_raw = row["snapshot_json"] if "snapshot_json" in keys else "{}"
        spec_raw = row["spec_json"] if "spec_json" in keys else "{}"
        ver_raw = row["verify_json"] if "verify_json" in keys else "{}"
        try:
            snap_obj = json.loads(snap_raw or "{}")
        except ValueError:
            snap_obj = {}
        try:
            spec_obj = json.loads(spec_raw or "{}")
        except ValueError:
            spec_obj = {}
        try:
            ver_obj = json.loads(ver_raw or "{}")
        except ValueError:
            ver_obj = {}
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "created_iso": row["created_iso"],
            "workspace": row["workspace"],
            "project_key": row["project_key"] if "project_key" in keys else "",
            "kind": row["kind"],
            "source_runtime": row["source_runtime"],
            "target_runtime": row["target_runtime"],
            "target_model": row["target_model"],
            "target_session_id": row["target_session_id"],
            "sandbox_mode": row["sandbox_mode"],
            "task": row["task"],
            "dissatisfaction": row["dissatisfaction"],
            "summary": row["summary"],
            "response": json.loads(row["response_json"] or "{}"),
            "evidence": json.loads(row["evidence_json"] or "[]"),
            "worktree_path": row["worktree_path"],
            "worktree_digest": row["worktree_digest"],
            "status": row["status"],
            "parent_exchange_id": row["parent_exchange_id"] if "parent_exchange_id" in keys else "",
            "round_index": int(row["round_index"]) if "round_index" in keys else 1,
            "resumed_from_session": row["resumed_from_session"] if "resumed_from_session" in keys else "",
            "snapshot": snap_obj if isinstance(snap_obj, dict) else {},
            "task_slug": str(row["task_slug"]) if "task_slug" in keys else "",
            "spec": spec_obj if isinstance(spec_obj, dict) else {},
            "verify_report": ver_obj if isinstance(ver_obj, dict) else {},
            "undo_bundle_path": str(row["undo_bundle_path"]) if "undo_bundle_path" in keys else "",
            "auto_fix_used": int(row["auto_fix_used"]) if "auto_fix_used" in keys else 0,
        }

    def recent_for_workspace(
        self,
        workspace: Path,
        *,
        linked_workspaces: Iterable[Path] = (),
        limit: int = 5,
        kinds: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        group = self._workspace_group(workspace, linked_workspaces)
        pkeys = _group_project_keys(group, include_global=False)
        is_auth = _make_group_authorizer(group)
        placeholders = ",".join("?" for _ in pkeys)
        sql = f"SELECT * FROM exchanges WHERE project_key IN ({placeholders})"
        params: list[Any] = list(pkeys)
        if kinds:
            k_ph = ",".join("?" for _ in kinds)
            sql += f" AND kind IN ({k_ph})"
            params.extend(kinds)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(limit * 3, 20))
        conn = self._connect()
        out: list[dict[str, Any]] = []
        try:
            for r in conn.execute(sql, params):
                if is_auth(r["workspace"]):
                    out.append(self._row_to_dict(r))
                    if len(out) >= limit:
                        break
        finally:
            conn.close()
        return out

    def latest_replyable_exchange(
        self,
        workspace: Path,
        *,
        linked_workspaces: Iterable[Path] = (),
    ) -> dict[str, Any] | None:
        """定位当前项目组最新一条可续聊的交互记录（供 exchange_id='latest' 使用）。"""
        items = self.recent_for_workspace(
            workspace,
            linked_workspaces=linked_workspaces,
            limit=1,
            kinds=("audit", "optimize", "reply", "try_worktree", "delegate", "iterate", "elevate"),
        )
        return items[0] if items else None

    @staticmethod
    def _delegation_head_rows(
        conn: sqlite3.Connection,
        project_keys: list[str],
        is_authorized: Callable[[str], bool],
    ) -> Iterable[sqlite3.Row]:
        placeholders = ",".join("?" for _ in project_keys)
        rows = conn.execute(
            f"SELECT {_DELEGATION_COLUMNS} FROM exchanges INDEXED BY idx_delegation_time "
            f"WHERE {_DELEGATION_SQL} AND project_key IN ({placeholders}) ORDER BY {_DELEGATION_ORDER}",
            project_keys,
        )
        seen: set[tuple[str, str]] = set()
        for row in rows:
            key = (row["project_key"], row["worktree_path"])
            if key not in seen and row["workspace"] and is_authorized(row["workspace"]):
                seen.add(key)
                yield row

    def _load_delegation(self, conn: sqlite3.Connection, exchange_id: str, *, summary_only: bool = False) -> dict[str, Any]:
        if not summary_only:
            row = conn.execute("SELECT * FROM exchanges WHERE id = ?", (exchange_id,)).fetchone()
            return self._row_to_dict(row)
        # 状态、列表、冲突检查无需载入模型正文与证据，旧记录中的非法 JSON 也不应挡住列表。
        row = conn.execute(
            f"SELECT {_DELEGATION_COLUMNS}, kind, created_iso, target_runtime, summary, "
            "snapshot_json, spec_json, verify_json FROM exchanges WHERE id = ?", (exchange_id,),
        ).fetchone()
        result = dict(row)
        for column, key in (("snapshot_json", "snapshot"), ("spec_json", "spec"), ("verify_json", "verify_report")):
            try:
                value = json.loads(result.pop(column) or "{}")
            except ValueError:
                value = {}
            result[key] = value if isinstance(value, dict) else {}
        return result

    def active_delegation_summary(
        self, workspace: Path, *, linked_workspaces: Iterable[Path] = (), limit: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        """计数不受展示条数影响。子项目只计数时不读取任何模型正文。"""
        group = self._workspace_group(workspace, linked_workspaces)
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            count = 0
            recent = []
            for row in self._delegation_head_rows(conn, _group_project_keys(group), _make_group_authorizer(group)):
                if row["status"] not in _CLOSED_DELEGATION_STATUSES:
                    count += 1
                    if count <= limit:
                        recent.append(self._load_delegation(conn, row["id"], summary_only=True))
            return count, recent
        finally:
            conn.close()

    def list_delegation_heads(
        self,
        workspace: Path,
        *,
        linked_workspaces: Iterable[Path] = (),
        include_closed: bool = False,
        limit: int | None = 20,
        active_first: bool = False,
        offset: int = 0,
        summary_only: bool = False,
    ) -> list[dict[str, Any]]:
        """按项目及沙箱路径取链头。limit=None 遍历全部符合条件的工单。"""
        if offset < 0:
            raise ValueError("offset 不能为负数")
        if limit is not None and limit <= 0:
            return []
        stop = None if limit is None else offset + limit
        group = self._workspace_group(workspace, linked_workspaces)
        project_keys = _group_project_keys(group)
        is_authorized = _make_group_authorizer(group)
        conn = self._connect()
        try:
            # 工单筛选和内容读取共享同一快照，避免混入本次读取期间的新状态。
            conn.execute("BEGIN")
            selected: list[str] = []
            closed: list[str] = []
            for row in self._delegation_head_rows(conn, project_keys, is_authorized):
                if row["status"] in _CLOSED_DELEGATION_STATUSES:
                    if not include_closed:
                        continue
                    if active_first:
                        if stop is None or len(closed) < stop:
                            closed.append(row["id"])
                        continue
                selected.append(row["id"])
                if stop is not None and len(selected) == stop:
                    break
            selected.extend(closed if stop is None else closed[:stop - len(selected)])
            return [self._load_delegation(conn, eid, summary_only=summary_only) for eid in selected[offset:]]
        finally:
            conn.close()

    def resolve_delegation_head(
        self,
        workspace: Path,
        identifier: str = "latest",
        *,
        linked_workspaces: Iterable[Path] = (),
        target_state: str = "active",
    ) -> dict[str, Any]:
        """按名称、轮次 ID 或 latest 定位链头，活跃工单存在歧义时要求显式选择。"""
        ident = str(identifier or "latest").strip()
        latest = not ident or ident.lower() == "latest"
        applied = target_state == "applied"
        group = self._workspace_group(workspace, linked_workspaces)
        project_keys = _group_project_keys(group)
        is_authorized = _make_group_authorizer(group)

        def eligible(row: sqlite3.Row) -> bool:
            if applied:
                bundle = row["undo_bundle_path"]
                return row["status"] == "applied" and bool(bundle) and (Path(bundle) / "manifest.json").is_file()
            return row["status"] not in _CLOSED_DELEGATION_STATUSES

        conn = self._connect()
        try:
            conn.execute("BEGIN")
            if re.fullmatch(r"ex-[0-9a-f]{12}", ident):
                exact = conn.execute(
                    "SELECT project_key, workspace, worktree_path FROM exchanges "
                    f"WHERE id = ? AND {_DELEGATION_SQL}",
                    (ident,),
                ).fetchone()
                if (exact is None or exact["project_key"] not in project_keys
                        or not exact["workspace"] or not is_authorized(exact["workspace"])):
                    raise ValueError(f"未找到本项目组的工单：{ident}")
                rows = conn.execute(
                    "SELECT id, workspace, status, undo_bundle_path FROM exchanges INDEXED BY idx_delegation_path "
                    f"WHERE {_DELEGATION_SQL} AND project_key = ? AND worktree_path = ? ORDER BY {_DELEGATION_ORDER}",
                    (exact["project_key"], exact["worktree_path"]),
                )
                for row in rows:
                    if row["workspace"] and is_authorized(row["workspace"]):
                        if eligible(row):
                            return self._load_delegation(conn, row["id"])
                        break
                raise ValueError(f"该工单不可执行当前操作：{ident}")

            matches = []
            count = 0
            for row in self._delegation_head_rows(conn, project_keys, is_authorized):
                if (not latest and row["task_slug"].lower() != ident.lower()) or not eligible(row):
                    continue
                if latest and applied:
                    return self._load_delegation(conn, row["id"])
                count += 1
                if not latest and count > 1:
                    raise ValueError(f"存在同名工单 {ident!r}，请传入明确的 exchange_id")
                if count <= 8:
                    matches.append(row)

            if count == 1:
                return self._load_delegation(conn, matches[0]["id"])
            if count > 1:
                desc = "；".join(
                    f"{row['task_slug'] or row['id']}（ID={row['id']}, status={row['status']}, round={row['round_index']}）"
                    for row in matches
                )
                raise ValueError(
                    f"当前项目组同时存在 {count} 张活跃隔离施工单，为防止串单已拦截含糊 'latest'。"
                    f"请显式指定 task_slug 或 exchange_id：{desc}"
                )
            if not latest:
                raise ValueError(f"当前项目组没有可执行此操作的工单：{ident!r}")
            if applied:
                raise ValueError("当前项目组没有可供撤回（undo）的已合入工单")
            raise ValueError("当前项目组没有待处理的活跃隔离施工单（请先调用 peer_delegate）")
        finally:
            conn.close()

    def get(self, exchange_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM exchanges WHERE id = ?", (exchange_id,)).fetchone()
            return self._row_to_dict(row) if row else None
        finally:
            conn.close()

    def get_exchange_chain(self, exchange_id: str, *, max_depth: int = 12) -> list[dict[str, Any]]:
        """回溯至多 max_depth 条对话记录，按时间正序返回。"""
        chain: list[dict[str, Any]] = []
        seen: set[str] = set()
        cur_id = exchange_id
        conn = self._connect()
        try:
            while cur_id and cur_id not in seen and len(chain) < max_depth:
                seen.add(cur_id)
                row = conn.execute("SELECT * FROM exchanges WHERE id = ?", (cur_id,)).fetchone()
                if row is None:
                    break
                item = self._row_to_dict(row)
                chain.append(item)
                cur_id = str(item.get("parent_exchange_id") or "")
        finally:
            conn.close()
        chain.reverse()
        return chain

    def search(
        self,
        workspace: Path,
        query: str,
        *,
        linked_workspaces: Iterable[Path] = (),
        limit: int = 6,
        summary_only: bool = False,
    ) -> list[dict[str, Any]]:
        """按字面子串搜索。先复核工作区授权，再计数，避免命中被不相干的近期记录挤掉。"""
        needle = LiteralQuery(query)
        if not needle.text or limit <= 0:
            return []
        group = self._workspace_group(workspace, linked_workspaces)
        pkeys = _group_project_keys(group, include_global=False)
        is_auth = _make_group_authorizer(group)
        placeholders = ",".join("?" for _ in pkeys)
        columns = (
            "id, workspace, parent_exchange_id, round_index, created_iso, kind, source_runtime, "
            "target_runtime, summary, task, status, task_slug" if summary_only else "*"
        )
        # 5.1 记录及需要 Unicode 折叠的回复走保守路径，不重写已有记录。
        pattern = needle.response_pattern()
        response_match = "tl_response(response_json)"
        params: list[Any] = []
        if pattern is not None:
            response_match = ("CASE WHEN response_ascii_fold THEN response_json LIKE ? ESCAPE '!' "
                              "ELSE tl_response(response_json) END")
            params.append(pattern)
        # CASE 在首个命中处停止。仅在前几项不匹配时才读取大段回复。
        sql = (
            f"SELECT {columns}, CASE "
            "WHEN tl_contains(id) THEN 'id' "
            "WHEN tl_contains(task_slug) THEN 'task_slug' "
            "WHEN tl_contains(task) THEN 'task' "
            "WHEN tl_contains(summary) THEN 'summary' "
            "WHEN tl_contains(dissatisfaction) THEN 'dissatisfaction' "
            f"WHEN {response_match} THEN 'response' END AS matched_field "
            f"FROM exchanges WHERE project_key IN ({placeholders}) "
            "AND matched_field IS NOT NULL AND tl_authorized(workspace) "
            "ORDER BY created_at DESC, rowid ASC LIMIT ?"
        )
        hits: list[dict[str, Any]] = []
        conn = self._connect()
        try:
            conn.create_function("tl_contains", 1, needle.matches)
            conn.create_function("tl_response", 1, needle.matches_response)
            conn.create_function("tl_authorized", 1, is_auth)
            for row in conn.execute(sql, [*params, *pkeys, limit]):
                item = dict(row) if summary_only else self._row_to_dict(row)
                item["matched_field"] = row["matched_field"]
                hits.append(item)
        finally:
            conn.close()
        return hits

    # ------------------------------------------------------------------
    # 2. 项目置顶共识板（Project & Global Pinboard：支持 upsert 与 TTL）
    # ------------------------------------------------------------------
    def _pin_row_to_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        keys = set(r.keys())
        return {
            "id": r["id"],
            "created_at": r["created_at"],
            "created_iso": r["created_iso"],
            "workspace": r["workspace"],
            "scope": r["scope"] if "scope" in keys else "project",
            "slug": r["slug"] if "slug" in keys else _normalize_pin_slug(str(r["title"])),
            "category": r["category"],
            "title": r["title"],
            "content": r["content"],
            "author_runtime": r["author_runtime"],
            "active": bool(r["active"]),
            "updated_at": float(r["updated_at"]) if "updated_at" in keys else float(r["created_at"]),
            "expires_at": float(r["expires_at"]) if "expires_at" in keys else 0.0,
            "supersedes_id": str(r["supersedes_id"]) if "supersedes_id" in keys else "",
        }

    def add_pin(
        self,
        workspace: Path,
        *,
        title: str,
        content: str,
        author_runtime: str,
        category: str = "decision",
        scope: str = "project",
        key: str = "",
        ttl_hours: float = 0.0,
        supersedes_id: str = "",
    ) -> dict[str, Any]:
        cat = category if category in VALID_PIN_CATEGORIES else "decision"
        norm_scope = scope if scope in VALID_SCOPES else "project"
        pin_id = f"pin-{uuid.uuid4().hex[:10]}"
        ts = time.time()
        iso = _iso_now(ts)
        ws_resolved = workspace.resolve()
        ws_str = str(ws_resolved)
        proj_key = GLOBAL_PROJECT_KEY if norm_scope == "global" else canonical_project_key(ws_resolved)
        slug = _normalize_pin_slug(key or title)
        expires_at = (ts + float(ttl_hours) * 3600.0) if ttl_hours and ttl_hours > 0 else 0.0
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO project_pins (
                    id, created_at, created_iso, workspace, project_key, scope, slug,
                    category, title, content, author_runtime, active, updated_at, expires_at, supersedes_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    pin_id, ts, iso, ws_str, proj_key, norm_scope, slug,
                    cat, title.strip(), content.strip(), author_runtime, ts, expires_at, supersedes_id,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return {
            "id": pin_id,
            "created_at": ts,
            "created_iso": iso,
            "workspace": ws_str,
            "scope": norm_scope,
            "slug": slug,
            "category": cat,
            "title": title.strip(),
            "content": content.strip(),
            "author_runtime": author_runtime,
            "active": True,
            "updated_at": ts,
            "expires_at": expires_at,
            "supersedes_id": supersedes_id,
        }

    def upsert_pin(
        self,
        workspace: Path,
        *,
        title: str,
        content: str,
        author_runtime: str,
        category: str = "decision",
        scope: str = "project",
        key: str = "",
        ttl_hours: float = 0.0,
        linked_workspaces: Iterable[Path] = (),
    ) -> tuple[dict[str, Any], list[str]]:
        return self.upsert_pins([dict(
            workspace=workspace, title=title, content=content, author_runtime=author_runtime,
            category=category, scope=scope, key=key, ttl_hours=ttl_hours, linked_workspaces=linked_workspaces,
        )])[0]

    def upsert_pins(self, items: list[dict[str, Any]]) -> list[tuple[dict[str, Any], list[str]]]:
        """同一批次共享写事务，任意一项失败时恢复所有旧置顶和替代链。"""
        conn = self._connect()
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return [self._upsert_pin(conn, **item) for item in items]
        finally:
            conn.close()

    def _upsert_pin(
        self,
        conn: sqlite3.Connection,
        workspace: Path,
        *,
        title: str,
        content: str,
        author_runtime: str,
        category: str = "decision",
        scope: str = "project",
        key: str = "",
        ttl_hours: float = 0.0,
        linked_workspaces: Iterable[Path] = (),
    ) -> tuple[dict[str, Any], list[str]]:
        """按 (project_key/scope, slug) 幂等覆盖更新置顶记忆，自动归档同键旧记录并留存 supersedes_id 审计链。"""
        cat = category if category in VALID_PIN_CATEGORIES else "decision"
        norm_scope = scope if scope in VALID_SCOPES else "project"
        slug = _normalize_pin_slug(key or title)
        ws_resolved = workspace.resolve()
        ws_str = str(ws_resolved)
        proj_key = GLOBAL_PROJECT_KEY if norm_scope == "global" else canonical_project_key(ws_resolved)
        group = self._workspace_group(ws_resolved, linked_workspaces)
        pkeys = [GLOBAL_PROJECT_KEY] if norm_scope == "global" else _group_project_keys(group, include_global=False)
        is_auth = _make_group_authorizer(group)

        ts = time.time()
        iso = _iso_now(ts)
        pin_id = f"pin-{uuid.uuid4().hex[:10]}"
        expires_at = (ts + float(ttl_hours) * 3600.0) if ttl_hours and ttl_hours > 0 else 0.0
        replaced_ids: list[str] = []

        ph = ",".join("?" for _ in pkeys)
        existing = conn.execute(
            f"SELECT id, workspace, scope FROM project_pins WHERE active = 1 AND slug = ? AND project_key IN ({ph}) ORDER BY created_at DESC",
            (slug, *pkeys),
        ).fetchall()
        for r in existing:
            if norm_scope == "global" or is_auth(str(r["workspace"])):
                replaced_ids.append(str(r["id"]))
        if replaced_ids:
            rph = ",".join("?" for _ in replaced_ids)
            conn.execute(f"UPDATE project_pins SET active = 0, updated_at = ? WHERE id IN ({rph})", (ts, *replaced_ids))
        supersedes = replaced_ids[0] if replaced_ids else ""
        conn.execute(
            """
            INSERT INTO project_pins (
                id, created_at, created_iso, workspace, project_key, scope, slug,
                category, title, content, author_runtime, active, updated_at, expires_at, supersedes_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (
                pin_id, ts, iso, ws_str, proj_key, norm_scope, slug,
                cat, title.strip(), content.strip(), author_runtime, ts, expires_at, supersedes,
            ),
        )
        created = {
            "id": pin_id,
            "created_at": ts,
            "created_iso": iso,
            "workspace": ws_str,
            "scope": norm_scope,
            "slug": slug,
            "category": cat,
            "title": title.strip(),
            "content": content.strip(),
            "author_runtime": author_runtime,
            "active": True,
            "updated_at": ts,
            "expires_at": expires_at,
            "supersedes_id": supersedes,
        }
        return created, replaced_ids

    def list_pins(
        self,
        workspace: Path,
        *,
        linked_workspaces: Iterable[Path] = (),
        include_inactive: bool = False,
        scope: str = "all",
        limit: int = 30,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        """利用 project_key 索引毫秒级过滤活跃共识（自动排除已过 TTL 条目），按 constraint > decision > milestone > note 排序。"""
        needle = LiteralQuery(query) if query is not None else None
        if limit <= 0 or (needle and not needle.text):
            return []
        group = self._workspace_group(workspace, linked_workspaces)
        include_global = scope in ("all", "global")
        if scope == "global":
            pkeys = [GLOBAL_PROJECT_KEY]
        else:
            pkeys = _group_project_keys(group, include_global=include_global)
        is_auth = _make_group_authorizer(group)
        now = time.time()
        ph = ",".join("?" for _ in pkeys)

        where_parts = [f"project_key IN ({ph})"]
        params: list[Any] = list(pkeys)
        if not include_inactive:
            where_parts.append("active = 1")
            where_parts.append("(expires_at = 0 OR expires_at > ?)")
            params.append(now)

        if needle:
            where_parts.append("(tl_contains(title) OR tl_contains(content) OR tl_contains(slug))")

        sql = (
            f"SELECT * FROM project_pins WHERE {' AND '.join(where_parts)} "
            "ORDER BY CASE category "
            "  WHEN 'constraint' THEN 0 "
            "  WHEN 'decision' THEN 1 "
            "  WHEN 'milestone' THEN 2 "
            "  ELSE 3 END ASC, "
            "CASE scope WHEN 'project' THEN 0 ELSE 1 END ASC, "
            "created_at DESC, id DESC"
        )
        conn = self._connect()
        out: list[dict[str, Any]] = []
        try:
            if needle:
                conn.create_function("tl_contains", 1, needle.matches)
            for r in conn.execute(sql, params):
                row_scope = r["scope"] if "scope" in r.keys() else "project"
                if row_scope == "global" or is_auth(r["workspace"]):
                    out.append(self._pin_row_to_dict(r))
                    if len(out) >= limit:
                        break
        finally:
            conn.close()
        return out

    def count_active_pins(
        self,
        workspace: Path,
        *,
        linked_workspaces: Iterable[Path] = (),
        scope: str = "all",
    ) -> int:
        group = self._workspace_group(workspace, linked_workspaces)
        include_global = scope in ("all", "global")
        pkeys = [GLOBAL_PROJECT_KEY] if scope == "global" else _group_project_keys(group, include_global=include_global)
        is_auth = _make_group_authorizer(group)
        now = time.time()
        ph = ",".join("?" for _ in pkeys)
        conn = self._connect()
        count = 0
        try:
            for r in conn.execute(
                f"SELECT workspace, scope FROM project_pins WHERE active = 1 AND (expires_at = 0 OR expires_at > ?) AND project_key IN ({ph})",
                (now, *pkeys),
            ):
                if r["scope"] == "global" or is_auth(r["workspace"]):
                    count += 1
        finally:
            conn.close()
        return count

    def remove_pin(
        self,
        pin_id: str,
        *,
        workspace: Path | None = None,
        linked_workspaces: Iterable[Path] = (),
    ) -> bool:
        conn = self._connect()
        try:
            row = conn.execute("SELECT workspace, active, scope FROM project_pins WHERE id = ?", (pin_id,)).fetchone()
            if row is None or not int(row["active"]):
                return False
            if workspace is not None and row["scope"] != "global":
                group = self._workspace_group(workspace, linked_workspaces)
                if not _ws_authorized_in_group(row["workspace"], group):
                    raise ValueError(f"拒绝跨项目移除置顶记录：{pin_id} 不属于当前工作区或关联项目组")
            cur = conn.execute("UPDATE project_pins SET active = 0, updated_at = ? WHERE id = ? AND active = 1", (time.time(), pin_id))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 3. 定向/广播跨端交接信箱（支持 project & global 作用域与独立已读）
    # ------------------------------------------------------------------
    def post_message(
        self,
        workspace: Path,
        *,
        from_runtime: str,
        to_runtime: str,
        body: str,
        subject: str = "",
        related_exchange_id: str = "",
        scope: str = "project",
    ) -> dict[str, Any]:
        norm_scope = scope if scope in VALID_SCOPES else "project"
        msg_id = f"msg-{uuid.uuid4().hex[:10]}"
        ts = time.time()
        iso = _iso_now(ts)
        ws_resolved = workspace.resolve()
        ws_str = str(ws_resolved)
        proj_key = GLOBAL_PROJECT_KEY if norm_scope == "global" else canonical_project_key(ws_resolved)
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO inbox_messages (
                    id, created_at, created_iso, workspace, project_key, scope,
                    from_runtime, to_runtime, subject, body, related_exchange_id, read_by_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]')
                """,
                (
                    msg_id, ts, iso, ws_str, proj_key, norm_scope,
                    from_runtime, to_runtime, subject.strip(), body.strip(), related_exchange_id.strip(),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return {
            "id": msg_id,
            "created_at": ts,
            "created_iso": iso,
            "workspace": ws_str,
            "scope": norm_scope,
            "from_runtime": from_runtime,
            "to_runtime": to_runtime,
            "subject": subject.strip(),
            "body": body.strip(),
            "related_exchange_id": related_exchange_id.strip(),
            "read_by": [],
        }

    def inbox_for_runtime(
        self,
        workspace: Path,
        runtime: str,
        *,
        linked_workspaces: Iterable[Path] = (),
        unread_only: bool = True,
        mark_read: bool = False,
        include_global: bool = True,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        group = self._workspace_group(workspace, linked_workspaces)
        pkeys = _group_project_keys(group, include_global=include_global)
        is_auth = _make_group_authorizer(group)
        ph = ",".join("?" for _ in pkeys)
        conn = self._connect()
        out: list[dict[str, Any]] = []
        updates: list[tuple[str, str]] = []
        try:
            if mark_read:
                # 读和写必须在同一事务中，避免同时签收广播时覆盖另一端的已读列表。
                conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"SELECT * FROM inbox_messages WHERE project_key IN ({ph}) ORDER BY created_at DESC",
                pkeys,
            )
            for r in cur:
                target = str(r["to_runtime"])
                sender = str(r["from_runtime"])
                if target == "*":
                    if sender == runtime:
                        continue
                elif target != runtime:
                    continue
                row_scope = r["scope"] if "scope" in r.keys() else "project"
                if row_scope != "global" and not is_auth(r["workspace"]):
                    continue
                try:
                    read_by = list(json.loads(r["read_by_json"] or "[]"))
                except ValueError:
                    read_by = []
                is_unread = runtime not in read_by
                if unread_only and not is_unread:
                    continue
                if mark_read and is_unread:
                    read_by.append(runtime)
                    updates.append((json.dumps(read_by, ensure_ascii=False), r["id"]))
                out.append({
                    "id": r["id"],
                    "created_at": r["created_at"],
                    "created_iso": r["created_iso"],
                    "workspace": r["workspace"],
                    "scope": row_scope,
                    "from_runtime": sender,
                    "to_runtime": target,
                    "subject": r["subject"],
                    "body": r["body"],
                    "related_exchange_id": r["related_exchange_id"],
                    "unread": is_unread,
                    "read_by": read_by,
                })
                if len(out) >= limit:
                    break
            if updates:
                conn.executemany("UPDATE inbox_messages SET read_by_json = ? WHERE id = ?", updates)
                conn.commit()
        finally:
            conn.close()
        return out

    def unread_inbox_pulse(
        self,
        workspace: Path,
        runtime: str,
        *,
        linked_workspaces: Iterable[Path] = (),
    ) -> dict[str, Any]:
        """亚毫秒级未读消息脉冲探测（供工具响应头零开销主动提醒）。"""
        msgs = self.inbox_for_runtime(
            workspace,
            runtime,
            linked_workspaces=linked_workspaces,
            unread_only=True,
            mark_read=False,
            include_global=True,
            limit=5,
        )
        running_jobs = self.count_jobs(workspace, linked_workspaces=linked_workspaces, statuses=("queued", "running"))
        if not msgs and running_jobs == 0:
            return {}
        senders = sorted({m["from_runtime"] for m in msgs})
        pulse: dict[str, Any] = {}
        if msgs:
            pulse["unread_count"] = len(msgs)
            pulse["from_runtimes"] = senders
            pulse["latest_subject"] = msgs[0]["subject"] or msgs[0]["body"][:60]
            pulse["hint"] = f"有 {len(msgs)} 条来自 {', '.join(senders)} 的未读交接消息，调用 peer_sync_context 查收。"
        if running_jobs:
            pulse["running_jobs"] = running_jobs
        return pulse

    # ------------------------------------------------------------------
    # 4. 关联工作区目录组绑定 + 项目短别名注册表
    # ------------------------------------------------------------------
    def link_workspaces(self, primary: Path, peers: Iterable[Path], *, note: str = "") -> list[str]:
        base = str(primary.resolve())
        ts = time.time()
        conn = self._connect()
        try:
            for peer in peers:
                other = str(Path(peer).resolve())
                if other == base:
                    continue
                a, b = sorted((base, other))
                conn.execute(
                    "INSERT OR REPLACE INTO workspace_links (ws_a, ws_b, created_at, note) VALUES (?, ?, ?, ?)",
                    (a, b, ts, note.strip()),
                )
            conn.commit()
        finally:
            conn.close()
        return [str(p) for p in self.linked_workspaces_for(primary)]

    def unlink_workspaces(self, primary: Path, peers: Iterable[Path] | None = None) -> int:
        base = str(primary.resolve())
        conn = self._connect()
        removed = 0
        try:
            if peers:
                for peer in peers:
                    other = str(Path(peer).resolve())
                    a, b = sorted((base, other))
                    cur = conn.execute("DELETE FROM workspace_links WHERE ws_a = ? AND ws_b = ?", (a, b))
                    removed += cur.rowcount
            else:
                cur = conn.execute("DELETE FROM workspace_links WHERE ws_a = ? OR ws_b = ?", (base, base))
                removed += cur.rowcount
            conn.commit()
        finally:
            conn.close()
        return removed

    def linked_workspaces_for(self, workspace: Path) -> list[Path]:
        """按无向图连通分量解析与当前目录（或其父项目目录）绑定的全部关联目录。"""
        ws = workspace.resolve()
        conn = self._connect()
        adj: dict[str, set[str]] = {}
        try:
            rows = conn.execute("SELECT ws_a, ws_b FROM workspace_links").fetchall()
            for r in rows:
                a, b = str(r["ws_a"]), str(r["ws_b"])
                adj.setdefault(a, set()).add(b)
                adj.setdefault(b, set()).add(a)
        finally:
            conn.close()

        if not adj:
            return []

        seeds: list[str] = []
        for node in adj:
            try:
                np = Path(node).resolve()
            except OSError:
                continue
            if _same_canonical_project(np, ws):
                seeds.append(node)
        if not seeds:
            return []

        visited = set(seeds)
        queue: deque[str] = deque(seeds)
        while queue:
            cur = queue.popleft()
            for nxt in adj.get(cur, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)

        out: list[Path] = []
        for item in sorted(visited):
            p = Path(item)
            if p != ws and p.is_dir():
                out.append(p)
        return out

    def set_alias(self, alias: str, workspace: Path, *, note: str = "") -> dict[str, Any]:
        norm = str(alias or "").strip().lower()
        if not SAFE_ALIAS_RE.fullmatch(norm):
            raise ValueError(f"项目别名不合法（仅允许字母数字及 ._-，1~48 字符）：{alias!r}")
        ws_str = str(workspace.resolve())
        ts = time.time()
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO project_aliases (alias, workspace, note, updated_at) VALUES (?, ?, ?, ?)",
                (norm, ws_str, note.strip(), ts),
            )
            conn.commit()
        finally:
            conn.close()
        return {"alias": norm, "workspace": ws_str, "note": note.strip(), "updated_iso": _iso_now(ts)}

    def remove_alias(self, alias: str) -> bool:
        norm = str(alias or "").strip().lower()
        conn = self._connect()
        try:
            cur = conn.execute("DELETE FROM project_aliases WHERE alias = ?", (norm,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def get_alias(self, alias: str) -> str | None:
        norm = str(alias or "").strip().lower()
        if not norm:
            return None
        conn = self._connect()
        try:
            row = conn.execute("SELECT workspace FROM project_aliases WHERE alias = ?", (norm,)).fetchone()
            return str(row["workspace"]) if row else None
        finally:
            conn.close()

    def list_aliases(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT alias, workspace, note, updated_at FROM project_aliases ORDER BY alias ASC").fetchall()
            return [
                {
                    "alias": str(r["alias"]),
                    "workspace": str(r["workspace"]),
                    "note": str(r["note"]),
                    "updated_iso": _iso_now(float(r["updated_at"])),
                }
                for r in rows
            ]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 5. 非阻塞后台异步任务表（async_jobs）
    # ------------------------------------------------------------------
    def create_job(
        self,
        *,
        workspace: Path,
        kind: str,
        source_runtime: str,
        target_runtime: str,
        task: str,
        task_slug: str = "",
        status: str = "running",
        stage: str = "queued",
        worker_pid: int = 0,
        run_log_path: str = "",
    ) -> dict[str, Any]:
        job_id = f"job-{uuid.uuid4().hex[:10]}"
        ts = time.time()
        iso = _iso_now(ts)
        ws_resolved = workspace.resolve()
        ws_str = str(ws_resolved)
        proj_key = canonical_project_key(ws_resolved)
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO async_jobs (
                    id, created_at, updated_at, created_iso, workspace, project_key,
                    kind, source_runtime, target_runtime, status, task,
                    worker_pid, stage, task_slug, run_log_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id, ts, ts, iso, ws_str, proj_key, kind, source_runtime, target_runtime,
                    status, task, int(worker_pid), stage, task_slug, run_log_path,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return {
            "job_id": job_id,
            "created_at": ts,
            "updated_at": ts,
            "created_iso": iso,
            "workspace": ws_str,
            "project_key": proj_key,
            "kind": kind,
            "source_runtime": source_runtime,
            "target_runtime": target_runtime,
            "status": status,
            "task": task,
            "worker_pid": int(worker_pid),
            "stage": stage,
            "task_slug": task_slug,
            "run_log_path": run_log_path,
        }

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        result_exchange_id: str | None = None,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        duration_ms: int | None = None,
        worker_pid: int | None = None,
        stage: str | None = None,
        run_log_path: str | None = None,
    ) -> None:
        ts = time.time()
        sets = ["updated_at = ?"]
        vals: list[Any] = [ts]
        if status is not None:
            sets.append("status = ?")
            vals.append(status)
        if result_exchange_id is not None:
            sets.append("result_exchange_id = ?")
            vals.append(result_exchange_id)
        if result is not None:
            sets.append("result_json = ?")
            vals.append(json.dumps(result, ensure_ascii=False))
        if error is not None:
            sets.append("error_json = ?")
            vals.append(json.dumps(error, ensure_ascii=False))
        if duration_ms is not None:
            sets.append("duration_ms = ?")
            vals.append(int(duration_ms))
        if worker_pid is not None:
            sets.append("worker_pid = ?")
            vals.append(int(worker_pid))
        if stage is not None:
            sets.append("stage = ?")
            vals.append(stage)
        if run_log_path is not None:
            sets.append("run_log_path = ?")
            vals.append(run_log_path)
        vals.append(job_id)
        conn = self._connect()
        try:
            # 慢到达的父进程 spawn 通知不能覆盖 worker 已写入的进度或终态。
            guard = "status = 'queued'" if stage == "spawned" else "status IN ('queued','running')"
            conn.execute(f"UPDATE async_jobs SET {', '.join(sets)} WHERE id = ? AND {guard}", vals)
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _worker_alive(pid: int, job_id: str, stage: str) -> bool:
        if pid <= 0 or (pid == os.getpid() and stage == "in_process"):
            return True
        try:
            os.kill(pid, 0)
            if stage == "in_process":
                return True
            # worker 由 start_new_session 启动。另一个会话首进程也可能复用 PID，
            # 仅核对本任务的命令行后缀，不读取环境或记录进程参数。
            if os.getsid(pid) != pid:
                return False
            if pid == os.getpid():
                return True
            check = subprocess.run(
                ["/bin/ps", "-ww", "-p", str(pid), "-o", "state=,command="],
                capture_output=True, timeout=0.5, check=False,
            )
            cmd = check.stdout.strip()
            if check.returncode != 0 or not cmd:
                return True  # 平台不允许查看时，不能据此判定失效
            return (not cmd.startswith(b"Z") and b"threadline.worker --spec " in cmd
                    and cmd.endswith(os.fsencode(f"/{job_id}.spec.json")))
        except ProcessLookupError:
            return False
        except (OSError, subprocess.SubprocessError):
            return True

    def _reconcile_job_row_if_dead(self, job_dict: dict[str, Any]) -> dict[str, Any]:
        if job_dict["status"] not in ("queued", "running"):
            return job_dict
        pid = int(job_dict["worker_pid"])
        job_id = job_dict["job_id"]
        if self._worker_alive(pid, job_id, job_dict["stage"]):
            return job_dict
        err = {"code": "worker_terminated", "message": f"后台独立工作进程（pid={pid}）已退出，任务未完成"}
        conn = self._connect()
        try:
            # 快照读取到进程消失之间，worker 可能已经正常提交成功。
            cur = conn.execute(
                "UPDATE async_jobs SET status='failed', stage='terminated', updated_at=?, error_json=? "
                "WHERE id=? AND worker_pid=? AND status IN ('queued','running')",
                (time.time(), json.dumps(err, ensure_ascii=False), job_id, pid),
            )
            conn.commit()
            if not cur.rowcount:
                return self.get_job(job_id) or job_dict
        finally:
            conn.close()
        return dict(job_dict, status="failed", error=err, stage="terminated")

    def _job_row_to_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        keys = set(r.keys())
        raw = {
            "job_id": r["id"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "created_iso": r["created_iso"],
            "workspace": r["workspace"],
            "kind": r["kind"],
            "source_runtime": r["source_runtime"],
            "target_runtime": r["target_runtime"],
            "status": r["status"],
            "task": r["task"],
            "result_exchange_id": r["result_exchange_id"],
            "result": json.loads(r["result_json"] or "{}"),
            "error": json.loads(r["error_json"] or "{}"),
            "duration_ms": int(r["duration_ms"] or 0),
            "worker_pid": int(r["worker_pid"] or 0) if "worker_pid" in keys else 0,
            "stage": str(r["stage"] or "") if "stage" in keys else "",
            "task_slug": str(r["task_slug"] or "") if "task_slug" in keys else "",
            "run_log_path": str(r["run_log_path"] or "") if "run_log_path" in keys else "",
        }
        return self._reconcile_job_row_if_dead(raw)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            r = conn.execute("SELECT * FROM async_jobs WHERE id = ?", (job_id,)).fetchone()
            return self._job_row_to_dict(r) if r else None
        finally:
            conn.close()

    def list_jobs(
        self,
        workspace: Path,
        *,
        linked_workspaces: Iterable[Path] = (),
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        group = self._workspace_group(workspace, linked_workspaces)
        pkeys = _group_project_keys(group, include_global=False)
        is_auth = _make_group_authorizer(group)
        ph = ",".join("?" for _ in pkeys)
        conn = self._connect()
        out: list[dict[str, Any]] = []
        try:
            for r in conn.execute(
                f"SELECT * FROM async_jobs WHERE project_key IN ({ph}) ORDER BY created_at DESC LIMIT ?",
                (*pkeys, max(limit * 3, 20)),
            ):
                if is_auth(r["workspace"]):
                    out.append(self._job_row_to_dict(r))
                    if len(out) >= limit:
                        break
        finally:
            conn.close()
        return out

    def count_jobs(
        self,
        workspace: Path,
        *,
        linked_workspaces: Iterable[Path] = (),
        statuses: tuple[str, ...] = ("queued", "running"),
    ) -> int:
        group = self._workspace_group(workspace, linked_workspaces)
        pkeys = _group_project_keys(group, include_global=False)
        is_auth = _make_group_authorizer(group)
        ph = ",".join("?" for _ in pkeys)
        sph = ",".join("?" for _ in statuses)
        conn = self._connect()
        cnt = 0
        try:
            for r in conn.execute(
                f"SELECT id, workspace, status, worker_pid, stage FROM async_jobs WHERE project_key IN ({ph}) AND status IN ({sph})",
                (*pkeys, *statuses),
            ):
                if is_auth(r["workspace"]):
                    pid = int(r["worker_pid"] or 0) if "worker_pid" in r.keys() else 0
                    if r["status"] in ("queued", "running") and not self._worker_alive(pid, r["id"], r["stage"]):
                        continue
                    cnt += 1
        finally:
            conn.close()
        return cnt

    def compact_and_checkpoint(self, *, max_finished_jobs: int = 50) -> dict[str, int]:
        """淘汰超额历史后台任务记录并执行 WAL TRUNCATE 检查点，防止 -wal 账本文件持续膨胀。"""
        conn = self._connect()
        pruned_jobs = 0
        try:
            # GC 不能占用前台的 5 秒写锁预算。读者持有快照时留待下次截断。
            conn.execute("PRAGMA busy_timeout=0")
            cur = conn.execute(
                "DELETE FROM async_jobs WHERE id IN (SELECT id FROM async_jobs "
                "WHERE status IN ('completed', 'failed') ORDER BY updated_at DESC LIMIT -1 OFFSET ?)",
                (max(0, max_finished_jobs),),
            )
            conn.commit()
            pruned_jobs = cur.rowcount
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.OperationalError as exc:
            if not any(word in str(exc).lower() for word in ("locked", "busy")):
                raise
        finally:
            conn.close()
        return {"pruned_jobs": pruned_jobs}
