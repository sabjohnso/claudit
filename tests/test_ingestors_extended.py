"""Extended tests for Claude Code log ingestion and Git survival/churn edge cases."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

from claudit.analytics import get_overview
from claudit.config import ClauditConfig
from claudit.db import Database
from claudit.ingest_claude import _detect_subagent_path, ingest_claude_logs
from claudit.ingest_git import ingest_git_repos


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def test_detect_subagent_nested_workflows() -> None:
    p1 = Path("/home/u/.claude/projects/-repo/sess-1/subagents/agent-aaa.jsonl")
    assert _detect_subagent_path(p1) == (True, "agent-aaa", "sess-1")

    p2 = Path("/home/u/.claude/projects/-repo/sess-1/subagents/workflows/wf_999/agent-bbb.jsonl")
    assert _detect_subagent_path(p2) == (True, "agent-bbb", "sess-1")

    p3 = Path("/home/u/.claude/projects/-repo/sess-1.jsonl")
    assert _detect_subagent_path(p3) == (False, None, "sess-1")


def test_claude_ingest_tool_variants_compactions_errors_and_cache(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "config", "user.email", "dev@example.com")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    claude_dir = tmp_path / "claude"
    claude_dir.mkdir(parents=True)
    events_dir = tmp_path / "events"
    (claude_dir / "CLAUDE.md").write_text("# rules\n", encoding="utf-8")
    (claude_dir / "settings.json").write_text(
        json.dumps({"model": "opus", "enabledPlugins": {"foo@mp": True}}),
        encoding="utf-8",
    )
    # Historical plugin cache directory
    (claude_dir / "plugins" / "cache" / "mp" / "foo" / "0.1.0").mkdir(parents=True)
    (claude_dir / "plugins" / "cache" / "mp" / "foo" / "0.2.0").mkdir(parents=True)

    proj_dir = claude_dir / "projects" / "-proj"
    proj_dir.mkdir(parents=True)
    sid = "sess-rich"

    raw_lines = [
        # Ignored non-target entries + malformed JSON line
        "{broken json",
        json.dumps({"type": "api-request", "payload": "big"}),
        json.dumps({"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-10T10:00:00Z"}),
        json.dumps({"type": "summary", "timestamp": "2026-12-10T10:00:01Z"}),
        json.dumps(
            {
                "type": "user",
                "cwd": str(repo),
                "sessionId": sid,
                "version": "2.1.345",
                "gitBranch": "feature/x",
                "attributionPlugin": "foo@mp",
                "attributionSkill": "review",
                "timestamp": "2026-12-10T10:00:02Z",
                "message": {"role": "user", "content": "Do edits"},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "requestId": "req_rich_1",
                "cwd": str(repo),
                "sessionId": sid,
                "version": "2.1.345",
                "timestamp": "2026-12-10T10:00:10Z",
                "message": {
                    "model": "claude-opus-5-5",
                    "stop_reason": "tool_use",
                    "usage": {
                        "input_tokens": 50,
                        "output_tokens": 120,
                        "cache_read_input_tokens": 500,
                        "cache_creation_input_tokens": 100,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 20,
                            "ephemeral_1h_input_tokens": 80,
                        },
                    },
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_multi",
                            "name": "MultiEdit",
                            "input": {
                                "file_path": str(repo / "src" / "a.py"),
                                "edits": [
                                    {"old_string": "x = 1", "new_string": "x = 1\ny = 2"},
                                    {"old_string": "y = 2", "new_string": "y = 2\nz = 3"},
                                ],
                            },
                        },
                        {
                            "type": "tool_use",
                            "id": "tu_nb",
                            "name": "NotebookEdit",
                            "input": {
                                "notebook_path": str(repo / "tests" / "test_nb.py"),
                                "new_source": "def test_ok():\n    assert True\n",
                            },
                        },
                        {
                            "type": "tool_use",
                            "id": "tu_doc",
                            "name": "Write",
                            "input": {
                                "file_path": str(repo / "README.md"),
                                "content": "# Title\nHello\n",
                            },
                        },
                        {
                            "type": "tool_use",
                            "id": "tu_cfg",
                            "name": "Write",
                            "input": {
                                "file_path": str(repo / "settings.toml"),
                                "content": "a = 1\n",
                            },
                        },
                        {
                            "type": "tool_use",
                            "id": "tu_tmp_write",
                            "name": "Write",
                            "input": {
                                "file_path": "/tmp/one_off_check.py",
                                "content": "print('temp')\n",
                            },
                        },
                        {
                            "type": "tool_use",
                            "id": "tu_read",
                            "name": "Read",
                            "input": {"file_path": str(repo / "src" / "a.py")},
                        },
                        {
                            "type": "tool_use",
                            "id": "tu_fail_bash",
                            "name": "Bash",
                            "input": {"command": "pytest"},
                        },
                    ],
                },
            }
        ),
        # Successful tool_result (fast-skipped by pre-filter)
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-12-10T10:00:11Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "tu_read", "content": "x = 1"}],
                },
            }
        ),
        # Failed tool_result (must be parsed to mark is_error=1!)
        json.dumps(
            {
                "type": "user",
                "timestamp": "2026-12-10T10:00:12Z",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_fail_bash",
                            "is_error": True,
                            "content": "Exit code 1",
                        }
                    ],
                },
            }
        ),
    ]
    (proj_dir / f"{sid}.jsonl").write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    # Nested workflow subagent file
    wf_sub = proj_dir / sid / "subagents" / "workflows" / "wf_1" / "agent-w1.jsonl"
    wf_sub.parent.mkdir(parents=True)
    wf_sub.write_text(
        json.dumps(
            {
                "type": "assistant",
                "requestId": "req_wf_1",
                "cwd": str(repo),
                "timestamp": "2026-12-10T10:00:15Z",
                "message": {
                    "model": "claude-haiku-5-5",
                    "usage": {"input_tokens": 10, "output_tokens": 20},
                    "content": [{"type": "text", "text": "ok"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # Nested-format rate_limits.jsonl (raw Claude statusLine schema)
    events_dir.mkdir(parents=True)
    (events_dir / "rate_limits.jsonl").write_text(
        json.dumps(
            {
                "timestamp": "2026-12-10T10:00:15Z",
                "session_id": sid,
                "workspace": {"current_dir": str(repo)},
                "model": {"display_name": "Opus"},
                "context_window": {"used_percentage": 42.0},
                "rate_limits": {
                    "five_hour": {"used_percentage": 15.0, "resets_at": 1796900000},
                    "seven_day": {"used_percentage": 30.0, "resets_at": 1797400000},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = ClauditConfig(
        machine_id="ext-box",
        db_path=tmp_path / "ext.db",
        claude_dir=claude_dir,
        events_dir=events_dir,
    )
    db = Database(cfg.db_path)
    progress_calls: list[tuple[int, int]] = []
    stats = ingest_claude_logs(db, cfg, progress_cb=lambda d, t: progress_calls.append((d, t)))
    assert stats.files_ingested == 2
    assert len(progress_calls) >= 1

    ov = get_overview(db)
    assert ov["compactions"] == 2  # compact_boundary + summary
    assert ov["code"]["prod_lines_written"] == 2  # y=2, z=3 from MultiEdit
    assert ov["code"]["test_lines_written"] == 2  # NotebookEdit
    assert ov["code"]["doc_lines_written"] == 2
    assert ov["code"]["config_lines_written"] == 1
    assert ov["code"]["temp_lines_written"] == 1  # /tmp/one_off_check.py
    assert ov["efficiency"]["tool_errors"] == 1
    assert ov["tokens"]["cache_5m"] == 20
    assert ov["tokens"]["cache_1h"] == 80


def test_parallel_ingest_worker_pool(tmp_path: Path) -> None:
    """Trigger the >=16 files ProcessPoolExecutor path."""
    claude_dir = tmp_path / "claude"
    proj_dir = claude_dir / "projects" / "-many"
    proj_dir.mkdir(parents=True)
    for i in range(18):
        (proj_dir / f"sess-{i:02d}.jsonl").write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "requestId": f"req_{i}",
                    "sessionId": f"sess-{i:02d}",
                    "timestamp": f"2026-12-10T10:{i:02d}:00Z",
                    "message": {
                        "model": "claude-sonnet-5",
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                        "content": [{"type": "text", "text": "hi"}],
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

    cfg = ClauditConfig(
        machine_id="par-box",
        db_path=tmp_path / "par.db",
        claude_dir=claude_dir,
        events_dir=tmp_path / "events",
    )
    db = Database(cfg.db_path)
    stats = ingest_claude_logs(db, cfg)
    assert stats.files_ingested == 18
    assert stats.api_calls_upserted == 18


def test_git_churn_binary_working_tree_and_never_committed_survival(tmp_path: Path) -> None:
    repo = tmp_path / "churn_repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "config", "user.email", "dev@example.com")

    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "docs").mkdir()
    (repo / "src" / "app.py").write_text("def v1():\n    return 1\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text("def test_v1():\n    assert True\n", encoding="utf-8")
    (repo / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (repo / "config.toml").write_text("k = 1\n", encoding="utf-8")
    (repo / "img.bin").write_bytes(b"\x00\x01\x02\xff\xfe\xfd")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "commit 1")

    # Second commit deletes `return 1` and replaces with `return 2` -> triggers churn!
    (repo / "src" / "app.py").write_text("def v1():\n    return 2\n", encoding="utf-8")
    (repo / "img.bin").write_bytes(b"\x00\x09\x08\xff\xfe\xfd")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "commit 2")

    # Also leave an uncommitted new file on disk (not at HEAD)
    (repo / "src" / "uncommitted.py").write_text("def draft():\n    return 99\n", encoding="utf-8")

    # Seed DB with:
    # 1. Line in src/app.py that survived (`def v1():`) and one that died (`return 1`)
    # 2. Line in uncommitted.py (exists in working tree -> survived=1)
    # 3. Line in vanished.py (never committed & doesn't exist -> promoted to is_temp=1, survived=0)
    cfg = ClauditConfig(
        machine_id="git-box",
        db_path=tmp_path / "git.db",
        claude_dir=tmp_path / "claude",
        events_dir=tmp_path / "events",
    )
    db = Database(cfg.db_path)
    db.register_machine("git-box")

    from claudit.code_metrics import hash_code_line

    rkey = f"local:git-box:{repo.resolve()}"
    with db.transaction() as conn:
        conn.execute("INSERT INTO repos(repo_key, display_name) VALUES (?, 'churn_repo')", (rkey,))
        conn.execute(
            "INSERT INTO repo_checkouts(machine_id, root_path, repo_key) VALUES ('git-box', ?, ?)",
            (str(repo.resolve()), rkey),
        )
        conn.execute(
            "INSERT INTO sessions(machine_id, session_id, repo_key, started_at, ended_at) VALUES ('git-box', 's1', ?, '2026-12-10T00:00:00Z', '2026-12-10T01:00:00Z')",
            (rkey,),
        )
        wl = [
            (
                "git-box",
                "s1",
                "tu1",
                0,
                "2026-12-10T00:00:00Z",
                rkey,
                "src/app.py",
                "prod",
                hash_code_line("def v1():"),
                0,
            ),
            (
                "git-box",
                "s1",
                "tu1",
                1,
                "2026-12-10T00:00:00Z",
                rkey,
                "src/app.py",
                "prod",
                hash_code_line("return 1"),
                0,
            ),
            (
                "git-box",
                "s1",
                "tu2",
                0,
                "2026-12-10T00:00:00Z",
                rkey,
                "src/uncommitted.py",
                "prod",
                hash_code_line("def draft():"),
                0,
            ),
            (
                "git-box",
                "s1",
                "tu3",
                0,
                "2026-12-10T00:00:00Z",
                rkey,
                "src/vanished.py",
                "prod",
                hash_code_line("print('gone')"),
                0,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO written_lines(
                machine_id, session_id, tool_use_id, line_index, timestamp,
                repo_key, rel_path, file_category, line_hash, is_temp, survived_head
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            wl,
        )

    g1 = ingest_git_repos(db, cfg)
    assert g1.repos_scanned == 1
    assert g1.commits_ingested == 2
    assert g1.written_lines_checked == 3  # vanished.py promoted to is_temp=1, not counted as non-temp
    assert g1.written_lines_survived == 2  # def v1(): + def draft():
    assert g1.churn_windows_computed >= 2

    # Second run skips commit re-scan since HEAD hasn't moved
    g2 = ingest_git_repos(db, cfg)
    assert g2.commits_ingested == 0

    with db.transaction() as conn:
        vanished = conn.execute(
            "SELECT is_temp, survived_head FROM written_lines WHERE rel_path = 'src/vanished.py'"
        ).fetchone()
        assert vanished["is_temp"] == 1
        assert vanished["survived_head"] == 0
