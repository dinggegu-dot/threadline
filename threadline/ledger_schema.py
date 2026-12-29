"""本地 SQLite 结构与兼容升级。向后兼容 5.1 及更早的未编号账本。"""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3
import time

from .config import canonical_project_key


# 使用 SQLite user_version 标记已经完整提交的结构。新增列、索引或回填步骤时递增。
SCHEMA_REVISION = 1
GLOBAL_PROJECT_KEY = "__global__"
BUSY_SECONDS = 5

# 部分索引与查询使用同一条件，工单元数据查询无需读取大段模型响应。
DELEGATION_SQL = "kind IN ('delegate', 'iterate', 'try_worktree', 'elevate') AND worktree_path != ''"
DELEGATION_ORDER = "created_at DESC, round_index DESC, id DESC"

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


def normalize_pin_slug(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(raw or "").strip().casefold())
    return cleaned[:160]


def safe_project_key(raw_ws: str, scope: str = "project") -> str:
    if scope == "global":
        return GLOBAL_PROJECT_KEY
    try:
        return canonical_project_key(Path(raw_ws))
    except (OSError, ValueError, RuntimeError):
        return str(raw_ws)


def _enable_wal(conn: sqlite3.Connection) -> None:
    # 从普通日志切换为 WAL 需要独占锁，多个首次连接之间的锁升级可能直接失败。
    deadline = time.monotonic() + BUSY_SECONDS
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


def _migrate_table(conn: sqlite3.Connection, table: str, migrations: tuple[tuple[str, str], ...]) -> None:
    existing_cols = {
        str(r["name"])
        for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    for col_name, col_def in migrations:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")


def _create_indexes(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exchanges_proj_time ON exchanges(project_key, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_exchanges_proj_slug ON exchanges(project_key, task_slug, created_at DESC)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_delegation_time ON exchanges("
        f"project_key, {DELEGATION_ORDER}, worktree_path, workspace, status, task_slug, undo_bundle_path)"
        f" WHERE {DELEGATION_SQL}"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_delegation_path ON exchanges("
        f"project_key, worktree_path, {DELEGATION_ORDER}, workspace, status, undo_bundle_path)"
        f" WHERE {DELEGATION_SQL}"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pins_proj_active ON project_pins(project_key, active, created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pins_proj_slug ON project_pins(project_key, slug, active)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inbox_proj_time ON inbox_messages(project_key, created_at DESC)")


def _backfill(conn: sqlite3.Connection) -> None:
    # 无损回填既有 v2/v3 记录的 project_key 与 slug
    for tbl in ("exchanges", "project_pins", "inbox_messages"):
        missing = conn.execute(f"SELECT id, workspace FROM {tbl} WHERE project_key = ''").fetchall()
        if missing:
            updates = [(safe_project_key(str(r["workspace"])), str(r["id"])) for r in missing]
            conn.executemany(f"UPDATE {tbl} SET project_key = ? WHERE id = ?", updates)
    missing_slugs = conn.execute("SELECT id, title FROM project_pins WHERE slug = ''").fetchall()
    if missing_slugs:
        conn.executemany(
            "UPDATE project_pins SET slug = ? WHERE id = ?",
            [(normalize_pin_slug(str(r["title"])), str(r["id"])) for r in missing_slugs],
        )


def _needs_upgrade(conn: sqlite3.Connection) -> bool:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_REVISION:
        raise sqlite3.DatabaseError("账本来自更高版本的 Threadline，请用对应版本打开")
    return version < SCHEMA_REVISION


def initialize_schema(conn: sqlite3.Connection) -> None:
    """只在升级时占用写锁。升级失败将结构、回填和版本号一起回滚。"""
    _enable_wal(conn)
    if not _needs_upgrade(conn):
        return

    # 从 5.1 升级保留旧 ledger_fts 表。查询使用字面子串，无需再复制整段回复。
    with conn:
        conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_SQL)
        if not _needs_upgrade(conn):  # 等锁期间，其他宿主可能已经完成了升级。
            return
        _migrate_table(conn, "exchanges", _EXCHANGE_MIGRATIONS)
        _migrate_table(conn, "project_pins", _PIN_MIGRATIONS)
        _migrate_table(conn, "inbox_messages", _INBOX_MIGRATIONS)
        _migrate_table(conn, "async_jobs", _JOB_MIGRATIONS)
        _create_indexes(conn)
        _backfill(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_REVISION}")
