"""SQLite schema, connection management, and canonical repo-key helpers."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import platform
import re
import socket
import sqlite3
import subprocess
from typing import Iterator

SCHEMA_VERSION = 1

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS machines (
    machine_id TEXT PRIMARY KEY,
    hostname TEXT NOT NULL,
    os_info TEXT,
    first_seen TEXT NOT NULL,
    last_sync_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingested_files (
    machine_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    ingested_at TEXT NOT NULL,
    PRIMARY KEY (machine_id, file_path)
);

CREATE TABLE IF NOT EXISTS repos (
    repo_key TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    remote_url TEXT,
    primary_language TEXT
);

CREATE TABLE IF NOT EXISTS repo_checkouts (
    machine_id TEXT NOT NULL,
    root_path TEXT NOT NULL,
    repo_key TEXT NOT NULL,
    last_scanned_commit TEXT,
    last_scanned_at TEXT,
    PRIMARY KEY (machine_id, root_path)
);

CREATE TABLE IF NOT EXISTS sessions (
    machine_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    repo_key TEXT,
    project_path TEXT,
    git_branch TEXT,
    claude_version TEXT,
    started_at TEXT,
    ended_at TEXT,
    duration_s REAL DEFAULT 0,
    user_turns INTEGER DEFAULT 0,
    assistant_turns INTEGER DEFAULT 0,
    subagent_count INTEGER DEFAULT 0,
    compaction_count INTEGER DEFAULT 0,
    is_subagent INTEGER DEFAULT 0,
    parent_session_id TEXT,
    agent_id TEXT,
    attribution_plugin TEXT,
    attribution_skill TEXT,
    PRIMARY KEY (machine_id, session_id)
);

CREATE TABLE IF NOT EXISTS api_calls (
    machine_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    timestamp TEXT,
    model TEXT,
    effort TEXT,
    is_subagent INTEGER DEFAULT 0,
    agent_id TEXT,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    thinking_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_creation_tokens INTEGER DEFAULT 0,
    cache_5m_tokens INTEGER DEFAULT 0,
    cache_1h_tokens INTEGER DEFAULT 0,
    stop_reason TEXT,
    claude_version TEXT,
    attribution_plugin TEXT,
    attribution_skill TEXT,
    PRIMARY KEY (machine_id, session_id, request_id)
);

CREATE TABLE IF NOT EXISTS tool_events (
    machine_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    tool_use_id TEXT NOT NULL,
    timestamp TEXT,
    tool_name TEXT NOT NULL,
    is_subagent INTEGER DEFAULT 0,
    agent_id TEXT,
    is_error INTEGER DEFAULT 0,
    target_path TEXT,
    file_category TEXT,
    lines_total INTEGER DEFAULT 0,
    prod_lines INTEGER DEFAULT 0,
    test_lines INTEGER DEFAULT 0,
    doc_lines INTEGER DEFAULT 0,
    config_lines INTEGER DEFAULT 0,
    temp_lines INTEGER DEFAULT 0,
    comment_blank_lines INTEGER DEFAULT 0,
    is_temp_script INTEGER DEFAULT 0,
    temp_reason TEXT,
    PRIMARY KEY (machine_id, session_id, tool_use_id)
);

CREATE TABLE IF NOT EXISTS written_lines (
    machine_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    tool_use_id TEXT NOT NULL,
    line_index INTEGER NOT NULL,
    timestamp TEXT,
    repo_key TEXT,
    rel_path TEXT,
    file_category TEXT NOT NULL,
    line_hash TEXT NOT NULL,
    is_temp INTEGER DEFAULT 0,
    survived_head INTEGER,
    PRIMARY KEY (machine_id, session_id, tool_use_id, line_index)
);

CREATE TABLE IF NOT EXISTS git_commits (
    repo_key TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    author_name TEXT,
    author_email TEXT,
    subject TEXT,
    is_claude_assisted INTEGER DEFAULT 0,
    prod_added INTEGER DEFAULT 0,
    prod_deleted INTEGER DEFAULT 0,
    test_added INTEGER DEFAULT 0,
    test_deleted INTEGER DEFAULT 0,
    doc_added INTEGER DEFAULT 0,
    doc_deleted INTEGER DEFAULT 0,
    other_added INTEGER DEFAULT 0,
    other_deleted INTEGER DEFAULT 0,
    total_added INTEGER DEFAULT 0,
    total_deleted INTEGER DEFAULT 0,
    PRIMARY KEY (repo_key, commit_sha)
);

CREATE TABLE IF NOT EXISTS git_churn (
    repo_key TEXT NOT NULL,
    measured_at TEXT NOT NULL,
    horizon_days INTEGER NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    prod_lines_added INTEGER DEFAULT 0,
    prod_lines_churned INTEGER DEFAULT 0,
    churn_rate REAL DEFAULT 0,
    survival_rate REAL DEFAULT 1.0,
    PRIMARY KEY (repo_key, horizon_days, window_end)
);

CREATE TABLE IF NOT EXISTS rate_limit_samples (
    machine_id TEXT NOT NULL,
    sampled_at TEXT NOT NULL,
    session_id TEXT,
    cwd TEXT,
    repo_key TEXT,
    model TEXT,
    context_used_pct REAL,
    five_hour_pct REAL,
    five_hour_resets_at INTEGER,
    seven_day_pct REAL,
    seven_day_resets_at INTEGER,
    PRIMARY KEY (machine_id, sampled_at)
);

CREATE TABLE IF NOT EXISTS plugin_snapshots (
    machine_id TEXT NOT NULL,
    snapshot_at TEXT NOT NULL,
    plugin_id TEXT NOT NULL,
    session_id TEXT,
    version TEXT,
    git_commit_sha TEXT,
    enabled INTEGER DEFAULT 1,
    scope TEXT,
    source TEXT,
    PRIMARY KEY (machine_id, snapshot_at, plugin_id)
);

CREATE TABLE IF NOT EXISTS config_snapshots (
    machine_id TEXT NOT NULL,
    snapshot_at TEXT NOT NULL,
    session_id TEXT,
    claude_version TEXT,
    default_model TEXT,
    claude_md_sha256 TEXT,
    settings_sha256 TEXT,
    PRIMARY KEY (machine_id, snapshot_at)
);

CREATE INDEX IF NOT EXISTS idx_sessions_started ON sessions(started_at);
CREATE INDEX IF NOT EXISTS idx_sessions_repo ON sessions(repo_key);
CREATE INDEX IF NOT EXISTS idx_api_calls_ts ON api_calls(timestamp);
CREATE INDEX IF NOT EXISTS idx_api_calls_model ON api_calls(model);
CREATE INDEX IF NOT EXISTS idx_api_calls_session ON api_calls(machine_id, session_id);
CREATE INDEX IF NOT EXISTS idx_tool_events_ts ON tool_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_tool_events_session ON tool_events(machine_id, session_id);
CREATE INDEX IF NOT EXISTS idx_tool_events_name ON tool_events(tool_name);
CREATE INDEX IF NOT EXISTS idx_written_lines_repo ON written_lines(repo_key, rel_path);
CREATE INDEX IF NOT EXISTS idx_written_lines_session ON written_lines(machine_id, session_id);
CREATE INDEX IF NOT EXISTS idx_git_commits_date ON git_commits(committed_at);
CREATE INDEX IF NOT EXISTS idx_rate_limits_ts ON rate_limit_samples(sampled_at);
CREATE INDEX IF NOT EXISTS idx_plugin_snaps_ts ON plugin_snapshots(snapshot_at);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def normalize_git_remote(url: str) -> str:
    """Normalize SSH/HTTPS git URLs to a canonical host/org/repo identifier."""
    s = url.strip()
    if s.endswith(".git"):
        s = s[:-4]
    # git@github.com:owner/repo -> github.com/owner/repo
    m = re.match(r"^(?:ssh://)?(?:[^@]+@)?([^:/]+)[:/](.+)$", s)
    if s.startswith("http://") or s.startswith("https://"):
        s = re.sub(r"^https?://(?:[^@]+@)?", "", s)
        return s.strip("/")
    if m:
        return f"{m.group(1)}/{m.group(2).lstrip('/')}"
    return s


def resolve_git_repo(path: Path, machine_id: str) -> tuple[Path | None, str | None, str | None, str | None]:
    """Given any directory inside a git repo (including worktrees), return:
    (main_repo_root, repo_key, display_name, remote_url).
    Returns (None, None, None, None) if not a git repo.
    """
    if not path.exists():
        return None, None, None, None
    target = path if path.is_dir() else path.parent
    try:
        # Resolve common git dir so worktrees map back to the primary repository
        res = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--git-common-dir", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode != 0:
            return None, None, None, None
        out_lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        if len(out_lines) < 2:
            return None, None, None, None
        common_dir = Path(out_lines[0])
        if not common_dir.is_absolute():
            common_dir = (target / common_dir).resolve()
        else:
            common_dir = common_dir.resolve()
        toplevel = Path(out_lines[1]).resolve()
        # Main repo root is parent of .git common dir when it ends in .git
        repo_root = common_dir.parent if common_dir.name == ".git" else toplevel

        remote_res = subprocess.run(
            ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        remote_url = remote_res.stdout.strip() if remote_res.returncode == 0 else None
        if remote_url:
            repo_key = normalize_git_remote(remote_url)
            display_name = repo_key.split("/")[-1]
        else:
            repo_key = f"local:{machine_id}:{repo_root}"
            display_name = repo_root.name
        return repo_root, repo_key, display_name, remote_url
    except Exception:
        return None, None, None, None


class Database:
    """Thin SQLite wrapper managing schema initialization and transactions."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.transaction() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def register_machine(self, machine_id: str) -> None:
        now = utc_now_iso()
        hostname = socket.gethostname()
        os_info = f"{platform.system()} {platform.release()}"
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO machines(machine_id, hostname, os_info, first_seen, last_sync_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(machine_id) DO UPDATE SET
                    hostname = excluded.hostname,
                    os_info = excluded.os_info,
                    last_sync_at = excluded.last_sync_at
                """,
                (machine_id, hostname, os_info, now, now),
            )
