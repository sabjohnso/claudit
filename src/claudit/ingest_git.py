"""Git repository ingestor: commit LOC classification, code survival, and time-horizon churn."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
import re
import sqlite3
import subprocess

from claudit.code_metrics import (
    analyze_code_text,
    classify_path,
    hash_code_line,
)
from claudit.config import ClauditConfig, RepoConfig
from claudit.db import Database, utc_now_iso


@dataclass
class GitIngestStats:
    repos_scanned: int = 0
    commits_ingested: int = 0
    written_lines_checked: int = 0
    written_lines_survived: int = 0
    churn_windows_computed: int = 0
    errors: list[str] = field(default_factory=list)


_COMMIT_MARKER = "@@CLAUDIT_COMMIT@@"
_CLAUDE_COAUTHOR_RE = re.compile(r"co-authored-by:.*claude|generated with.*claude", re.IGNORECASE)


def _run_git(repo_root: Path, args: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _classify_diff_patch(
    patch_lines: list[str],
    rel_path: str,
    cfg: ClauditConfig,
    repo_cfg: RepoConfig,
    repo_root: Path,
) -> tuple[str, int, int, list[str], list[str]]:
    """Return (category, added_code_lines, deleted_code_lines, added_hashes, deleted_hashes)."""
    cat = classify_path(rel_path, cfg, repo_cfg, repo_root)
    added_raw: list[str] = []
    deleted_raw: list[str] = []
    for ln in patch_lines:
        if ln.startswith("+") and not ln.startswith("+++"):
            added_raw.append(ln[1:])
        elif ln.startswith("-") and not ln.startswith("---"):
            deleted_raw.append(ln[1:])

    add_stats = analyze_code_text("\n".join(added_raw), rel_path, cfg, repo_cfg)
    del_stats = analyze_code_text("\n".join(deleted_raw), rel_path, cfg, repo_cfg)
    add_hashes = [hash_code_line(x) for x in add_stats.normalized_code_lines] if cat == "prod" else []
    del_hashes = [hash_code_line(x) for x in del_stats.normalized_code_lines] if cat == "prod" else []
    return cat, add_stats.code_lines, del_stats.code_lines, add_hashes, del_hashes


def _scan_repo_commits(
    conn: sqlite3.Connection,
    cfg: ClauditConfig,
    repo_root: Path,
    repo_key: str,
    last_scanned_commit: str | None,
    *,
    max_commits: int = 1500,
    since_days: int = 180,
) -> tuple[int, str | None, list[tuple[datetime, str, list[str], list[str]]]]:
    """Ingest git commits with comment/whitespace-stripped prod/test/doc LOC counts.

    Returns (commits_ingested, head_sha, prod_line_events_for_churn).
    Each churn event is (committed_at, rel_path, added_hashes, deleted_hashes).
    """
    head_res = _run_git(repo_root, ["rev-parse", "HEAD"], timeout=10)
    if head_res.returncode != 0:
        return 0, None, []
    head_sha = head_res.stdout.strip()
    if last_scanned_commit and last_scanned_commit == head_sha:
        return 0, head_sha, []

    repo_cfg = cfg.repo_config_for(repo_key, repo_root)

    # Fetch Claude session windows on this repo to flag Claude-assisted commits
    session_windows: list[tuple[datetime, datetime]] = []
    for srow in conn.execute(
        "SELECT started_at, ended_at FROM sessions WHERE repo_key = ? AND started_at IS NOT NULL",
        (repo_key,),
    ):
        try:
            s_start = _parse_iso(srow["started_at"]) - timedelta(minutes=5)
            s_end = _parse_iso(srow["ended_at"] or srow["started_at"]) + timedelta(minutes=15)
            session_windows.append((s_start, s_end))
        except Exception:
            continue

    # Always scan the configured lookback window for churn consistency, but only upsert commits
    since_arg = f"--since={since_days} days ago"
    fmt = f"{_COMMIT_MARKER}%H%x1f%aI%x1f%an%x1f%ae%x1f%s%x1f%b"
    git_args = [
        "log",
        "--no-merges",
        f"--max-count={max_commits}",
        since_arg,
        f"--format={fmt}",
        "-p",
        "--unified=0",
        "--no-color",
    ]
    res = _run_git(repo_root, git_args, timeout=120)
    if res.returncode != 0:
        return 0, head_sha, []

    commits_ingested = 0
    churn_events: list[tuple[datetime, str, list[str], list[str]]] = []

    raw_commits = res.stdout.split(_COMMIT_MARKER)
    commit_rows: list[tuple] = []

    for chunk in raw_commits:
        if not chunk.strip():
            continue
        lines = chunk.splitlines()
        header = lines[0]
        parts = header.split("\x1f")
        if len(parts) < 5:
            continue
        sha = parts[0].strip()
        committed_at_str = parts[1].strip()
        author_name = parts[2].strip()
        author_email = parts[3].strip()
        subject = parts[4].strip()

        # Find where diff starts; everything between header and first `diff --git` is commit body
        diff_start_idx = len(lines)
        for idx in range(1, len(lines)):
            if lines[idx].startswith("diff --git "):
                diff_start_idx = idx
                break
        body_text = "\n".join(lines[1:diff_start_idx])

        try:
            commit_dt = _parse_iso(committed_at_str)
            committed_at_utc = commit_dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        except Exception:
            continue

        is_claude = 1 if _CLAUDE_COAUTHOR_RE.search(f"{subject}\n{body_text}") else 0
        if not is_claude and session_windows:
            for s_start, s_end in session_windows:
                if s_start <= commit_dt <= s_end:
                    is_claude = 1
                    break

        prod_add = prod_del = test_add = test_del = doc_add = doc_del = other_add = other_del = 0

        # Split diff by file
        current_file: str | None = None
        current_patch: list[str] = []
        skip_file = False

        def _flush_file(
            f_path: str | None,
            f_patch: list[str],
            f_skip: bool,
            c_dt: datetime,
        ) -> None:
            nonlocal prod_add, prod_del, test_add, test_del, doc_add, doc_del, other_add, other_del
            if f_path is None or f_skip or not f_patch:
                return
            # Guard against giant generated files (>5000 changed lines in one file)
            if len(f_patch) > 6000:
                return
            cat, a_cnt, d_cnt, a_hashes, d_hashes = _classify_diff_patch(
                f_patch, f_path, cfg, repo_cfg, repo_root
            )
            if cat == "prod":
                prod_add += a_cnt
                prod_del += d_cnt
                if a_hashes or d_hashes:
                    churn_events.append((c_dt, f_path, a_hashes, d_hashes))
            elif cat == "test":
                test_add += a_cnt
                test_del += d_cnt
            elif cat in ("doc", "memory"):
                doc_add += a_cnt
                doc_del += d_cnt
            else:
                other_add += a_cnt
                other_del += d_cnt

        for ln in lines[diff_start_idx:]:
            if ln.startswith("diff --git "):
                _flush_file(current_file, current_patch, skip_file, commit_dt)
                # diff --git a/foo b/foo
                m = re.match(r"diff --git a/(.+) b/(.+)$", ln)
                current_file = m.group(2) if m else None
                current_patch = []
                skip_file = False
            elif ln.startswith("Binary files "):
                skip_file = True
            elif (
                not skip_file
                and current_file is not None
                and ln.startswith(("+", "-"))
                and not ln.startswith(("+++", "---"))
            ):
                current_patch.append(ln)
        _flush_file(current_file, current_patch, skip_file, commit_dt)

        total_add = prod_add + test_add + doc_add + other_add
        total_del = prod_del + test_del + doc_del + other_del

        commit_rows.append(
            (
                repo_key,
                sha,
                committed_at_utc,
                author_name,
                author_email,
                subject[:240],
                is_claude,
                prod_add,
                prod_del,
                test_add,
                test_del,
                doc_add,
                doc_del,
                other_add,
                other_del,
                total_add,
                total_del,
            )
        )

    if commit_rows:
        conn.executemany(
            """
            INSERT INTO git_commits(
                repo_key, commit_sha, committed_at, author_name, author_email, subject,
                is_claude_assisted, prod_added, prod_deleted, test_added, test_deleted,
                doc_added, doc_deleted, other_added, other_deleted, total_added, total_deleted
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            commit_rows,
        )
        commits_ingested = len(commit_rows)

    return commits_ingested, head_sha, churn_events


