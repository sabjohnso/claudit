"""Targeted tests for analytics, collectors, sync/merge, server errors, code_metrics, and db."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from fastapi.testclient import TestClient
import httpx
import pytest

from claudit.analytics import (
    QueryFilter,
    _pearson,
    get_breakdowns,
    get_correlations,
    get_filter_options,
    get_overview,
    get_plugin_impact,
    get_timeseries,
)
from claudit.code_metrics import (
    analyze_bash_command,
    analyze_code_text,
    classify_path,
    resolve_language,
)
from claudit.collectors import (
    get_collector_status,
    install_collectors,
    uninstall_collectors,
)
from claudit.config import ClauditConfig, LanguageOverride, RepoConfig
from claudit.db import Database, normalize_git_remote, resolve_git_repo
from claudit.ingest_claude import ingest_claude_logs
from claudit.server import create_app
from claudit.sync_merge import merge_databases, push_to_remote


def test_code_metrics_edge_cases() -> None:
    # Empty text & unknown plain text
    assert analyze_code_text("", "foo.py").total_lines == 0
    plain = analyze_code_text("hello\n\nworld\n", "notes.unknownext")
    assert plain.code_lines == 2
    assert plain.comment_or_blank_lines == 1

    # Filename-based languages
    assert resolve_language("CMakeLists.txt") is not None
    assert resolve_language("Makefile") is not None

    # Custom language override precedence (repo > global)
    cfg = ClauditConfig(custom_languages={".weird": LanguageOverride(line_comment="@@")})
    rc = RepoConfig(
        ignore_patterns=[r"^generated/"],
        extra_code_extensions=[".weird"],
        language_overrides={".weird": LanguageOverride(line_comment="!!")},
    )
    assert resolve_language("a.weird", cfg, None) is not None
    assert analyze_code_text("@@ c\ncode\n", "a.weird", cfg, None).code_lines == 1
    assert analyze_code_text("!! c\ncode\n", "a.weird", cfg, rc).code_lines == 1
    assert classify_path("/repo/generated/out.py", cfg, rc, Path("/repo")) == "other"
    assert classify_path("/repo/README", cfg, None, Path("/repo")) == "doc"
    assert classify_path("/repo/blob.bin", cfg, None, Path("/repo")) == "other"
    assert classify_path("/repo/.claude/scratch.sh", cfg, None, Path("/repo")) == "temp"

    # Python non-docstring triple-quoted string + escaped quotes
    py_src = 'x = """line1\nline2"""\ny = "a \\"quoted\\" # string"\n'
    py_stats = analyze_code_text(py_src, "app.py")
    assert py_stats.code_lines == 3

    # Bash edge cases
    assert analyze_bash_command("").is_temp_script is False
    tmp_hd = "cat <<'EOF' > /tmp/check.py\nprint(1)\nEOF\n"
    res_tmp = analyze_bash_command(tmp_hd)
    assert res_tmp.is_temp_script is True
    assert res_tmp.reason == "bash_heredoc_tmp"

    assert analyze_bash_command("node -e 'console.log(123456789)'").temp_lines == 1
    assert analyze_bash_command("racket -e '(displayln 123456789)'").temp_lines == 1
    assert analyze_bash_command("python3 -c 'x=1'").is_temp_script is False  # trivial < 12 chars


def test_db_resolve_and_rollback(tmp_path: Path) -> None:
    assert normalize_git_remote("plain-remote") == "plain-remote"
    assert resolve_git_repo(tmp_path / "does-not-exist", "m1") == (None, None, None, None)

    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    assert resolve_git_repo(non_git, "m1") == (None, None, None, None)

    # Local-only git repo (no origin remote)
    local_repo = tmp_path / "local_only"
    local_repo.mkdir()
    subprocess.run(["git", "-C", str(local_repo), "init"], check=True, capture_output=True)
    root, rkey, disp, rem = resolve_git_repo(local_repo, "box-z")
    assert root == local_repo.resolve()
    assert rkey == f"local:box-z:{local_repo.resolve()}"
    assert disp == "local_only"
    assert rem is None

    # Transaction rollback on exception
    db = Database(tmp_path / "rb.db")
    with pytest.raises(RuntimeError), db.transaction() as conn:
        conn.execute(
            "INSERT INTO repos(repo_key, display_name) VALUES ('k1', 'd1')",
        )
        raise RuntimeError("boom")
    with db.transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM repos").fetchone()[0] == 0


def test_collectors_edge_cases_and_hook_execution(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude"
    events_dir = tmp_path / "share" / "events"
    (claude_dir / "plugins").mkdir(parents=True)
    (claude_dir / "CLAUDE.md").write_text("# Instructions\n", encoding="utf-8")
    (claude_dir / "settings.json").write_text(
        json.dumps({"model": "opus", "enabledPlugins": {"demo@mp": True}}),
        encoding="utf-8",
    )
    (claude_dir / "plugins" / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "demo@mp": [
                        {
                            "scope": "user",
                            "version": "2.0.0",
                            "gitCommitSha": "deadbeef",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = ClauditConfig(machine_id="hook-box", claude_dir=claude_dir, events_dir=events_dir)

    # Install when no prior statusLine existed, then re-install idempotently
    install_collectors(cfg)
    install_collectors(cfg)
    st = get_collector_status(cfg)
    assert st.statusline_installed is True
    assert st.session_hook_installed is True

    # Execute the generated SessionStart hook script and verify it logs valid JSONL
    hook_in = json.dumps({"session_id": "s-hook-1", "cwd": str(tmp_path), "version": "2.1.350"})
    res = subprocess.run(
        [sys.executable, str(st.session_hook_script)],
        input=hook_in,
        text=True,
        capture_output=True,
        check=True,
    )
    assert res.returncode == 0
    env_file = events_dir / "session_env.jsonl"
    assert env_file.is_file()
    logged = json.loads(env_file.read_text(encoding="utf-8").splitlines()[0])
    assert logged["session_id"] == "s-hook-1"
    assert logged["plugins"][0]["plugin_id"] == "demo@mp"
    assert logged["claude_md_sha256"] is not None

    # Ingest the logged session_env.jsonl into SQLite via ingest_claude_logs
    db = Database(tmp_path / "hook.db")
    ingest_stats = ingest_claude_logs(db, cfg)
    assert ingest_stats.plugin_snapshots_upserted >= 1

    # Uninstall when no prior statusLine existed removes statusLine key cleanly
    uninstall_collectors(cfg)
    after = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    assert "statusLine" not in after
    assert "SessionStart" not in after.get("hooks", {})


def test_analytics_filters_buckets_rate_limit_resets_and_multi_era(tmp_path: Path) -> None:
    db = Database(tmp_path / "analytics.db")
    db.register_machine("m1")
    db.register_machine("m2")

    with db.transaction() as conn:
        conn.execute("INSERT INTO repos(repo_key, display_name) VALUES ('r/one', 'one')")
        conn.execute("INSERT INTO repos(repo_key, display_name) VALUES ('r/two', 'two')")

        # Seed 4 sessions across two machines, two repos, two models, multiple dates
        sessions_data = [
            ("m1", "s1", "r/one", "2026-11-01T10:00:00Z", "2.1.300", "claude-opus-5-5", 100, 300, 10, 5),
            ("m1", "s2", "r/one", "2026-11-10T10:00:00Z", "2.1.310", "claude-opus-5-5", 200, 600, 20, 8),
            ("m2", "s3", "r/two", "2026-12-01T10:00:00Z", "2.1.320", "claude-sonnet-5", 300, 900, 30, 12),
            ("m2", "s4", "r/two", "2026-12-08T10:00:00Z", "2.1.320", "claude-sonnet-5", 400, 1200, 40, 15),
        ]
        for mid, sid, rk, ts, ver, model, inp, out, prod, temp in sessions_data:
            conn.execute(
                """
                INSERT INTO sessions(machine_id, session_id, repo_key, claude_version, started_at, ended_at, duration_s)
                VALUES (?, ?, ?, ?, ?, ?, 600)
                """,
                (mid, sid, rk, ver, ts, ts),
            )
            conn.execute(
                """
                INSERT INTO api_calls(
                    machine_id, session_id, request_id, timestamp, model, effort,
                    input_tokens, output_tokens, thinking_tokens, cache_read_tokens,
                    cache_creation_tokens, claude_version
                ) VALUES (?, ?, ?, ?, ?, 'medium', ?, ?, ?, 2000, 200, ?)
                """,
                (mid, sid, f"req_{sid}", ts, model, inp, out, out // 3, ver),
            )
            conn.execute(
                """
                INSERT INTO tool_events(
                    machine_id, session_id, tool_use_id, timestamp, tool_name,
                    lines_total, prod_lines, test_lines, temp_lines, is_temp_script, temp_reason
                ) VALUES (?, ?, ?, ?, 'Write', ?, ?, 5, ?, 1, 'temp_path')
                """,
                (mid, sid, f"tu_{sid}", ts, prod + temp + 5, prod, temp),
            )
            conn.execute(
                """
                INSERT INTO written_lines(
                    machine_id, session_id, tool_use_id, line_index, timestamp,
                    repo_key, rel_path, file_category, line_hash, is_temp, survived_head
                ) VALUES (?, ?, ?, 0, ?, ?, 'a.py', 'prod', 'h1', 0, 1)
                """,
                (mid, sid, f"tu_{sid}", ts, rk),
            )

        # Two plugin eras
        conn.execute(
            """
            INSERT INTO plugin_snapshots(machine_id, snapshot_at, plugin_id, version, enabled, source)
            VALUES ('m1', '2026-11-01T09:00:00Z', 'global@u', '0.1.0', 1, 'hook'),
                   ('m1', '2026-12-01T09:00:00Z', 'global@u', '0.2.0', 1, 'hook')
            """
        )

        # Rate-limit samples testing same-window increase, flat/decrease, AND window reset rollover!
        rl_samples = [
            ("m1", "2026-11-01T10:00:00Z", "s1", "r/one", 10.0, 1000, 20.0, 5000, 15.0),
            ("m1", "2026-11-01T10:10:00Z", "s1", "r/one", 25.0, 1000, 25.0, 5000, 30.0),  # +15, +5
            ("m1", "2026-11-01T10:20:00Z", "s1", "r/one", 25.0, 1000, 24.0, 5000, 35.0),  # +0, +0
            # New 5h and 7d reset windows started (resets_at jumped) -> delta = new value (12, 8)
            ("m1", "2026-11-10T10:00:00Z", "s2", "r/one", 12.0, 9000, 8.0, 50000, 20.0),
        ]
        conn.executemany(
            """
            INSERT INTO rate_limit_samples(
                machine_id, sampled_at, session_id, repo_key,
                five_hour_pct, five_hour_resets_at, seven_day_pct, seven_day_resets_at, context_used_pct
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rl_samples,
        )

        conn.execute(
            """
            INSERT INTO git_churn(
                repo_key, measured_at, horizon_days, window_start, window_end,
                prod_lines_added, prod_lines_churned, churn_rate, survival_rate
            ) VALUES ('r/one', '2026-12-10T00:00:00Z', 7, '2026-11-01', '2026-11-07', 100, 10, 0.1, 0.9)
            """
        )

    opts = get_filter_options(db)
    assert len(opts["machines"]) == 2
    assert len(opts["repos"]) == 2
    assert len(opts["models"]) == 2

    # Filtered overview
    flt = QueryFilter(
        machines=["m1"],
        repos=["r/one"],
        models=["claude-opus-5-5"],
        since="2026-11-01",
        until="2026-11-30",
    )
    ov = get_overview(db, flt)
    assert ov["sessions"] == 2
    assert ov["rate_limits"]["total_5h_delta_pct"] == 27.0  # 15 + 12 after rollover
    assert ov["rate_limits"]["total_7d_delta_pct"] == 13.0  # 5 + 8 after rollover
    assert ov["churn"]["git_churn_7d"] == 0.1

    # Weekly, monthly, and invalid-bucket fallback timeseries
    ts_w = get_timeseries(db, bucket="week")
    ts_m = get_timeseries(db, bucket="month")
    ts_bad = get_timeseries(db, bucket="invalid")
    assert ts_w["bucket"] == "week"
    assert ts_m["bucket"] == "month"
    assert ts_bad["bucket"] == "day"
    assert len(ts_m["series"]) == 2

    # Day and session correlations (n=4 -> Pearson r computed!)
    corr_day = get_correlations(db, granularity="day")
    corr_sess = get_correlations(db, granularity="session")
    assert len(corr_day["correlations"]) > 0
    assert len(corr_sess["correlations"]) > 0
    assert _pearson([1.0, 2.0], [1.0, 2.0]) is None
    assert _pearson([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None

    # Multi-era plugin impact
    plug = get_plugin_impact(db, QueryFilter(machines=["m1"]))
    assert len(plug["eras"]) == 2

    # Breakdowns
    bd = get_breakdowns(db, flt)
    assert len(bd["by_repo"]) == 1
    assert len(bd["temp_reasons"]) == 1


def test_merge_errors_http_push_and_server_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = Database(tmp_path / "target.db")
    # Self-merge is a no-op
    assert merge_databases(target, [target.path]).sources_merged == 0

    # Missing file raises FileNotFoundError
    with pytest.raises(FileNotFoundError):
        merge_databases(target, [tmp_path / "missing.db"])

    # SQLite file without claudit tables raises ValueError
    bogus_db = tmp_path / "bogus.db"
    conn = sqlite3.connect(bogus_db)
    conn.execute("CREATE TABLE other(x INT)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError):
        merge_databases(target, [bogus_db])

    # Server error handling on /api/ingest
    app = create_app(target.path, ingest_token="tok")
    client = TestClient(app)
    hdr = {"Authorization": "Bearer tok"}
    assert client.post("/api/ingest", content=b"", headers=hdr).status_code == 400
    assert (
        client.post(
            "/api/ingest",
            content=b"not-gzip",
            headers={**hdr, "Content-Encoding": "gzip"},
        ).status_code
        == 400
    )
    assert client.post("/api/ingest", content=b"not-sqlite-header", headers=hdr).status_code == 400
    assert (
        client.post(
            "/api/ingest",
            content=gzip.compress(bogus_db.read_bytes()),
            headers={**hdr, "Content-Encoding": "gzip"},
        ).status_code
        == 400
    )
    assert client.get("/api/filters").status_code == 200

    # Test push_to_remote via httpx.MockTransport
    src_db = Database(tmp_path / "src.db")
    src_db.register_machine("remote-laptop")
    received: dict[str, object] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        received["auth"] = request.headers.get("Authorization")
        received["encoding"] = request.headers.get("Content-Encoding")
        r = client.post(
            "/api/ingest",
            content=request.content,
            headers={
                "Authorization": request.headers.get("Authorization", ""),
                "Content-Encoding": request.headers.get("Content-Encoding", ""),
            },
        )
        return httpx.Response(r.status_code, json=r.json())

    orig_client = httpx.Client

    def _mock_client(*args: object, **kwargs: object) -> httpx.Client:
        return orig_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr("claudit.sync_merge.httpx.Client", _mock_client)
    res = push_to_remote(src_db, "http://central.test:8420", token="tok")
    assert res["status"] == "merged"
    assert res["uploaded_bytes"] > 0
    assert received["auth"] == "Bearer tok"
    assert received["encoding"] == "gzip"
