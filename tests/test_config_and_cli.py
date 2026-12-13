"""Tests for configuration loading, per-repo overrides, and CLI commands."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tomllib

import pytest
from typer.testing import CliRunner

from claudit.cli import _fmt_num, _fmt_pct, app
from claudit.config import ClauditConfig, default_config_toml, load_config

runner = CliRunner()


def test_default_config_toml_is_valid_toml() -> None:
    text = default_config_toml("my-workstation")
    parsed = tomllib.loads(text)
    assert parsed["machine_id"] == "my-workstation"
    assert parsed["survival_horizons_days"] == [7, 30]


def test_load_config_toml_env_and_repo_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
machine_id = "box-1"
db_path = "/tmp/custom.db"
claude_dir = "/tmp/claude_custom"
events_dir = "/tmp/events_custom"
test_patterns = ["(^|/)spec/"]
extra_test_patterns = ["(^|/)qa/"]
doc_extensions = [".md", ".txt"]
config_extensions = [".toml"]
temp_path_patterns = ["^/tmp/"]
survival_horizons_days = [7, 14]

[remote]
url = "http://central:8420"
token = "tok-123"

[languages.".foo"]
line_comment = "//"
block_start = "/*"
block_end = "*/"
nested_block = true
single_quote_string = false
triple_quote_docstring = false

[repos."demo"]
test_patterns = ["(^|/)integration/"]
ignore_patterns = ["^generated/"]
extra_code_extensions = [".foo"]

[repos."demo".languages.".bar"]
line_comment = "#"
""",
        encoding="utf-8",
    )

    cfg = load_config(cfg_path)
    assert cfg.machine_id == "box-1"
    assert cfg.db_path == Path("/tmp/custom.db")
    assert cfg.claude_dir == Path("/tmp/claude_custom")
    assert cfg.events_dir == Path("/tmp/events_custom")
    assert cfg.test_patterns == ["(^|/)spec/", "(^|/)qa/"]
    assert cfg.doc_extensions == [".md", ".txt"]
    assert cfg.config_extensions == [".toml"]
    assert cfg.temp_path_patterns == ["^/tmp/"]
    assert cfg.survival_horizons_days == [7, 14]
    assert cfg.remote_url == "http://central:8420"
    assert cfg.remote_token == "tok-123"
    assert ".foo" in cfg.custom_languages
    assert cfg.custom_languages[".foo"].nested_block is True

    # Repo-local .claudit.toml merges cleanly on top of global repo override
    repo_root = tmp_path / "demo_repo"
    repo_root.mkdir()
    (repo_root / ".claudit.toml").write_text(
        """
test_patterns = ["^local_tests/"]
ignore_patterns = ["^vendor/"]
extra_code_extensions = [".baz"]

[languages.".baz"]
line_comment = ";"
""",
        encoding="utf-8",
    )
    rc = cfg.repo_config_for("github.com/user/demo", repo_root)
    assert "(^|/)integration/" in rc.test_patterns
    assert "^local_tests/" in rc.test_patterns
    assert "^generated/" in rc.ignore_patterns
    assert "^vendor/" in rc.ignore_patterns
    assert ".foo" in rc.extra_code_extensions
    assert ".baz" in rc.extra_code_extensions
    assert ".bar" in rc.language_overrides
    assert ".baz" in rc.language_overrides

    # Corrupt .claudit.toml is ignored gracefully
    (repo_root / ".claudit.toml").write_text("not = [valid toml", encoding="utf-8")
    rc_fallback = cfg.repo_config_for("github.com/user/demo", repo_root)
    assert "(^|/)integration/" in rc_fallback.test_patterns

    # Environment variable overrides take precedence
    monkeypatch.setenv("CLAUDIT_CONFIG", str(cfg_path))
    monkeypatch.setenv("CLAUDIT_MACHINE_ID", "env-machine")
    monkeypatch.setenv("CLAUDIT_DB", str(tmp_path / "env.db"))
    monkeypatch.setenv("CLAUDIT_CLAUDE_DIR", str(tmp_path / "env_claude"))
    monkeypatch.setenv("CLAUDIT_EVENTS_DIR", str(tmp_path / "env_events"))
    monkeypatch.setenv("CLAUDIT_REMOTE_URL", "http://env-host:9000")
    monkeypatch.setenv("CLAUDIT_REMOTE_TOKEN", "env-tok")

    cfg_env = load_config()
    assert cfg_env.machine_id == "env-machine"
    assert cfg_env.db_path == tmp_path / "env.db"
    assert cfg_env.claude_dir == tmp_path / "env_claude"
    assert cfg_env.events_dir == tmp_path / "env_events"
    assert cfg_env.remote_url == "http://env-host:9000"
    assert cfg_env.remote_token == "env-tok"


def test_cli_format_helpers() -> None:
    assert _fmt_num(None) == "—"
    assert _fmt_num(2_500_000_000) == "2.50B"
    assert _fmt_num(3_200_000) == "3.20M"
    assert _fmt_num(4_500) == "4.5K"
    assert _fmt_num(12.34) == "12.3"
    assert _fmt_num(42) == "42"
    assert _fmt_pct(None) == "—"
    assert _fmt_pct(0.753) == "75.3%"