def _compute_git_churn(
    conn: sqlite3.Connection,
    repo_key: str,
    churn_events: list[tuple[datetime, str, list[str], list[str]]],
    horizons_days: list[int],
) -> int:
    """Compute weekly rolling production code churn over specified day horizons.

    A production line added at time T is counted as 'churned' within horizon H if the same
    (rel_path, line_hash) is deleted in any subsequent commit within (T, T + H days].
    """
    if not churn_events:
        return 0

    # Chronological order (oldest first)
    events = sorted(churn_events, key=lambda x: x[0])

    # Build lookup of deletion timestamps per (rel_path, line_hash)
    deletions: dict[tuple[str, str], list[datetime]] = defaultdict(list)
    for dt, rel_path, _adds, dels in events:
        for h in dels:
            deletions[(rel_path, h)].append(dt)

    now_utc = utc_now_iso()
    rows_written = 0

    for horizon in horizons_days:
        delta = timedelta(days=horizon)
        # Bucket added lines by ISO week end (Sunday)
        weekly: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # week_key -> [added, churned]

        for dt, rel_path, adds, _dels in events:
            if not adds:
                continue
            dt_utc = dt.astimezone(UTC)
            week_start = (dt_utc - timedelta(days=dt_utc.weekday())).date()
            week_end = week_start + timedelta(days=6)
            wkey = f"{week_start.isoformat()}|{week_end.isoformat()}"

            for h in adds:
                weekly[wkey][0] += 1
                del_times = deletions.get((rel_path, h))
                if del_times:
                    # Check if deleted strictly after dt and within horizon
                    cutoff = dt + delta
                    if any(dt < d_dt <= cutoff for d_dt in del_times):
                        weekly[wkey][1] += 1

        for wkey, (added, churned) in weekly.items():
            w_start, w_end = wkey.split("|")
            churn_rate = (churned / added) if added > 0 else 0.0
            survival_rate = max(0.0, 1.0 - churn_rate)
            conn.execute(
                """
                INSERT INTO git_churn(
                    repo_key, measured_at, horizon_days, window_start, window_end,
                    prod_lines_added, prod_lines_churned, churn_rate, survival_rate
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_key, horizon_days, window_end) DO UPDATE SET
                    measured_at = excluded.measured_at,
                    prod_lines_added = excluded.prod_lines_added,
                    prod_lines_churned = excluded.prod_lines_churned,
                    churn_rate = excluded.churn_rate,
                    survival_rate = excluded.survival_rate
                """,
                (repo_key, now_utc, horizon, w_start, w_end, added, churned, churn_rate, survival_rate),
            )
            rows_written += 1

    return rows_written


