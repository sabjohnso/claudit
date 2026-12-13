"""Longitudinal analytics, efficiency ratios, correlations, and plugin-era comparisons."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
import math
import sqlite3
from typing import Any

from claudit.db import Database


@dataclass
class QueryFilter:
    machines: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    since: str | None = None  # YYYY-MM-DD or ISO timestamp
    until: str | None = None  # YYYY-MM-DD or ISO timestamp


def _weighted_tokens(inp: int, out: int, cr: int, cc: int) -> float:
    """Weighted token equivalent approximating API cost / quota weight (input=1, read=0.1, create=1.25, output=5)."""
    return float(inp) + 0.1 * float(cr) + 1.25 * float(cc) + 5.0 * float(out)


def _safe_div(num: float, den: float, default: float | None = None) -> float | None:
    if den == 0:
        return default
    return num / den


def _normalize_bound(val: str | None, *, end_of_day: bool = False) -> str | None:
    if not val:
        return None
    v = val.strip()
    if len(v) == 10:
        return f"{v}T23:59:59Z" if end_of_day else f"{v}T00:00:00Z"
    return v


def _session_where(flt: QueryFilter, alias: str = "s") -> tuple[str, list[Any]]:
    clauses: list[str] = ["1=1"]
    params: list[Any] = []
    if flt.machines:
        placeholders = ",".join("?" for _ in flt.machines)
        clauses.append(f"{alias}.machine_id IN ({placeholders})")
        params.extend(flt.machines)
    if flt.repos:
        placeholders = ",".join("?" for _ in flt.repos)
        clauses.append(f"{alias}.repo_key IN ({placeholders})")
        params.extend(flt.repos)
    return " AND ".join(clauses), params


def _ts_where(flt: QueryFilter, col: str) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    since = _normalize_bound(flt.since, end_of_day=False)
    until = _normalize_bound(flt.until, end_of_day=True)
    if since:
        clauses.append(f"{col} >= ?")
        params.append(since)
    if until:
        clauses.append(f"{col} <= ?")
        params.append(until)
    return (" AND ".join(clauses) if clauses else "1=1"), params


def _bucket_expr(col: str, bucket: str) -> str:
    if bucket == "week":
        # ISO week start (Monday) in SQLite
        return f"date({col}, 'weekday 0', '-6 days')"
    if bucket == "month":
        return f"substr({col}, 1, 7) || '-01'"
    return f"substr({col}, 1, 10)"


def _compute_rate_limit_deltas(rows: list[sqlite3.Row]) -> dict[str, Any]:
    """Compute cumulative positive quota consumption across 5h and 7d reset windows per machine."""
    by_machine: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        by_machine[r["machine_id"]].append(r)

    total_5h_delta = 0.0
    total_7d_delta = 0.0
    peak_5h = 0.0
    peak_7d = 0.0
    ctx_vals: list[float] = []
    daily_5h_delta: dict[str, float] = defaultdict(float)
    daily_7d_delta: dict[str, float] = defaultdict(float)
    daily_max_5h: dict[str, float] = defaultdict(float)
    daily_max_7d: dict[str, float] = defaultdict(float)
    daily_ctx: dict[str, list[float]] = defaultdict(list)
    session_5h_delta: dict[tuple[str, str], float] = defaultdict(float)
    session_7d_delta: dict[tuple[str, str], float] = defaultdict(float)

    for mid, mrows in by_machine.items():
        mrows.sort(key=lambda r: r["sampled_at"])
        prev_5h: float | None = None
        prev_5h_rst: int | None = None
        prev_7d: float | None = None
        prev_7d_rst: int | None = None

        for r in mrows:
            day = str(r["sampled_at"])[:10]
            sid = r["session_id"]
            f5 = r["five_hour_pct"]
            r5 = r["five_hour_resets_at"]
            f7 = r["seven_day_pct"]
            r7 = r["seven_day_resets_at"]
            ctx = r["context_used_pct"]

            if ctx is not None:
                ctx_vals.append(float(ctx))
                daily_ctx[day].append(float(ctx))

            if f5 is not None:
                f5v = float(f5)
                peak_5h = max(peak_5h, f5v)
                daily_max_5h[day] = max(daily_max_5h[day], f5v)
                if prev_5h is not None:
                    # Same window if reset timestamp is close (or value increased)
                    same_win = prev_5h_rst is None or r5 is None or abs(int(r5) - int(prev_5h_rst)) < 600
                    if same_win and f5v > prev_5h:
                        d = f5v - prev_5h
                    elif not same_win:
                        d = f5v  # New reset window started
                    else:
                        d = 0.0
                    total_5h_delta += d
                    daily_5h_delta[day] += d
                    if sid:
                        session_5h_delta[(mid, sid)] += d
                prev_5h = f5v
                prev_5h_rst = r5

            if f7 is not None:
                f7v = float(f7)
                peak_7d = max(peak_7d, f7v)
                daily_max_7d[day] = max(daily_max_7d[day], f7v)
                if prev_7d is not None:
                    same_win = prev_7d_rst is None or r7 is None or abs(int(r7) - int(prev_7d_rst)) < 3600
                    if same_win and f7v > prev_7d:
                        d = f7v - prev_7d
                    elif not same_win:
                        d = f7v
                    else:
                        d = 0.0
                    total_7d_delta += d
                    daily_7d_delta[day] += d
                    if sid:
                        session_7d_delta[(mid, sid)] += d
                prev_7d = f7v
                prev_7d_rst = r7

    return {
        "samples": len(rows),
        "peak_5h_pct": round(peak_5h, 2) if rows else None,
        "peak_7d_pct": round(peak_7d, 2) if rows else None,
        "total_5h_delta_pct": round(total_5h_delta, 2),
        "total_7d_delta_pct": round(total_7d_delta, 2),
        "avg_context_pct": round(sum(ctx_vals) / len(ctx_vals), 2) if ctx_vals else None,
        "daily_5h_delta": daily_5h_delta,
        "daily_7d_delta": daily_7d_delta,
        "daily_max_5h": daily_max_5h,
        "daily_max_7d": daily_max_7d,
        "daily_ctx": daily_ctx,
        "session_5h_delta": session_5h_delta,
        "session_7d_delta": session_7d_delta,
    }


def _fetch_rate_limits(conn: sqlite3.Connection, flt: QueryFilter) -> dict[str, Any]:
    clauses = ["1=1"]
    params: list[Any] = []
    if flt.machines:
        ph = ",".join("?" for _ in flt.machines)
        clauses.append(f"machine_id IN ({ph})")
        params.extend(flt.machines)
    if flt.repos:
        ph = ",".join("?" for _ in flt.repos)
        clauses.append(f"repo_key IN ({ph})")
        params.extend(flt.repos)
    ts_w, ts_p = _ts_where(flt, "sampled_at")
    clauses.append(ts_w)
    params.extend(ts_p)
    rows = conn.execute(
        f"SELECT * FROM rate_limit_samples WHERE {' AND '.join(clauses)} ORDER BY sampled_at",
        params,
    ).fetchall()
    return _compute_rate_limit_deltas(rows)


def get_filter_options(db: Database) -> dict[str, Any]:
    with db.transaction() as conn:
        machines = [
            dict(r)
            for r in conn.execute(
                "SELECT machine_id, hostname, os_info, first_seen, last_sync_at FROM machines ORDER BY machine_id"
            )
        ]
        repos = [
            dict(r)
            for r in conn.execute(
                """
                SELECT r.repo_key, r.display_name, r.remote_url,
                       COUNT(DISTINCT s.session_id) AS sessions
                FROM repos r
                LEFT JOIN sessions s ON s.repo_key = r.repo_key
                GROUP BY r.repo_key
                ORDER BY sessions DESC, r.display_name
                """
            )
        ]
        models = [
            r["model"]
            for r in conn.execute(
                "SELECT DISTINCT model FROM api_calls WHERE model IS NOT NULL AND model != '' ORDER BY model"
            )
        ]
        bounds = conn.execute(
            "SELECT MIN(timestamp) AS min_ts, MAX(timestamp) AS max_ts FROM api_calls WHERE timestamp IS NOT NULL"
        ).fetchone()
    return {
        "machines": machines,
        "repos": repos,
        "models": models,
        "min_date": bounds["min_ts"][:10] if bounds and bounds["min_ts"] else None,
        "max_date": bounds["max_ts"][:10] if bounds and bounds["max_ts"] else None,
    }


def get_overview(db: Database, flt: QueryFilter | None = None) -> dict[str, Any]:
    flt = flt or QueryFilter()
    with db.transaction() as conn:
        s_w, s_p = _session_where(flt, "s")
        ts_a, ts_ap = _ts_where(flt, "a.timestamp")
        model_w = "1=1"
        model_p: list[Any] = []
        if flt.models:
            ph = ",".join("?" for _ in flt.models)
            model_w = f"a.model IN ({ph})"
            model_p = list(flt.models)

        tok = conn.execute(
            f"""
            SELECT
                COUNT(*) AS api_calls,
                COUNT(DISTINCT a.machine_id || '|' || a.session_id) AS active_sessions,
                COALESCE(SUM(a.input_tokens), 0) AS input_tokens,
                COALESCE(SUM(a.output_tokens), 0) AS output_tokens,
                COALESCE(SUM(a.thinking_tokens), 0) AS thinking_tokens,
                COALESCE(SUM(a.cache_read_tokens), 0) AS cache_read_tokens,
                COALESCE(SUM(a.cache_creation_tokens), 0) AS cache_creation_tokens,
                COALESCE(SUM(a.cache_5m_tokens), 0) AS cache_5m_tokens,
                COALESCE(SUM(a.cache_1h_tokens), 0) AS cache_1h_tokens,
                COALESCE(SUM(CASE WHEN a.is_subagent = 1 THEN
                    a.input_tokens + a.output_tokens + a.cache_read_tokens + a.cache_creation_tokens
                ELSE 0 END), 0) AS subagent_raw_tokens,
                COALESCE(SUM(CASE WHEN a.is_subagent = 1 THEN 1 ELSE 0 END), 0) AS subagent_api_calls
            FROM api_calls a
            JOIN sessions s ON s.machine_id = a.machine_id AND s.session_id = a.session_id
            WHERE {s_w} AND {ts_a} AND {model_w}
            """,
            [*s_p, *ts_ap, *model_p],
        ).fetchone()

        ts_t, ts_tp = _ts_where(flt, "t.timestamp")
        tools = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_tool_calls,
                COALESCE(SUM(t.is_error), 0) AS error_tool_calls,
                COALESCE(SUM(t.lines_total), 0) AS total_lines_written,
                COALESCE(SUM(t.prod_lines), 0) AS prod_lines_written,
                COALESCE(SUM(t.test_lines), 0) AS test_lines_written,
                COALESCE(SUM(t.doc_lines), 0) AS doc_lines_written,
                COALESCE(SUM(t.config_lines), 0) AS config_lines_written,
                COALESCE(SUM(t.temp_lines), 0) AS temp_lines_written,
                COALESCE(SUM(t.comment_blank_lines), 0) AS comment_blank_lines,
                COALESCE(SUM(t.is_temp_script), 0) AS temp_script_events,
                COALESCE(SUM(CASE WHEN t.tool_name IN ('Read','Glob','Grep','LSP') THEN 1 ELSE 0 END), 0) AS read_calls,
                COALESCE(SUM(CASE WHEN t.tool_name IN ('Write','Edit','MultiEdit','NotebookEdit') THEN 1 ELSE 0 END), 0) AS write_calls
            FROM tool_events t
            JOIN sessions s ON s.machine_id = t.machine_id AND s.session_id = t.session_id
            WHERE {s_w} AND {ts_t}
            """,
            [*s_p, *ts_tp],
        ).fetchone()

        ts_w, ts_wp = _ts_where(flt, "w.timestamp")
        surv = conn.execute(
            f"""
            SELECT
                COUNT(*) AS tracked_lines,
                COALESCE(SUM(CASE WHEN w.is_temp = 0 THEN 1 ELSE 0 END), 0) AS non_temp_tracked,
                COALESCE(SUM(CASE WHEN w.is_temp = 0 AND w.survived_head = 1 THEN 1 ELSE 0 END), 0) AS survived_lines,
                COALESCE(SUM(CASE WHEN w.is_temp = 0 AND w.file_category = 'prod' THEN 1 ELSE 0 END), 0) AS prod_tracked,
                COALESCE(SUM(CASE WHEN w.is_temp = 0 AND w.file_category = 'prod' AND w.survived_head = 1 THEN 1 ELSE 0 END), 0) AS prod_survived,
                COALESCE(SUM(CASE WHEN w.is_temp = 1 THEN 1 ELSE 0 END), 0) AS promoted_temp_lines
            FROM written_lines w
            JOIN sessions s ON s.machine_id = w.machine_id AND s.session_id = w.session_id
            WHERE {s_w} AND {ts_w}
            """,
            [*s_p, *ts_wp],
        ).fetchone()

        # Compactions & session totals
        ts_s, ts_sp = _ts_where(flt, "COALESCE(s.started_at, s.ended_at)")
        sess = conn.execute(
            f"""
            SELECT
                COUNT(*) AS sessions_total,
                COALESCE(SUM(s.compaction_count), 0) AS compactions,
                COALESCE(SUM(s.user_turns), 0) AS user_turns,
                COALESCE(SUM(s.duration_s), 0) AS total_duration_s
            FROM sessions s
            WHERE {s_w} AND {ts_s}
            """,
            [*s_p, *ts_sp],
        ).fetchone()

        # Git commits & churn (repo + date filtered)
        g_clauses = ["1=1"]
        g_params: list[Any] = []
        if flt.repos:
            ph = ",".join("?" for _ in flt.repos)
            g_clauses.append(f"repo_key IN ({ph})")
            g_params.extend(flt.repos)
        ts_g, ts_gp = _ts_where(flt, "committed_at")
        g_clauses.append(ts_g)
        g_params.extend(ts_gp)
        git_row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS commits_total,
                COALESCE(SUM(is_claude_assisted), 0) AS commits_claude,
                COALESCE(SUM(prod_added), 0) AS git_prod_added,
                COALESCE(SUM(prod_deleted), 0) AS git_prod_deleted,
                COALESCE(SUM(test_added), 0) AS git_test_added,
                COALESCE(SUM(test_deleted), 0) AS git_test_deleted,
                COALESCE(SUM(doc_added), 0) AS git_doc_added,
                COALESCE(SUM(total_added), 0) AS git_total_added
            FROM git_commits
            WHERE {" AND ".join(g_clauses)}
            """,
            g_params,
        ).fetchone()

        c_clauses = ["1=1"]
        c_params: list[Any] = []
        if flt.repos:
            ph = ",".join("?" for _ in flt.repos)
            c_clauses.append(f"repo_key IN ({ph})")
            c_params.extend(flt.repos)
        if flt.since:
            c_clauses.append("window_end >= ?")
            c_params.append(flt.since[:10])
        if flt.until:
            c_clauses.append("window_start <= ?")
            c_params.append(flt.until[:10])
        churn_rows = conn.execute(
            f"""
            SELECT horizon_days,
                   COALESCE(SUM(prod_lines_added), 0) AS added,
                   COALESCE(SUM(prod_lines_churned), 0) AS churned
            FROM git_churn
            WHERE {" AND ".join(c_clauses)}
            GROUP BY horizon_days
            """,
            c_params,
        ).fetchall()
        churn_by_h = {
            int(r["horizon_days"]): _safe_div(r["churned"], r["added"]) for r in churn_rows if r["added"] > 0
        }

        rl = _fetch_rate_limits(conn, flt)

    inp = int(tok["input_tokens"])
    out = int(tok["output_tokens"])
    think = int(tok["thinking_tokens"])
    cr = int(tok["cache_read_tokens"])
    cc = int(tok["cache_creation_tokens"])
    total_raw = inp + out + cr + cc
    weighted = _weighted_tokens(inp, out, cr, cc)

    prod_w = int(tools["prod_lines_written"])
    test_w = int(tools["test_lines_written"])
    temp_w = int(tools["temp_lines_written"]) + int(surv["promoted_temp_lines"])
    total_w = int(tools["total_lines_written"])

    non_temp_tracked = int(surv["non_temp_tracked"])
    survived_lines = int(surv["survived_lines"])
    prod_tracked = int(surv["prod_tracked"])
    prod_survived = int(surv["prod_survived"])

    survival_rate = _safe_div(survived_lines, non_temp_tracked)
    prod_survival_rate = _safe_div(prod_survived, prod_tracked)
    discarded_lines = max(0, non_temp_tracked - survived_lines)

    # Effective surviving production LOC (fallback to git_prod_added if no written_lines tracked)
    effective_surviving_prod = prod_survived if prod_survived > 0 else int(git_row["git_prod_added"])
    waste_denom = prod_w + test_w + temp_w
    waste_ratio = _safe_div(temp_w + discarded_lines, waste_denom)

    return {
        "sessions": int(tok["active_sessions"] or sess["sessions_total"]),
        "api_calls": int(tok["api_calls"]),
        "user_turns": int(sess["user_turns"]),
        "compactions": int(sess["compactions"]),
        "total_duration_hours": round(float(sess["total_duration_s"]) / 3600.0, 2),
        "tokens": {
            "input": inp,
            "output": out,
            "thinking": think,
            "cache_read": cr,
            "cache_creation": cc,
            "cache_5m": int(tok["cache_5m_tokens"]),
            "cache_1h": int(tok["cache_1h_tokens"]),
            "total": total_raw,
            "weighted": round(weighted, 1),
            "cache_hit_rate": _safe_div(cr, inp + cr + cc),
            "thinking_share": _safe_div(think, out),
            "subagent_share": _safe_div(int(tok["subagent_raw_tokens"]), total_raw),
            "subagent_api_calls": int(tok["subagent_api_calls"]),
        },
        "rate_limits": {
            "samples": rl["samples"],
            "peak_5h_pct": rl["peak_5h_pct"],
            "peak_7d_pct": rl["peak_7d_pct"],
            "total_5h_delta_pct": rl["total_5h_delta_pct"],
            "total_7d_delta_pct": rl["total_7d_delta_pct"],
            "avg_context_pct": rl["avg_context_pct"],
        },
        "code": {
            "total_lines_written": total_w,
            "prod_lines_written": prod_w,
            "test_lines_written": test_w,
            "doc_lines_written": int(tools["doc_lines_written"]),
            "config_lines_written": int(tools["config_lines_written"]),
            "temp_lines_written": temp_w,
            "comment_blank_lines": int(tools["comment_blank_lines"]),
            "temp_script_events": int(tools["temp_script_events"]),
            "git_commits_total": int(git_row["commits_total"]),
            "git_commits_claude": int(git_row["commits_claude"]),
            "git_prod_added": int(git_row["git_prod_added"]),
            "git_prod_deleted": int(git_row["git_prod_deleted"]),
            "git_test_added": int(git_row["git_test_added"]),
            "git_test_deleted": int(git_row["git_test_deleted"]),
            "git_doc_added": int(git_row["git_doc_added"]),
        },
        "churn": {
            "claude_lines_tracked": non_temp_tracked,
            "claude_lines_survived": survived_lines,
            "claude_survival_rate": survival_rate,
            "claude_prod_tracked": prod_tracked,
            "claude_prod_survived": prod_survived,
            "claude_prod_survival_rate": prod_survival_rate,
            "claude_churn_rate": (1.0 - survival_rate) if survival_rate is not None else None,
            "git_churn_7d": churn_by_h.get(7),
            "git_churn_30d": churn_by_h.get(30),
        },
        "efficiency": {
            "weighted_tokens_per_surviving_prod_loc": _safe_div(weighted, effective_surviving_prod),
            "output_tokens_per_surviving_prod_loc": _safe_div(out, effective_surviving_prod),
            "quota_5h_pct_per_100_prod_loc": (
                _safe_div(rl["total_5h_delta_pct"] * 100.0, effective_surviving_prod)
                if rl["samples"] > 0
                else None
            ),
            "waste_ratio": waste_ratio,
            "tool_calls": int(tools["total_tool_calls"]),
            "tool_errors": int(tools["error_tool_calls"]),
            "tool_error_rate": _safe_div(int(tools["error_tool_calls"]), int(tools["total_tool_calls"])),
            "read_to_write_ratio": _safe_div(int(tools["read_calls"]), int(tools["write_calls"])),
            "test_to_prod_ratio": _safe_div(test_w, prod_w),
        },
    }


def get_timeseries(
    db: Database,
    flt: QueryFilter | None = None,
    *,
    bucket: str = "day",
) -> dict[str, Any]:
    flt = flt or QueryFilter()
    if bucket not in ("day", "week", "month"):
        bucket = "day"

    with db.transaction() as conn:
        s_w, s_p = _session_where(flt, "s")
        ts_a, ts_ap = _ts_where(flt, "a.timestamp")
        model_w = "1=1"
        model_p: list[Any] = []
        if flt.models:
            ph = ",".join("?" for _ in flt.models)
            model_w = f"a.model IN ({ph})"
            model_p = list(flt.models)

        b_a = _bucket_expr("a.timestamp", bucket)
        tok_rows = conn.execute(
            f"""
            SELECT
                {b_a} AS bucket,
                COUNT(*) AS api_calls,
                COUNT(DISTINCT a.machine_id || '|' || a.session_id) AS sessions,
                COALESCE(SUM(a.input_tokens), 0) AS input_tokens,
                COALESCE(SUM(a.output_tokens), 0) AS output_tokens,
                COALESCE(SUM(a.thinking_tokens), 0) AS thinking_tokens,
                COALESCE(SUM(a.cache_read_tokens), 0) AS cache_read_tokens,
                COALESCE(SUM(a.cache_creation_tokens), 0) AS cache_creation_tokens,
                COALESCE(SUM(CASE WHEN a.is_subagent = 1 THEN
                    a.input_tokens + a.output_tokens + a.cache_read_tokens + a.cache_creation_tokens
                ELSE 0 END), 0) AS subagent_tokens
            FROM api_calls a
            JOIN sessions s ON s.machine_id = a.machine_id AND s.session_id = a.session_id
            WHERE a.timestamp IS NOT NULL AND {s_w} AND {ts_a} AND {model_w}
            GROUP BY bucket
            ORDER BY bucket
            """,
            [*s_p, *ts_ap, *model_p],
        ).fetchall()

        ts_t, ts_tp = _ts_where(flt, "t.timestamp")
        b_t = _bucket_expr("t.timestamp", bucket)
        tool_rows = conn.execute(
            f"""
            SELECT
                {b_t} AS bucket,
                COUNT(*) AS tool_calls,
                COALESCE(SUM(t.is_error), 0) AS tool_errors,
                COALESCE(SUM(t.lines_total), 0) AS total_lines,
                COALESCE(SUM(t.prod_lines), 0) AS prod_lines,
                COALESCE(SUM(t.test_lines), 0) AS test_lines,
                COALESCE(SUM(t.temp_lines), 0) AS temp_lines
            FROM tool_events t
            JOIN sessions s ON s.machine_id = t.machine_id AND s.session_id = t.session_id
            WHERE t.timestamp IS NOT NULL AND {s_w} AND {ts_t}
            GROUP BY bucket
            ORDER BY bucket
            """,
            [*s_p, *ts_tp],
        ).fetchall()

        ts_w, ts_wp = _ts_where(flt, "w.timestamp")
        b_w = _bucket_expr("w.timestamp", bucket)
        surv_rows = conn.execute(
            f"""
            SELECT
                {b_w} AS bucket,
                COALESCE(SUM(CASE WHEN w.is_temp = 0 THEN 1 ELSE 0 END), 0) AS tracked,
                COALESCE(SUM(CASE WHEN w.is_temp = 0 AND w.survived_head = 1 THEN 1 ELSE 0 END), 0) AS survived,
                COALESCE(SUM(CASE WHEN w.is_temp = 1 THEN 1 ELSE 0 END), 0) AS promoted_temp
            FROM written_lines w
            JOIN sessions s ON s.machine_id = w.machine_id AND s.session_id = w.session_id
            WHERE w.timestamp IS NOT NULL AND {s_w} AND {ts_w}
            GROUP BY bucket
            ORDER BY bucket
            """,
            [*s_p, *ts_wp],
        ).fetchall()

        g_clauses = ["1=1"]
        g_params: list[Any] = []
        if flt.repos:
            ph = ",".join("?" for _ in flt.repos)
            g_clauses.append(f"repo_key IN ({ph})")
            g_params.extend(flt.repos)
        ts_g, ts_gp = _ts_where(flt, "committed_at")
        g_clauses.append(ts_g)
        g_params.extend(ts_gp)
        b_g = _bucket_expr("committed_at", bucket)
        git_rows = conn.execute(
            f"""
            SELECT
                {b_g} AS bucket,
                COUNT(*) AS commits,
                COALESCE(SUM(prod_added), 0) AS git_prod_added,
                COALESCE(SUM(test_added), 0) AS git_test_added
            FROM git_commits
            WHERE {" AND ".join(g_clauses)}
            GROUP BY bucket
            ORDER BY bucket
            """,
            g_params,
        ).fetchall()

        rl = _fetch_rate_limits(conn, flt)

        # Plugin version change-point annotations
        p_clauses = ["1=1"]
        p_params: list[Any] = []
        if flt.machines:
            ph = ",".join("?" for _ in flt.machines)
            p_clauses.append(f"machine_id IN ({ph})")
            p_params.extend(flt.machines)
        ts_p, ts_pp = _ts_where(flt, "snapshot_at")
        p_clauses.append(ts_p)
        p_params.extend(ts_pp)
        plugin_rows = conn.execute(
            f"""
            SELECT snapshot_at, plugin_id, version, git_commit_sha, machine_id
            FROM plugin_snapshots
            WHERE {" AND ".join(p_clauses)}
            ORDER BY snapshot_at
            """,
            p_params,
        ).fetchall()

        # Claude Code version first-seen annotations
        ver_rows = conn.execute(
            f"""
            SELECT a.claude_version AS claude_version, MIN(a.timestamp) AS first_seen
            FROM api_calls a
            JOIN sessions s ON s.machine_id = a.machine_id AND s.session_id = a.session_id
            WHERE a.claude_version IS NOT NULL AND a.timestamp IS NOT NULL AND {s_w} AND {ts_a}
            GROUP BY a.claude_version
            ORDER BY first_seen
            """,
            [*s_p, *ts_ap],
        ).fetchall()

    # Merge all buckets
    buckets: dict[str, dict[str, Any]] = {}

    def _entry(b: str) -> dict[str, Any]:
        if b not in buckets:
            buckets[b] = {
                "bucket": b,
                "sessions": 0,
                "api_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "thinking_tokens": 0,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "total_tokens": 0,
                "weighted_tokens": 0.0,
                "cache_hit_rate": None,
                "subagent_share": None,
                "total_lines": 0,
                "prod_lines": 0,
                "test_lines": 0,
                "temp_lines": 0,
                "tracked_lines": 0,
                "survived_lines": 0,
                "survival_rate": None,
                "git_commits": 0,
                "git_prod_added": 0,
                "git_test_added": 0,
                "tool_calls": 0,
                "tool_errors": 0,
                "tool_error_rate": None,
                "five_hour_delta_pct": 0.0,
                "seven_day_delta_pct": 0.0,
                "max_5h_pct": None,
                "max_7d_pct": None,
                "avg_context_pct": None,
                "weighted_tokens_per_prod_loc": None,
            }
        return buckets[b]

    for r in tok_rows:
        if not r["bucket"]:
            continue
        e = _entry(r["bucket"])
        inp, out, th, cr, cc = (
            int(r["input_tokens"]),
            int(r["output_tokens"]),
            int(r["thinking_tokens"]),
            int(r["cache_read_tokens"]),
            int(r["cache_creation_tokens"]),
        )
        tot = inp + out + cr + cc
        e["sessions"] = int(r["sessions"])
        e["api_calls"] = int(r["api_calls"])
        e["input_tokens"] = inp
        e["output_tokens"] = out
        e["thinking_tokens"] = th
        e["cache_read_tokens"] = cr
        e["cache_creation_tokens"] = cc
        e["total_tokens"] = tot
        e["weighted_tokens"] = round(_weighted_tokens(inp, out, cr, cc), 1)
        e["cache_hit_rate"] = _safe_div(cr, inp + cr + cc)
        e["subagent_share"] = _safe_div(int(r["subagent_tokens"]), tot)

    for r in tool_rows:
        if not r["bucket"]:
            continue
        e = _entry(r["bucket"])
        e["tool_calls"] = int(r["tool_calls"])
        e["tool_errors"] = int(r["tool_errors"])
        e["tool_error_rate"] = _safe_div(int(r["tool_errors"]), int(r["tool_calls"]))
        e["total_lines"] = int(r["total_lines"])
        e["prod_lines"] = int(r["prod_lines"])
        e["test_lines"] = int(r["test_lines"])
        e["temp_lines"] = int(r["temp_lines"])

    for r in surv_rows:
        if not r["bucket"]:
            continue
        e = _entry(r["bucket"])
        tr = int(r["tracked"])
        sv = int(r["survived"])
        e["tracked_lines"] = tr
        e["survived_lines"] = sv
        e["temp_lines"] += int(r["promoted_temp"])
        e["survival_rate"] = _safe_div(sv, tr)

    for r in git_rows:
        if not r["bucket"]:
            continue
        e = _entry(r["bucket"])
        e["git_commits"] = int(r["commits"])
        e["git_prod_added"] = int(r["git_prod_added"])
        e["git_test_added"] = int(r["git_test_added"])

    # Fold daily rate-limit stats into matching buckets
    for day, d5 in rl["daily_5h_delta"].items():
        b_key = _day_to_bucket(day, bucket)
        e = _entry(b_key)
        e["five_hour_delta_pct"] = round(e["five_hour_delta_pct"] + d5, 2)
    for day, d7 in rl["daily_7d_delta"].items():
        b_key = _day_to_bucket(day, bucket)
        e = _entry(b_key)
        e["seven_day_delta_pct"] = round(e["seven_day_delta_pct"] + d7, 2)
    for day, m5 in rl["daily_max_5h"].items():
        b_key = _day_to_bucket(day, bucket)
        e = _entry(b_key)
        e["max_5h_pct"] = round(max(e["max_5h_pct"] or 0.0, m5), 2)
    for day, m7 in rl["daily_max_7d"].items():
        b_key = _day_to_bucket(day, bucket)
        e = _entry(b_key)
        e["max_7d_pct"] = round(max(e["max_7d_pct"] or 0.0, m7), 2)
    for day, ctxs in rl["daily_ctx"].items():
        b_key = _day_to_bucket(day, bucket)
        e = _entry(b_key)
        e["avg_context_pct"] = round(sum(ctxs) / len(ctxs), 2)

    series = [buckets[k] for k in sorted(buckets.keys())]
    for e in series:
        denom = e["survived_lines"] if e["survived_lines"] > 0 else (e["prod_lines"] or e["git_prod_added"])
        e["weighted_tokens_per_prod_loc"] = (
            round(e["weighted_tokens"] / denom, 1) if denom and denom > 0 else None
        )

    # Deduplicate change-point annotations (only emit when plugin version actually changes)
    annotations: list[dict[str, Any]] = []
    last_ver_by_plugin: dict[tuple[str, str], str] = {}
    grouped_plugin_changes: dict[str, list[str]] = defaultdict(list)
    for r in plugin_rows:
        key = (r["machine_id"], r["plugin_id"])
        ver = str(r["version"] or "")
        if last_ver_by_plugin.get(key) != ver:
            last_ver_by_plugin[key] = ver
            day = str(r["snapshot_at"])[:10]
            short_p = r["plugin_id"].split("@")[0]
            grouped_plugin_changes[day].append(f"{short_p}@{ver}")

    for day, changes in sorted(grouped_plugin_changes.items()):
        label = ", ".join(changes[:3]) + (f" (+{len(changes) - 3})" if len(changes) > 3 else "")
        annotations.append({"date": day, "kind": "plugin", "label": label, "details": changes})

    for r in ver_rows:
        annotations.append(
            {
                "date": str(r["first_seen"])[:10],
                "kind": "claude_version",
                "label": f"CC {r['claude_version']}",
                "details": [r["claude_version"]],
            }
        )

    return {"bucket": bucket, "series": series, "annotations": annotations}


def _day_to_bucket(day: str, bucket: str) -> str:
    if bucket == "month":
        return f"{day[:7]}-01"
    if bucket == "week":
        dt = datetime.fromisoformat(f"{day}T00:00:00+00:00")
        monday = dt.date().toordinal() - dt.weekday()
        return datetime.fromordinal(monday).date().isoformat()
    return day


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx == 0 or dy == 0:
        return None
    return round(num / (dx * dy), 3)


def get_correlations(
    db: Database,
    flt: QueryFilter | None = None,
    *,
    granularity: str = "session",
) -> dict[str, Any]:
    """Return per-session or per-day points and Pearson correlation matrix across key metrics."""
    flt = flt or QueryFilter()
    points: list[dict[str, Any]] = []

    if granularity == "day":
        ts = get_timeseries(db, flt, bucket="day")
        for e in ts["series"]:
            if e["api_calls"] == 0 and e["total_lines"] == 0:
                continue
            waste_denom = e["prod_lines"] + e["test_lines"] + e["temp_lines"]
            discarded = max(0, e["tracked_lines"] - e["survived_lines"])
            points.append(
                {
                    "id": e["bucket"],
                    "label": e["bucket"],
                    "weighted_tokens": e["weighted_tokens"],
                    "output_tokens": e["output_tokens"],
                    "thinking_share": _safe_div(e["thinking_tokens"], e["output_tokens"]),
                    "cache_hit_rate": e["cache_hit_rate"],
                    "subagent_share": e["subagent_share"],
                    "prod_lines": e["prod_lines"],
                    "test_lines": e["test_lines"],
                    "temp_lines": e["temp_lines"],
                    "total_lines": e["total_lines"],
                    "survived_lines": e["survived_lines"],
                    "survival_rate": e["survival_rate"],
                    "waste_ratio": _safe_div(e["temp_lines"] + discarded, waste_denom),
                    "tool_error_rate": e["tool_error_rate"],
                    "five_hour_delta_pct": e["five_hour_delta_pct"],
                    "seven_day_delta_pct": e["seven_day_delta_pct"],
                }
            )
    else:
        with db.transaction() as conn:
            s_w, s_p = _session_where(flt, "s")
            ts_s, ts_sp = _ts_where(flt, "COALESCE(s.started_at, s.ended_at)")
            rl = _fetch_rate_limits(conn, flt)

            rows = conn.execute(
                f"""
                SELECT
                    s.machine_id,
                    s.session_id,
                    s.repo_key,
                    COALESCE(r.display_name, s.repo_key, '(no repo)') AS repo_name,
                    s.started_at,
                    s.claude_version,
                    s.duration_s,
                    s.compaction_count,
                    s.subagent_count,
                    (SELECT a.model FROM api_calls a
                     WHERE a.machine_id = s.machine_id AND a.session_id = s.session_id AND a.model IS NOT NULL
                     GROUP BY a.model ORDER BY COUNT(*) DESC LIMIT 1) AS primary_model,
                    (SELECT COALESCE(SUM(a.input_tokens), 0) FROM api_calls a WHERE a.machine_id = s.machine_id AND a.session_id = s.session_id) AS inp,
                    (SELECT COALESCE(SUM(a.output_tokens), 0) FROM api_calls a WHERE a.machine_id = s.machine_id AND a.session_id = s.session_id) AS out_tok,
                    (SELECT COALESCE(SUM(a.thinking_tokens), 0) FROM api_calls a WHERE a.machine_id = s.machine_id AND a.session_id = s.session_id) AS think_tok,
                    (SELECT COALESCE(SUM(a.cache_read_tokens), 0) FROM api_calls a WHERE a.machine_id = s.machine_id AND a.session_id = s.session_id) AS cr_tok,
                    (SELECT COALESCE(SUM(a.cache_creation_tokens), 0) FROM api_calls a WHERE a.machine_id = s.machine_id AND a.session_id = s.session_id) AS cc_tok,
                    (SELECT COALESCE(SUM(CASE WHEN a.is_subagent = 1 THEN a.input_tokens + a.output_tokens + a.cache_read_tokens + a.cache_creation_tokens ELSE 0 END), 0)
                     FROM api_calls a WHERE a.machine_id = s.machine_id AND a.session_id = s.session_id) AS sub_tok,
                    (SELECT COALESCE(SUM(t.lines_total), 0) FROM tool_events t WHERE t.machine_id = s.machine_id AND t.session_id = s.session_id) AS total_lines,
                    (SELECT COALESCE(SUM(t.prod_lines), 0) FROM tool_events t WHERE t.machine_id = s.machine_id AND t.session_id = s.session_id) AS prod_lines,
                    (SELECT COALESCE(SUM(t.test_lines), 0) FROM tool_events t WHERE t.machine_id = s.machine_id AND t.session_id = s.session_id) AS test_lines,
                    (SELECT COALESCE(SUM(t.temp_lines), 0) FROM tool_events t WHERE t.machine_id = s.machine_id AND t.session_id = s.session_id) AS temp_lines,
                    (SELECT COUNT(*) FROM tool_events t WHERE t.machine_id = s.machine_id AND t.session_id = s.session_id) AS tool_calls,
                    (SELECT COALESCE(SUM(t.is_error), 0) FROM tool_events t WHERE t.machine_id = s.machine_id AND t.session_id = s.session_id) AS tool_errors,
                    (SELECT COALESCE(SUM(CASE WHEN w.is_temp = 0 THEN 1 ELSE 0 END), 0) FROM written_lines w WHERE w.machine_id = s.machine_id AND w.session_id = s.session_id) AS tracked,
                    (SELECT COALESCE(SUM(CASE WHEN w.is_temp = 0 AND w.survived_head = 1 THEN 1 ELSE 0 END), 0) FROM written_lines w WHERE w.machine_id = s.machine_id AND w.session_id = s.session_id) AS survived,
                    (SELECT COALESCE(SUM(CASE WHEN w.is_temp = 1 THEN 1 ELSE 0 END), 0) FROM written_lines w WHERE w.machine_id = s.machine_id AND w.session_id = s.session_id) AS promoted_temp
                FROM sessions s
                LEFT JOIN repos r ON r.repo_key = s.repo_key
                WHERE {s_w} AND {ts_s}
                ORDER BY s.started_at DESC
                LIMIT 500
                """,
                [*s_p, *ts_sp],
            ).fetchall()

            for r in rows:
                if flt.models and r["primary_model"] not in flt.models:
                    continue
                inp, out, th, cr, cc = (
                    int(r["inp"]),
                    int(r["out_tok"]),
                    int(r["think_tok"]),
                    int(r["cr_tok"]),
                    int(r["cc_tok"]),
                )
                tot = inp + out + cr + cc
                if tot == 0 and int(r["total_lines"]) == 0:
                    continue
                prod = int(r["prod_lines"])
                test = int(r["test_lines"])
                temp = int(r["temp_lines"]) + int(r["promoted_temp"])
                tracked = int(r["tracked"])
                survived = int(r["survived"])
                discarded = max(0, tracked - survived)
                key = (r["machine_id"], r["session_id"])
                points.append(
                    {
                        "id": r["session_id"][:8],
                        "session_id": r["session_id"],
                        "machine_id": r["machine_id"],
                        "repo": r["repo_name"],
                        "model": r["primary_model"] or "unknown",
                        "claude_version": r["claude_version"] or "unknown",
                        "started_at": r["started_at"],
                        "label": f"{r['repo_name']} ({(r['started_at'] or '')[:10]})",
                        "weighted_tokens": round(_weighted_tokens(inp, out, cr, cc), 1),
                        "output_tokens": out,
                        "thinking_share": _safe_div(th, out),
                        "cache_hit_rate": _safe_div(cr, inp + cr + cc),
                        "subagent_share": _safe_div(int(r["sub_tok"]), tot),
                        "prod_lines": prod,
                        "test_lines": test,
                        "temp_lines": temp,
                        "total_lines": int(r["total_lines"]),
                        "survived_lines": survived,
                        "survival_rate": _safe_div(survived, tracked),
                        "waste_ratio": _safe_div(temp + discarded, prod + test + temp),
                        "tool_error_rate": _safe_div(int(r["tool_errors"]), int(r["tool_calls"])),
                        "duration_min": round(float(r["duration_s"] or 0) / 60.0, 1),
                        "compactions": int(r["compaction_count"] or 0),
                        "five_hour_delta_pct": round(rl["session_5h_delta"].get(key, 0.0), 2),
                        "seven_day_delta_pct": round(rl["session_7d_delta"].get(key, 0.0), 2),
                    }
                )

    metric_keys = [
        "weighted_tokens",
        "output_tokens",
        "thinking_share",
        "cache_hit_rate",
        "subagent_share",
        "prod_lines",
        "test_lines",
        "temp_lines",
        "survival_rate",
        "waste_ratio",
        "tool_error_rate",
        "five_hour_delta_pct",
    ]
    pairs: list[dict[str, Any]] = []
    for i, m1 in enumerate(metric_keys):
        for m2 in metric_keys[i + 1 :]:
            xs: list[float] = []
            ys: list[float] = []
            for pt in points:
                v1, v2 = pt.get(m1), pt.get(m2)
                if v1 is not None and v2 is not None:
                    xs.append(float(v1))
                    ys.append(float(v2))
            r_val = _pearson(xs, ys)
            if r_val is not None:
                pairs.append({"x": m1, "y": m2, "r": r_val, "n": len(xs)})

    pairs.sort(key=lambda p: abs(p["r"]), reverse=True)
    return {
        "granularity": granularity,
        "metrics": metric_keys,
        "points": points,
        "correlations": pairs,
    }


def get_plugin_impact(db: Database, flt: QueryFilter | None = None) -> dict[str, Any]:
    """Return plugin version timeline and era-based performance metrics."""
    flt = flt or QueryFilter()
    with db.transaction() as conn:
        p_clauses = ["1=1"]
        p_params: list[Any] = []
        if flt.machines:
            ph = ",".join("?" for _ in flt.machines)
            p_clauses.append(f"machine_id IN ({ph})")
            p_params.extend(flt.machines)

        snaps = conn.execute(
            f"""
            SELECT machine_id, plugin_id, version,
                   MAX(git_commit_sha) AS git_commit_sha,
                   MAX(enabled) AS enabled,
                   MAX(scope) AS scope,
                   MAX(source) AS source,
                   MIN(snapshot_at) AS first_seen,
                   MAX(snapshot_at) AS last_seen
            FROM plugin_snapshots
            WHERE {" AND ".join(p_clauses)}
            GROUP BY machine_id, plugin_id, version
            ORDER BY first_seen DESC, plugin_id
            """,
            p_params,
        ).fetchall()

        # Claude Code version comparison
        s_w, s_p = _session_where(flt, "s")
        ts_a, ts_ap = _ts_where(flt, "a.timestamp")
        cc_versions = conn.execute(
            f"""
            SELECT
                COALESCE(a.claude_version, 'unknown') AS claude_version,
                MIN(a.timestamp) AS first_seen,
                MAX(a.timestamp) AS last_seen,
                COUNT(DISTINCT a.machine_id || '|' || a.session_id) AS sessions,
                COUNT(*) AS api_calls,
                COALESCE(SUM(a.input_tokens), 0) AS input_tokens,
                COALESCE(SUM(a.output_tokens), 0) AS output_tokens,
                COALESCE(SUM(a.thinking_tokens), 0) AS thinking_tokens,
                COALESCE(SUM(a.cache_read_tokens), 0) AS cache_read_tokens,
                COALESCE(SUM(a.cache_creation_tokens), 0) AS cache_creation_tokens
            FROM api_calls a
            JOIN sessions s ON s.machine_id = a.machine_id AND s.session_id = a.session_id
            WHERE {s_w} AND {ts_a}
            GROUP BY COALESCE(a.claude_version, 'unknown')
            ORDER BY first_seen DESC
            """,
            [*s_p, *ts_ap],
        ).fetchall()

        # Plugin-era comparison: build sorted release boundaries from distinct plugin update dates
        era_dates = [
            r["d"]
            for r in conn.execute(
                f"""
                SELECT DISTINCT substr(snapshot_at, 1, 10) AS d
                FROM plugin_snapshots
                WHERE {" AND ".join(p_clauses)}
                ORDER BY d
                """,
                p_params,
            )
        ]

        # Build summary per era window
        eras: list[dict[str, Any]] = []
        if era_dates:
            # Summarize active plugin set at each change date
            bounds = list(era_dates)
            for idx, start_d in enumerate(bounds):
                end_d = bounds[idx + 1] if idx + 1 < len(bounds) else None
                era_flt = QueryFilter(
                    machines=flt.machines,
                    repos=flt.repos,
                    models=flt.models,
                    since=start_d,
                    until=end_d,
                )
                ov = get_overview(db, era_flt)
                changed = [
                    f"{r['plugin_id'].split('@')[0]}@{r['version']}"
                    for r in snaps
                    if str(r["first_seen"])[:10] == start_d
                ]
                eras.append(
                    {
                        "era_start": start_d,
                        "era_end": end_d or "present",
                        "plugins_changed": changed[:6],
                        "sessions": ov["sessions"],
                        "weighted_tokens": ov["tokens"]["weighted"],
                        "prod_lines": ov["code"]["prod_lines_written"],
                        "test_lines": ov["code"]["test_lines_written"],
                        "temp_lines": ov["code"]["temp_lines_written"],
                        "survival_rate": ov["churn"]["claude_survival_rate"],
                        "waste_ratio": ov["efficiency"]["waste_ratio"],
                        "tokens_per_surviving_prod_loc": ov["efficiency"][
                            "weighted_tokens_per_surviving_prod_loc"
                        ],
                        "tool_error_rate": ov["efficiency"]["tool_error_rate"],
                    }
                )

    return {
        "plugins": [dict(r) for r in snaps],
        "claude_versions": [
            {
                "claude_version": r["claude_version"],
                "first_seen": r["first_seen"],
                "last_seen": r["last_seen"],
                "sessions": int(r["sessions"]),
                "api_calls": int(r["api_calls"]),
                "weighted_tokens": round(
                    _weighted_tokens(
                        int(r["input_tokens"]),
                        int(r["output_tokens"]),
                        int(r["cache_read_tokens"]),
                        int(r["cache_creation_tokens"]),
                    ),
                    1,
                ),
                "output_tokens": int(r["output_tokens"]),
                "cache_hit_rate": _safe_div(
                    int(r["cache_read_tokens"]),
                    int(r["input_tokens"]) + int(r["cache_read_tokens"]) + int(r["cache_creation_tokens"]),
                ),
            }
            for r in cc_versions
        ],
        "eras": eras,
    }


def get_breakdowns(db: Database, flt: QueryFilter | None = None) -> dict[str, Any]:
    """Return breakdowns by repository, model/effort, machine, temp-script reason, and top sessions."""
    flt = flt or QueryFilter()
    with db.transaction() as conn:
        s_w, s_p = _session_where(flt, "s")
        ts_a, ts_ap = _ts_where(flt, "a.timestamp")
        ts_t, ts_tp = _ts_where(flt, "t.timestamp")

        # By repository
        repo_tok = conn.execute(
            f"""
            SELECT
                COALESCE(s.repo_key, '(no repo)') AS repo_key,
                COALESCE(r.display_name, s.repo_key, '(no repo)') AS display_name,
                COUNT(DISTINCT s.machine_id || '|' || s.session_id) AS sessions,
                COUNT(*) AS api_calls,
                COALESCE(SUM(a.input_tokens), 0) AS inp,
                COALESCE(SUM(a.output_tokens), 0) AS out_tok,
                COALESCE(SUM(a.thinking_tokens), 0) AS think_tok,
                COALESCE(SUM(a.cache_read_tokens), 0) AS cr_tok,
                COALESCE(SUM(a.cache_creation_tokens), 0) AS cc_tok
            FROM api_calls a
            JOIN sessions s ON s.machine_id = a.machine_id AND s.session_id = a.session_id
            LEFT JOIN repos r ON r.repo_key = s.repo_key
            WHERE {s_w} AND {ts_a}
            GROUP BY COALESCE(s.repo_key, '(no repo)')
            """,
            [*s_p, *ts_ap],
        ).fetchall()

        repo_code = {
            r["repo_key"]: dict(r)
            for r in conn.execute(
                f"""
                SELECT
                    COALESCE(s.repo_key, '(no repo)') AS repo_key,
                    COALESCE(SUM(t.lines_total), 0) AS total_lines,
                    COALESCE(SUM(t.prod_lines), 0) AS prod_lines,
                    COALESCE(SUM(t.test_lines), 0) AS test_lines,
                    COALESCE(SUM(t.temp_lines), 0) AS temp_lines,
                    COALESCE(SUM(t.is_error), 0) AS tool_errors,
                    COUNT(*) AS tool_calls
                FROM tool_events t
                JOIN sessions s ON s.machine_id = t.machine_id AND s.session_id = t.session_id
                WHERE {s_w} AND {ts_t}
                GROUP BY COALESCE(s.repo_key, '(no repo)')
                """,
                [*s_p, *ts_tp],
            )
        }

        repo_surv = {
            r["repo_key"]: dict(r)
            for r in conn.execute(
                f"""
                SELECT
                    COALESCE(w.repo_key, '(no repo)') AS repo_key,
                    COALESCE(SUM(CASE WHEN w.is_temp = 0 THEN 1 ELSE 0 END), 0) AS tracked,
                    COALESCE(SUM(CASE WHEN w.is_temp = 0 AND w.survived_head = 1 THEN 1 ELSE 0 END), 0) AS survived,
                    COALESCE(SUM(CASE WHEN w.is_temp = 1 THEN 1 ELSE 0 END), 0) AS promoted_temp
                FROM written_lines w
                JOIN sessions s ON s.machine_id = w.machine_id AND s.session_id = w.session_id
                WHERE {s_w}
                GROUP BY COALESCE(w.repo_key, '(no repo)')
                """,
                s_p,
            )
        }

        by_repo: list[dict[str, Any]] = []
        for r in repo_tok:
            rk = r["repo_key"]
            c = repo_code.get(rk) or {}
            sv = repo_surv.get(rk) or {}
            w_tok = _weighted_tokens(int(r["inp"]), int(r["out_tok"]), int(r["cr_tok"]), int(r["cc_tok"]))
            tracked = int(sv.get("tracked") or 0)
            survived = int(sv.get("survived") or 0)
            prod = int(c.get("prod_lines") or 0)
            temp = int(c.get("temp_lines") or 0) + int(sv.get("promoted_temp") or 0)
            by_repo.append(
                {
                    "repo_key": rk,
                    "display_name": r["display_name"],
                    "sessions": int(r["sessions"]),
                    "api_calls": int(r["api_calls"]),
                    "weighted_tokens": round(w_tok, 1),
                    "output_tokens": int(r["out_tok"]),
                    "prod_lines": prod,
                    "test_lines": int(c.get("test_lines") or 0),
                    "temp_lines": temp,
                    "total_lines": int(c.get("total_lines") or 0),
                    "survival_rate": _safe_div(survived, tracked),
                    "tokens_per_prod_loc": _safe_div(w_tok, survived if survived > 0 else prod),
                    "tool_error_rate": _safe_div(
                        int(c.get("tool_errors") or 0), int(c.get("tool_calls") or 0)
                    ),
                }
            )
        by_repo.sort(key=lambda x: x["weighted_tokens"], reverse=True)

        # By model & effort
        by_model = [
            {
                "model": r["model"],
                "effort": r["effort"],
                "api_calls": int(r["api_calls"]),
                "subagent_calls": int(r["subagent_calls"]),
                "input_tokens": int(r["inp"]),
                "output_tokens": int(r["out_tok"]),
                "thinking_tokens": int(r["think_tok"]),
                "cache_read_tokens": int(r["cr_tok"]),
                "cache_creation_tokens": int(r["cc_tok"]),
                "weighted_tokens": round(
                    _weighted_tokens(int(r["inp"]), int(r["out_tok"]), int(r["cr_tok"]), int(r["cc_tok"])), 1
                ),
                "thinking_share": _safe_div(int(r["think_tok"]), int(r["out_tok"])),
                "cache_hit_rate": _safe_div(
                    int(r["cr_tok"]), int(r["inp"]) + int(r["cr_tok"]) + int(r["cc_tok"])
                ),
            }
            for r in conn.execute(
                f"""
                SELECT
                    COALESCE(a.model, 'unknown') AS model,
                    COALESCE(a.effort, 'default') AS effort,
                    COUNT(*) AS api_calls,
                    COALESCE(SUM(a.is_subagent), 0) AS subagent_calls,
                    COALESCE(SUM(a.input_tokens), 0) AS inp,
                    COALESCE(SUM(a.output_tokens), 0) AS out_tok,
                    COALESCE(SUM(a.thinking_tokens), 0) AS think_tok,
                    COALESCE(SUM(a.cache_read_tokens), 0) AS cr_tok,
                    COALESCE(SUM(a.cache_creation_tokens), 0) AS cc_tok
                FROM api_calls a
                JOIN sessions s ON s.machine_id = a.machine_id AND s.session_id = a.session_id
                WHERE {s_w} AND {ts_a} AND COALESCE(a.model, '') != '<synthetic>'
                GROUP BY COALESCE(a.model, 'unknown'), COALESCE(a.effort, 'default')
                ORDER BY out_tok DESC
                """,
                [*s_p, *ts_ap],
            )
        ]

        # Temp / throwaway breakdown by reason
        temp_reasons = [
            {
                "reason": r["reason"],
                "events": int(r["events"]),
                "temp_lines": int(r["temp_lines"]),
            }
            for r in conn.execute(
                f"""
                SELECT
                    COALESCE(t.temp_reason, 'other') AS reason,
                    COUNT(*) AS events,
                    COALESCE(SUM(t.temp_lines), 0) AS temp_lines
                FROM tool_events t
                JOIN sessions s ON s.machine_id = t.machine_id AND s.session_id = t.session_id
                WHERE t.is_temp_script = 1 AND {s_w} AND {ts_t}
                GROUP BY COALESCE(t.temp_reason, 'other')
                ORDER BY temp_lines DESC
                """,
                [*s_p, *ts_tp],
            )
        ]

        # By machine
        by_machine = [
            {
                "machine_id": r["machine_id"],
                "hostname": r["hostname"],
                "os_info": r["os_info"],
                "last_sync_at": r["last_sync_at"],
                "sessions": int(r["sessions"]),
                "api_calls": int(r["api_calls"]),
                "weighted_tokens": round(
                    _weighted_tokens(int(r["inp"]), int(r["out_tok"]), int(r["cr_tok"]), int(r["cc_tok"])), 1
                ),
                "rate_limit_samples": int(r["rl_samples"]),
            }
            for r in conn.execute(
                """
                SELECT
                    m.machine_id,
                    m.hostname,
                    m.os_info,
                    m.last_sync_at,
                    (SELECT COUNT(*) FROM sessions s WHERE s.machine_id = m.machine_id) AS sessions,
                    (SELECT COUNT(*) FROM api_calls a WHERE a.machine_id = m.machine_id) AS api_calls,
                    (SELECT COALESCE(SUM(a.input_tokens), 0) FROM api_calls a WHERE a.machine_id = m.machine_id) AS inp,
                    (SELECT COALESCE(SUM(a.output_tokens), 0) FROM api_calls a WHERE a.machine_id = m.machine_id) AS out_tok,
                    (SELECT COALESCE(SUM(a.cache_read_tokens), 0) FROM api_calls a WHERE a.machine_id = m.machine_id) AS cr_tok,
                    (SELECT COALESCE(SUM(a.cache_creation_tokens), 0) FROM api_calls a WHERE a.machine_id = m.machine_id) AS cc_tok,
                    (SELECT COUNT(*) FROM rate_limit_samples rl WHERE rl.machine_id = m.machine_id) AS rl_samples
                FROM machines m
                ORDER BY m.last_sync_at DESC
                """
            )
        ]

    # Reuse session points from get_correlations for top sessions leaderboard
    corr = get_correlations(db, flt, granularity="session")
    top_sessions = sorted(corr["points"], key=lambda p: p["weighted_tokens"], reverse=True)[:30]

    return {
        "by_repo": by_repo,
        "by_model": by_model,
        "by_machine": by_machine,
        "temp_reasons": temp_reasons,
        "top_sessions": top_sessions,
    }
