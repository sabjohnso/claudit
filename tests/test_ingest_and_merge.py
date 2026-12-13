"""End-to-end tests for Claude log ingestion, git survival/churn, collectors, multi-machine merge, and server API."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

from fastapi.testclient import TestClient

from claudit.analytics import QueryFilter, get_breakdowns, get_correlations, get_overview, get_timeseries
from claudit.collectors import get_collector_status, install_collectors, uninstall_collectors
from claudit.config import ClauditConfig
from claudit.db import Database, normalize_git_remote
from claudit.ingest_claude import ingest_claude_logs
from claudit.ingest_git import ingest_git_repos
from claudit.server import create_app
from claudit.sync_merge import create_consistent_snapshot_bytes, merge_databases


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _init_sample_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "remote", "add", "origin", "git@github.com:example/demo.git")

    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "core.py").write_text(
        "# initial\ndef compute(x):\n    return x * 2\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_core.py").write_text(
        "from src.core import compute\ndef test_compute():\n    assert compute(2) == 4\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")


def _write_jsonl(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def test_normalize_git_remote() -> None:
    assert normalize_git_remote("git@github.com:sabjohnso/9s.git") == "github.com/sabjohnso/9s"
    assert normalize_git_remote("https://github.com/sabjohnso/9s.git") == "github.com/sabjohnso/9s"


def test_end_to_end_ingest_git_merge_and_api(tmp_path: Path) -> None:
    repo = tmp_path / "demo"
    _init_sample_repo(repo)

    claude_dir = tmp_path / "claude_a"
    events_dir = tmp_path / "events_a"
    db_a_path = tmp_path / "machine_a.db"

    # Write installed_plugins.json & settings.json
    (claude_dir / "plugins").mkdir(parents=True)
    (claude_dir / "plugins" / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "global@unshittify": [
                        {
                            "scope": "user",
                            "version": "0.10.1",
                            "lastUpdated": "2026-12-01T10:00:00Z",
                            "gitCommitSha": "abcdef1234567890",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (claude_dir / "settings.json").write_text(
        json.dumps({"model": "opus", "enabledPlugins": {"global@unshittify": True}}),
        encoding="utf-8",
    )

    # Create a session JSONL testing:
    # 1. Multi-block requestId deduplication + usage.iterations fallback when top-level is 0
    # 2. Write to prod file (some lines survive, some overwritten later)
    # 3. Write to temp script that gets rm'd in Bash -> reclassified as temp_lines!
    # 4. Inline Bash heredoc temp script
    session_id = "sess-1111"
    proj_dir = claude_dir / "projects" / "-tmp-demo"
    entries = [
        {
            "type": "user",
            "cwd": str(repo),
            "sessionId": session_id,
            "version": "2.1.345",
            "gitBranch": "main",
            "timestamp": "2026-12-10T10:00:00Z",
            "message": {"role": "user", "content": "Add helper and test it"},
        },
        # Duplicate requestId with top-level 0 and iterations populated
        {
            "type": "assistant",
            "requestId": "req_001",
            "cwd": str(repo),
            "sessionId": session_id,
            "version": "2.1.345",
            "effort": "medium",
            "timestamp": "2026-12-10T10:00:05Z",
            "message": {
                "id": "msg_001",
                "model": "claude-opus-5-5",
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "output_tokens_details": {"thinking_tokens": 200},
                    "iterations": [
                        {
                            "input_tokens": 100,
                            "output_tokens": 500,
                            "cache_read_input_tokens": 10000,
                            "cache_creation_input_tokens": 1000,
                        }
                    ],
                },
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_edit_1",
                        "name": "Edit",
                        "input": {
                            "file_path": str(repo / "src" / "core.py"),
                            "old_string": "def compute(x):\n    return x * 2",
                            "new_string": "def compute(x):\n    return x * 2\n\ndef helper(y):\n    # doc comment\n    return y + 1",
                        },
                    }
                ],
            },
        },
        # Second block for same req_001 (must NOT double count tokens!)
        {
            "type": "assistant",
            "requestId": "req_001",
            "cwd": str(repo),
            "sessionId": session_id,
            "version": "2.1.345",
            "effort": "medium",
            "timestamp": "2026-12-10T10:00:06Z",
            "message": {
                "id": "msg_001",
                "model": "claude-opus-5-5",
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 500,
                    "cache_read_input_tokens": 10000,
                    "cache_creation_input_tokens": 1000,
                    "output_tokens_details": {"thinking_tokens": 200},
                },
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_write_temp",
                        "name": "Write",
                        "input": {
                            "file_path": str(repo / "debug_throwaway.py"),
                            "content": "import sys\nprint('debug')\n",
                        },
                    },
                    {
                        "type": "tool_use",
                        "id": "tu_bash_rm",
                        "name": "Bash",
                        "input": {
                            "command": "python3 - <<'EOF'\nprint('inline check')\nEOF\nrm -f debug_throwaway.py",
                        },
                    },
                ],
            },
        },
    ]
    _write_jsonl(proj_dir / f"{session_id}.jsonl", entries)

    # Subagent transcript under same session
    sub_entries = [
        {
            "type": "assistant",
            "requestId": "req_sub_001",
            "cwd": str(repo),
            "version": "2.1.345",
            "timestamp": "2026-12-10T10:01:00Z",
            "message": {
                "model": "claude-sonnet-5",
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 50,
                    "output_tokens": 250,
                    "cache_read_input_tokens": 2000,
                    "cache_creation_input_tokens": 0,
                },
                "content": [{"type": "text", "text": "Done checking."}],
            },
        }
    ]
    _write_jsonl(proj_dir / session_id / "subagents" / "agent-abc123.jsonl", sub_entries)

    # Collector rate-limit events
    _write_jsonl(
        events_dir / "rate_limits.jsonl",
        [
            {
                "sampled_at": "2026-12-10T10:00:00Z",
                "machine_id": "machine-a",
                "session_id": session_id,
                "cwd": str(repo),
                "model": "claude-opus-5-5",
                "context_used_pct": 12.0,
                "five_hour_pct": 10.0,
                "five_hour_resets_at": 1796900000,
                "seven_day_pct": 20.0,
                "seven_day_resets_at": 1797400000,
            },
            {
                "sampled_at": "2026-12-10T10:05:00Z",
                "machine_id": "machine-a",
                "session_id": session_id,
                "cwd": str(repo),
                "model": "claude-opus-5-5",
                "context_used_pct": 25.0,
                "five_hour_pct": 18.0,
                "five_hour_resets_at": 1796900000,
                "seven_day_pct": 22.0,
                "seven_day_resets_at": 1797400000,
            },
        ],
    )

    # Commit the helper change in git so written_lines survive at HEAD
    (repo / "src" / "core.py").write_text(
        "# initial\ndef compute(x):\n    return x * 2\n\ndef helper(y):\n    return y + 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/core.py")
    _git(repo, "commit", "-m", "Add helper\n\nCo-Authored-By: Claude <noreply@anthropic.com>")

    cfg_a = ClauditConfig(
        machine_id="machine-a",
        db_path=db_a_path,
        claude_dir=claude_dir,
        events_dir=events_dir,
    )
    db_a = Database(db_a_path)
    c_stats = ingest_claude_logs(db_a, cfg_a)
    assert c_stats.files_ingested == 2  # main + subagent
    assert c_stats.api_calls_upserted == 2  # req_001 deduplicated + req_sub_001
    assert c_stats.rate_limit_samples_upserted == 2

    # Incremental second run should skip all files
    c_stats_2 = ingest_claude_logs(db_a, cfg_a)
    assert c_stats_2.files_ingested == 0
    assert c_stats_2.files_skipped == 2

    g_stats = ingest_git_repos(db_a, cfg_a)
    assert g_stats.repos_scanned == 1
    assert g_stats.commits_ingested == 2
    assert g_stats.written_lines_checked == 2  # `def helper(y):` and `return y + 1`
    assert g_stats.written_lines_survived == 2

    ov = get_overview(db_a)
    # Exact token deduplication check: 100+50=150 input, 500+250=750 output (NOT double counted!)
    assert ov["tokens"]["input"] == 150
    assert ov["tokens"]["output"] == 750
    assert ov["tokens"]["thinking"] == 200
    assert ov["tokens"]["cache_read"] == 12000
    assert ov["code"]["prod_lines_written"] == 2
    # debug_throwaway.py (2 lines, created & deleted) + inline heredoc (1 line) = 3 temp lines!
    assert ov["code"]["temp_lines_written"] == 3
    assert ov["churn"]["claude_survival_rate"] == 1.0
    assert ov["rate_limits"]["total_5h_delta_pct"] == 8.0
    assert ov["rate_limits"]["total_7d_delta_pct"] == 2.0

    # Test multi-machine merge + remote HTTP /api/ingest
    central_db_path = tmp_path / "central.db"
    central_db = Database(central_db_path)
    m_stats = merge_databases(central_db, [db_a_path])
    assert m_stats.sources_merged == 1
    # Merging again must be idempotent
    merge_databases(central_db, [db_a_path])
    ov_central = get_overview(central_db)
    assert ov_central["tokens"]["output"] == 750

    # Test FastAPI server & token-protected /api/ingest
    app = create_app(central_db_path, ingest_token="secret-tok")
    client = TestClient(app)

    assert client.get("/").status_code == 200
    assert client.get("/api/health").json()["status"] == "ok"
    assert client.get("/api/overview").json()["tokens"]["output"] == 750
    assert len(client.get("/api/timeseries").json()["series"]) >= 1
    assert client.get("/api/correlations").status_code == 200
    assert client.get("/api/plugins").status_code == 200
    assert len(client.get("/api/breakdowns").json()["by_machine"]) == 1

    # Unauthorized ingest rejected
    snap = create_consistent_snapshot_bytes(db_a)
    r_unauth = client.post("/api/ingest", content=snap, headers={"Content-Encoding": "gzip"})
    assert r_unauth.status_code == 401

    # Authorized ingest accepted & idempotent
    r_ok = client.post(
        "/api/ingest",
        content=snap,
        headers={"Content-Encoding": "gzip", "Authorization": "Bearer secret-tok"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "merged"
    assert client.get("/api/overview").json()["tokens"]["output"] == 750


def test_collectors_install_and_uninstall_roundtrip(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude"
    events_dir = tmp_path / "share" / "events"
    claude_dir.mkdir(parents=True)
    orig_settings = {
        "statusLine": {"type": "command", "command": "bash ~/.claude/statusline-command.sh"},
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]},
    }
    (claude_dir / "settings.json").write_text(json.dumps(orig_settings, indent=2), encoding="utf-8")

    cfg = ClauditConfig(machine_id="test-box", claude_dir=claude_dir, events_dir=events_dir)
    assert get_collector_status(cfg).statusline_installed is False

    install_collectors(cfg)
    st = get_collector_status(cfg)
    assert st.statusline_installed is True
    assert st.session_hook_installed is True
    assert (claude_dir / "settings.json.bak-claudit").is_file()

    # Existing Stop hook preserved
    installed_settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    assert "Stop" in installed_settings["hooks"]
    assert "SessionStart" in installed_settings["hooks"]

    # Clean uninstall restores original statusLine and keeps Stop hook
    uninstall_collectors(cfg)
    restored = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    assert restored["statusLine"]["command"] == "bash ~/.claude/statusline-command.sh"
    assert "SessionStart" not in restored["hooks"]
    assert "Stop" in restored["hooks"]