def _evaluate_written_line_survival(
    conn: sqlite3.Connection,
    cfg: ClauditConfig,
    repo_root: Path,
    repo_key: str,
) -> tuple[int, int]:
    """Compare Claude-written lines against current HEAD to measure exact code survival."""
    repo_cfg = cfg.repo_config_for(repo_key, repo_root)

    # Fetch distinct rel_paths that Claude wrote to in this repo on this machine
    rel_paths = [
        r["rel_path"]
        for r in conn.execute(
            """
            SELECT DISTINCT rel_path
            FROM written_lines
            WHERE machine_id = ? AND repo_key = ? AND rel_path IS NOT NULL AND is_temp = 0
            """,
            (cfg.machine_id, repo_key),
        )
    ]
    if not rel_paths:
        return 0, 0

    head_hashes_by_file: dict[str, set[str]] = {}
    never_committed_files: set[str] = set()

    for rel in rel_paths:
        # Read file at HEAD via `git show HEAD:<rel>` (works cleanly even if working tree is dirty)
        res = _run_git(repo_root, ["show", f"HEAD:{rel}"], timeout=10)
        if res.returncode == 0:
            stats = analyze_code_text(res.stdout, rel, cfg, repo_cfg)
            head_hashes_by_file[rel] = {hash_code_line(ln) for ln in stats.normalized_code_lines}
        else:
            # File is not at HEAD — check if it exists in working tree or was ever committed
            disk_path = repo_root / rel
            if disk_path.is_file():
                try:
                    stats = analyze_code_text(
                        disk_path.read_text(encoding="utf-8", errors="replace"), rel, cfg, repo_cfg
                    )
                    head_hashes_by_file[rel] = {hash_code_line(ln) for ln in stats.normalized_code_lines}
                except Exception:
                    head_hashes_by_file[rel] = set()
            else:
                head_hashes_by_file[rel] = set()
                # Check if file ever existed in git history; if not, it was throwaway/uncommitted!
                hist = _run_git(repo_root, ["log", "-n", "1", "--format=%H", "--", rel], timeout=10)
                if hist.returncode == 0 and not hist.stdout.strip():
                    never_committed_files.add(rel)

    checked = 0
    survived = 0
    updates: list[tuple[int, int, str, str, str, int]] = []

    rows = conn.execute(
        """
        SELECT session_id, tool_use_id, line_index, rel_path, line_hash, is_temp
        FROM written_lines
        WHERE machine_id = ? AND repo_key = ? AND rel_path IS NOT NULL
        """,
        (cfg.machine_id, repo_key),
    ).fetchall()

    for row in rows:
        rel = row["rel_path"]
        is_tmp = row["is_temp"]
        if rel in never_committed_files:
            is_tmp = 1
            surv = 0
        else:
            surv = 1 if row["line_hash"] in head_hashes_by_file.get(rel, set()) else 0
            if not is_tmp:
                checked += 1
                survived += surv
        updates.append(
            (surv, is_tmp, cfg.machine_id, row["session_id"], row["tool_use_id"], row["line_index"])
        )

    if updates:
        conn.executemany(
            """
            UPDATE written_lines
            SET survived_head = ?, is_temp = ?
            WHERE machine_id = ? AND session_id = ? AND tool_use_id = ? AND line_index = ?
            """,
            updates,
        )

    return checked, survived