def _seed_cli_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo = tmp_path / "apprepo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "d@e.com"], check=True, capture_output=True
    )
    (repo / "main.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    claude_dir = tmp_path / "claude"
    events_dir = tmp_path / "events"
    db_path = tmp_path / "claudit.db"
    (claude_dir / "plugins").mkdir(parents=True)
    (claude_dir / "settings.json").write_text(
        json.dumps({"model": "opus", "enabledPlugins": {"p@m": True}}),
        encoding="utf-8",
    )
    (claude_dir / "plugins" / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "p@m": [
                        {
                            "scope": "user",
                            "version": "1.0.0",
                            "lastUpdated": "2026-12-10T00:00:00Z",
                            "gitCommitSha": "1234567890",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    # Write 3 sessions so Pearson correlations have n >= 3
    proj_dir = claude_dir / "projects" / "-apprepo"
    proj_dir.mkdir(parents=True)
    for idx in range(1, 4):
        sid = f"sess-{idx}"
        lines = [
            {
                "type": "user",
                "cwd": str(repo),
                "sessionId": sid,
                "version": "2.1.345",
                "timestamp": f"2026-12-1{idx}T10:00:00Z",
                "message": {"role": "user", "content": f"task {idx}"},
            },
            {
                "type": "assistant",
                "requestId": f"req_{idx}",
                "cwd": str(repo),
                "sessionId": sid,
                "version": "2.1.345",
                "effort": "medium",
                "timestamp": f"2026-12-1{idx}T10:01:00Z",
                "message": {
                    "model": "claude-opus-5-5",
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 100 * idx,
                        "output_tokens": 200 * idx,
                        "cache_read_input_tokens": 1000 * idx,
                        "cache_creation_input_tokens": 100,
                        "output_tokens_details": {"thinking_tokens": 50 * idx},
                    },
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"tu_{idx}",
                            "name": "Write",
                            "input": {
                                "file_path": str(repo / "main.py"),
                                "content": "def run():\n    return 1\n" + f"x = {idx}\n",
                            },
                        }
                    ],
                },
            },
        ]
        with (proj_dir / f"{sid}.jsonl").open("w", encoding="utf-8") as f:
            for item in lines:
                f.write(json.dumps(item) + "\n")

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'machine_id = "cli-box"\n'
        f'db_path = "{db_path}"\n'
        f'claude_dir = "{claude_dir}"\n'
        f'events_dir = "{events_dir}"\n',
        encoding="utf-8",
    )
    return cfg_path, db_path, claude_dir


def test_cli_config_collectors_sync_report_merge_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path, db_path, _claude_dir = _seed_cli_workspace(tmp_path)

    # config init / existing error / --force / show
    init_target = tmp_path / "new_cfg.toml"
    r = runner.invoke(app, ["config", "init", "--path", str(init_target)])
    assert r.exit_code == 0
    assert init_target.is_file()

    r_dup = runner.invoke(app, ["config", "init", "--path", str(init_target)])
    assert r_dup.exit_code == 1

    r_force = runner.invoke(app, ["config", "init", "--path", str(init_target), "--force"])
    assert r_force.exit_code == 0

    r_show = runner.invoke(app, ["config", "show", "--config", str(cfg_path)])
    assert r_show.exit_code == 0
    assert "cli-box" in r_show.output

    # collectors status / install --dry-run / install / uninstall
    assert runner.invoke(app, ["collectors", "status", "-c", str(cfg_path)]).exit_code == 0
    r_dry = runner.invoke(app, ["collectors", "install", "--dry-run", "-c", str(cfg_path)])
    assert r_dry.exit_code == 0
    assert "Dry run" in r_dry.output

    assert runner.invoke(app, ["collectors", "install", "-c", str(cfg_path)]).exit_code == 0
    assert runner.invoke(app, ["collectors", "status", "-c", str(cfg_path)]).exit_code == 0
    assert runner.invoke(app, ["collectors", "uninstall", "-c", str(cfg_path)]).exit_code == 0

    # sync + report
    r_sync = runner.invoke(app, ["sync", "-c", str(cfg_path)])
    assert r_sync.exit_code == 0
    assert "Claude logs synced" in r_sync.output
    assert "Git synced" in r_sync.output

    r_rep = runner.invoke(app, ["report", "-c", str(cfg_path)])
    assert r_rep.exit_code == 0
    assert "claudit Summary" in r_rep.output
    assert "Repositories" in r_rep.output
    assert "Models & Effort" in r_rep.output
    assert "Tracked Plugin Versions" in r_rep.output

    # sync --push without remote_url exits 1
    r_sync_nopush = runner.invoke(app, ["sync", "-c", str(cfg_path), "--skip-git", "--push"])
    assert r_sync_nopush.exit_code == 1

    # push without --to or remote_url exits 1
    r_push_err = runner.invoke(app, ["push", "-c", str(cfg_path)])
    assert r_push_err.exit_code == 1

    # Mock push_to_remote for both `push --to` and `sync --push`
    monkeypatch.setattr(
        "claudit.cli.push_to_remote",
        lambda db, url, token=None: {"status": "merged", "uploaded_bytes": 1234},
    )
    r_push_ok = runner.invoke(app, ["push", "-c", str(cfg_path), "--to", "http://example:8420"])
    assert r_push_ok.exit_code == 0
    assert "Push complete" in r_push_ok.output

    monkeypatch.setenv("CLAUDIT_REMOTE_URL", "http://example:8420")
    r_sync_push = runner.invoke(app, ["sync", "-c", str(cfg_path), "--skip-git", "--push"])
    assert r_sync_push.exit_code == 0
    assert "Pushed" in r_sync_push.output

    # merge into a fresh target DB
    target_db = tmp_path / "merged.db"
    r_merge = runner.invoke(app, ["merge", str(db_path), "-c", str(cfg_path), "--db", str(target_db)])
    assert r_merge.exit_code == 0
    assert "Merged 1 database(s)" in r_merge.output

    # Verify default ClauditConfig still works cleanly
    assert ClauditConfig().survival_horizons_days == [7, 30]
