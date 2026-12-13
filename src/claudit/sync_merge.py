"""Multi-machine SQLite database merging and remote HTTP snapshot push."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import gzip
from pathlib import Path
import sqlite3
import tempfile
from typing import Any

import httpx

from claudit.db import Database


@dataclass
class MergeStats:
    sources_merged: int = 0
    rows_merged_by_table: dict[str, int] = field(default_factory=dict)


MERGE_QUERIES: list[tuple[str, str]] = [
    (
        "machines",
        """
        INSERT INTO main.machines(machine_id, hostname, os_info, first_seen, last_sync_at)
        SELECT machine_id, hostname, os_info, first_seen, last_sync_at FROM src.machines WHERE true
        ON CONFLICT(machine_id) DO UPDATE SET
            hostname = excluded.hostname,
            os_info = COALESCE(excluded.os_info, machines.os_info),
            first_seen = MIN(machines.first_seen, excluded.first_seen),
            last_sync_at = MAX(machines.last_sync_at, excluded.last_sync_at)
        """,
    ),
    (
        "repos",
        """
        INSERT INTO main.repos(repo_key, display_name, remote_url, primary_language)
        SELECT repo_key, display_name, remote_url, primary_language FROM src.repos WHERE true
        ON CONFLICT(repo_key) DO UPDATE SET
            display_name = excluded.display_name,
            remote_url = COALESCE(excluded.remote_url, repos.remote_url),
            primary_language = COALESCE(excluded.primary_language, repos.primary_language)
        """,
    ),
    (
        "repo_checkouts",
        """
        INSERT INTO main.repo_checkouts(machine_id, root_path, repo_key, last_scanned_commit, last_scanned_at)
        SELECT machine_id, root_path, repo_key, last_scanned_commit, last_scanned_at FROM src.repo_checkouts WHERE true
        ON CONFLICT(machine_id, root_path) DO UPDATE SET
            repo_key = excluded.repo_key,
            last_scanned_commit = COALESCE(excluded.last_scanned_commit, repo_checkouts.last_scanned_commit),
            last_scanned_at = COALESCE(excluded.last_scanned_at, repo_checkouts.last_scanned_at)
        """,
    ),
    (
        "sessions",
        """
        INSERT INTO main.sessions(
            machine_id, session_id, repo_key, project_path, git_branch, claude_version,
            started_at, ended_at, duration_s, user_turns, assistant_turns, subagent_count,
            compaction_count, is_subagent, parent_session_id, agent_id, attribution_plugin, attribution_skill
        )
        SELECT
            machine_id, session_id, repo_key, project_path, git_branch, claude_version,
            started_at, ended_at, duration_s, user_turns, assistant_turns, subagent_count,
            compaction_count, is_subagent, parent_session_id, agent_id, attribution_plugin, attribution_skill
        FROM src.sessions WHERE true
        ON CONFLICT(machine_id, session_id) DO UPDATE SET
            repo_key = COALESCE(excluded.repo_key, sessions.repo_key),
            project_path = COALESCE(excluded.project_path, sessions.project_path),
            git_branch = COALESCE(excluded.git_branch, sessions.git_branch),
            claude_version = COALESCE(excluded.claude_version, sessions.claude_version),
            started_at = CASE
                WHEN sessions.started_at IS NULL THEN excluded.started_at
                WHEN excluded.started_at IS NULL THEN sessions.started_at
                ELSE MIN(sessions.started_at, excluded.started_at)
            END,
            ended_at = CASE
                WHEN sessions.ended_at IS NULL THEN excluded.ended_at
                WHEN excluded.ended_at IS NULL THEN sessions.ended_at
                ELSE MAX(sessions.ended_at, excluded.ended_at)
            END,
            duration_s = MAX(sessions.duration_s, excluded.duration_s),
            user_turns = MAX(sessions.user_turns, excluded.user_turns),
            assistant_turns = MAX(sessions.assistant_turns, excluded.assistant_turns),
            subagent_count = MAX(sessions.subagent_count, excluded.subagent_count),
            compaction_count = MAX(sessions.compaction_count, excluded.compaction_count)
        """,
    ),
    (
        "api_calls",
        """
        INSERT INTO main.api_calls(
            machine_id, session_id, request_id, timestamp, model, effort,
            is_subagent, agent_id, input_tokens, output_tokens, thinking_tokens,
            cache_read_tokens, cache_creation_tokens, cache_5m_tokens, cache_1h_tokens,
            stop_reason, claude_version, attribution_plugin, attribution_skill
        )
        SELECT
            machine_id, session_id, request_id, timestamp, model, effort,
            is_subagent, agent_id, input_tokens, output_tokens, thinking_tokens,
            cache_read_tokens, cache_creation_tokens, cache_5m_tokens, cache_1h_tokens,
            stop_reason, claude_version, attribution_plugin, attribution_skill
        FROM src.api_calls WHERE true
        ON CONFLICT(machine_id, session_id, request_id) DO UPDATE SET
            input_tokens = MAX(api_calls.input_tokens, excluded.input_tokens),
            output_tokens = MAX(api_calls.output_tokens, excluded.output_tokens),
            thinking_tokens = MAX(api_calls.thinking_tokens, excluded.thinking_tokens),
            cache_read_tokens = MAX(api_calls.cache_read_tokens, excluded.cache_read_tokens),
            cache_creation_tokens = MAX(api_calls.cache_creation_tokens, excluded.cache_creation_tokens),
            cache_5m_tokens = MAX(api_calls.cache_5m_tokens, excluded.cache_5m_tokens),
            cache_1h_tokens = MAX(api_calls.cache_1h_tokens, excluded.cache_1h_tokens)
        """,
    ),
    (
        "tool_events",
        """
        INSERT INTO main.tool_events(
            machine_id, session_id, tool_use_id, timestamp, tool_name,
            is_subagent, agent_id, is_error, target_path, file_category,
            lines_total, prod_lines, test_lines, doc_lines, config_lines,
            temp_lines, comment_blank_lines, is_temp_script, temp_reason
        )
        SELECT
            machine_id, session_id, tool_use_id, timestamp, tool_name,
            is_subagent, agent_id, is_error, target_path, file_category,
            lines_total, prod_lines, test_lines, doc_lines, config_lines,
            temp_lines, comment_blank_lines, is_temp_script, temp_reason
        FROM src.tool_events WHERE true
        ON CONFLICT(machine_id, session_id, tool_use_id) DO UPDATE SET
            is_error = MAX(tool_events.is_error, excluded.is_error),
            lines_total = excluded.lines_total,
            prod_lines = excluded.prod_lines,
            test_lines = excluded.test_lines,
            doc_lines = excluded.doc_lines,
            config_lines = excluded.config_lines,
            temp_lines = excluded.temp_lines,
            comment_blank_lines = excluded.comment_blank_lines,
            is_temp_script = excluded.is_temp_script,
            temp_reason = excluded.temp_reason
        """,
    ),
    (
        "written_lines",
        """
        INSERT INTO main.written_lines(
            machine_id, session_id, tool_use_id, line_index, timestamp,
            repo_key, rel_path, file_category, line_hash, is_temp, survived_head
        )
        SELECT
            machine_id, session_id, tool_use_id, line_index, timestamp,
            repo_key, rel_path, file_category, line_hash, is_temp, survived_head
        FROM src.written_lines WHERE true
        ON CONFLICT(machine_id, session_id, tool_use_id, line_index) DO UPDATE SET
            is_temp = excluded.is_temp,
            survived_head = COALESCE(excluded.survived_head, written_lines.survived_head)
        """,
    ),
    (
        "git_commits",
        """
        INSERT INTO main.git_commits(
            repo_key, commit_sha, committed_at, author_name, author_email, subject,
            is_claude_assisted, prod_added, prod_deleted, test_added, test_deleted,
            doc_added, doc_deleted, other_added, other_deleted, total_added, total_deleted
        )
        SELECT
            repo_key, commit_sha, committed_at, author_name, author_email, subject,
            is_claude_assisted, prod_added, prod_deleted, test_added, test_deleted,
            doc_added, doc_deleted, other_added, other_deleted, total_added, total_deleted
        FROM src.git_commits WHERE true
        ON CONFLICT(repo_key, commit_sha) DO UPDATE SET
            is_claude_assisted = MAX(git_commits.is_claude_assisted, excluded.is_claude_assisted),
            prod_added = excluded.prod_added,
            prod_deleted = excluded.prod_deleted,
            test_added = excluded.test_added,
            test_deleted = excluded.test_deleted,
            doc_added = excluded.doc_added,
            doc_deleted = excluded.doc_deleted,
            other_added = excluded.other_added,
            other_deleted = excluded.other_deleted,
            total_added = excluded.total_added,
            total_deleted = excluded.total_deleted
        """,
    ),
    (
        "git_churn",
        """
        INSERT INTO main.git_churn(
            repo_key, measured_at, horizon_days, window_start, window_end,
            prod_lines_added, prod_lines_churned, churn_rate, survival_rate
        )
        SELECT
            repo_key, measured_at, horizon_days, window_start, window_end,
            prod_lines_added, prod_lines_churned, churn_rate, survival_rate
        FROM src.git_churn WHERE true
        ON CONFLICT(repo_key, horizon_days, window_end) DO UPDATE SET
            measured_at = MAX(git_churn.measured_at, excluded.measured_at),
            prod_lines_added = excluded.prod_lines_added,
            prod_lines_churned = excluded.prod_lines_churned,
            churn_rate = excluded.churn_rate,
            survival_rate = excluded.survival_rate
        """,
    ),
    (
        "rate_limit_samples",
        """
        INSERT INTO main.rate_limit_samples(
            machine_id, sampled_at, session_id, cwd, repo_key, model,
            context_used_pct, five_hour_pct, five_hour_resets_at,
            seven_day_pct, seven_day_resets_at
        )
        SELECT
            machine_id, sampled_at, session_id, cwd, repo_key, model,
            context_used_pct, five_hour_pct, five_hour_resets_at,
            seven_day_pct, seven_day_resets_at
        FROM src.rate_limit_samples WHERE true
        ON CONFLICT(machine_id, sampled_at) DO UPDATE SET
            five_hour_pct = COALESCE(excluded.five_hour_pct, rate_limit_samples.five_hour_pct),
            seven_day_pct = COALESCE(excluded.seven_day_pct, rate_limit_samples.seven_day_pct),
            context_used_pct = COALESCE(excluded.context_used_pct, rate_limit_samples.context_used_pct)
        """,
    ),
    (
        "plugin_snapshots",
        """
        INSERT INTO main.plugin_snapshots(
            machine_id, snapshot_at, plugin_id, session_id,
            version, git_commit_sha, enabled, scope, source
        )
        SELECT
            machine_id, snapshot_at, plugin_id, session_id,
            version, git_commit_sha, enabled, scope, source
        FROM src.plugin_snapshots WHERE true
        ON CONFLICT(machine_id, snapshot_at, plugin_id) DO UPDATE SET
            version = excluded.version,
            git_commit_sha = COALESCE(excluded.git_commit_sha, plugin_snapshots.git_commit_sha),
            enabled = excluded.enabled
        """,
    ),
    (
        "config_snapshots",
        """
        INSERT INTO main.config_snapshots(
            machine_id, snapshot_at, session_id, claude_version,
            default_model, claude_md_sha256, settings_sha256
        )
        SELECT
            machine_id, snapshot_at, session_id, claude_version,
            default_model, claude_md_sha256, settings_sha256
        FROM src.config_snapshots WHERE true
        ON CONFLICT(machine_id, snapshot_at) DO NOTHING
        """,
    ),
]


def merge_databases(target_db: Database, source_paths: list[Path]) -> MergeStats:
    """Idempotently merge one or more claudit SQLite databases into target_db."""
    stats = MergeStats()
    for spath in source_paths:
        spath = Path(spath).expanduser().resolve()
        if not spath.is_file():
            raise FileNotFoundError(f"Source database not found: {spath}")
        if spath == target_db.path.resolve():
            continue

        conn = target_db.connect()
        try:
            conn.execute("ATTACH DATABASE ? AS src", (str(spath),))
            # Verify source has expected claudit tables
            tables = {r[0] for r in conn.execute("SELECT name FROM src.sqlite_master WHERE type='table'")}
            if "sessions" not in tables or "api_calls" not in tables:
                raise ValueError(f"{spath} does not appear to be a valid claudit database")

            with conn:
                for table_name, sql in MERGE_QUERIES:
                    if table_name not in tables:
                        continue
                    cur = conn.execute(sql)
                    rc = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
                    stats.rows_merged_by_table[table_name] = (
                        stats.rows_merged_by_table.get(table_name, 0) + rc
                    )
            stats.sources_merged += 1
        finally:
            with contextlib.suppress(Exception):
                conn.execute("DETACH DATABASE src")
            conn.close()

    return stats


def create_consistent_snapshot_bytes(local_db: Database) -> bytes:
    """Create a clean, WAL-free gzipped SQLite snapshot suitable for remote push."""
    with tempfile.TemporaryDirectory(prefix="claudit_snap_") as tmpdir:
        snap_path = Path(tmpdir) / "snapshot.db"
        src_conn = local_db.connect()
        dst_conn = sqlite3.connect(snap_path)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return gzip.compress(snap_path.read_bytes(), compresslevel=6)


def push_to_remote(
    local_db: Database,
    remote_url: str,
    *,
    token: str | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Push a compressed SQLite snapshot to a remote claudit server (`/api/ingest`)."""
    payload = create_consistent_snapshot_bytes(local_db)
    url = remote_url.rstrip("/") + "/api/ingest"
    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Encoding": "gzip",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, content=payload, headers=headers)
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        data["uploaded_bytes"] = len(payload)
        return data