def ingest_git_repos(
    db: Database,
    cfg: ClauditConfig,
    *,
    since_days: int = 180,
    max_commits: int = 1500,
) -> GitIngestStats:
    """Scan all auto-discovered local git repositories for commits, churn, and code survival."""
    stats = GitIngestStats()

    with db.transaction() as conn:
        checkouts = conn.execute(
            """
            SELECT root_path, repo_key, last_scanned_commit
            FROM repo_checkouts
            WHERE machine_id = ?
            """,
            (cfg.machine_id,),
        ).fetchall()

        for row in checkouts:
            root = Path(row["root_path"])
            repo_key = row["repo_key"]
            last_sha = row["last_scanned_commit"]
            if not root.is_dir() or not (root / ".git").exists():
                continue

            try:
                c_count, head_sha, churn_events = _scan_repo_commits(
                    conn,
                    cfg,
                    root,
                    repo_key,
                    last_sha,
                    max_commits=max_commits,
                    since_days=since_days,
                )
                stats.commits_ingested += c_count
                stats.repos_scanned += 1

                if churn_events:
                    w_cnt = _compute_git_churn(conn, repo_key, churn_events, cfg.survival_horizons_days)
                    stats.churn_windows_computed += w_cnt

                checked, survived = _evaluate_written_line_survival(conn, cfg, root, repo_key)
                stats.written_lines_checked += checked
                stats.written_lines_survived += survived

                conn.execute(
                    """
                    UPDATE repo_checkouts
                    SET last_scanned_commit = ?, last_scanned_at = ?
                    WHERE machine_id = ? AND root_path = ?
                    """,
                    (head_sha, utc_now_iso(), cfg.machine_id, str(root)),
                )
            except Exception as exc:
                stats.errors.append(f"{repo_key} ({root}): {exc}")

    return stats
