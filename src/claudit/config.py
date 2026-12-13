"""Configuration loading and per-repository overrides for claudit."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import socket
import tomllib
from typing import Any


DEFAULT_CONFIG_PATH = Path("~/.config/claudit/config.toml").expanduser()
DEFAULT_DB_PATH = Path("~/.local/share/claudit/claudit.db").expanduser()
DEFAULT_EVENTS_DIR = Path("~/.local/share/claudit/events").expanduser()
DEFAULT_CLAUDE_DIR = Path("~/.claude").expanduser()

DEFAULT_TEST_PATTERNS: tuple[str, ...] = (
    r"(^|/)tests?(/|$)",
    r"(^|/)__tests__(/|$)",
    r"(^|/)specs?(/|$)",
    r"(^|/)probes(/|$)",
    r"(^|/)fixtures(/|$)",
    r"(^|/)benchmarks?(/|$)",
    r"(^|/)test_[^/]+$",
    r"[^/]+_test\.[^/.]+$",
    r"[^/]+_tests\.[^/.]+$",
    r"[^/]+\.test\.[^/.]+$",
    r"[^/]+\.spec\.[^/.]+$",
    r"[^/]+_spec\.[^/.]+$",
    r"(^|/)conftest\.py$",
)

DEFAULT_DOC_EXTENSIONS: tuple[str, ...] = (
    ".md",
    ".markdown",
    ".org",
    ".rst",
    ".txt",
    ".adoc",
    ".asciidoc",
    ".tex",
    ".bib",
    ".csv",
    ".tsv",
    ".expect",
    ".stdout",
    ".stderr",
)

DEFAULT_CONFIG_EXTENSIONS: tuple[str, ...] = (
    ".json",
    ".jsonc",
    ".jsonl",
    ".toml",
    ".yaml",
    ".yml",
    ".ini",
    ".cfg",
    ".conf",
    ".lock",
    ".env",
    ".gitignore",
    ".gitattributes",
    ".gitmodules",
    ".editorconfig",
    ".clang-format",
    ".clang-tidy",
    ".prettierrc",
    ".eslintrc",
)

DEFAULT_TEMP_PATH_PATTERNS: tuple[str, ...] = (
    r"^/tmp/",
    r"^/var/tmp/",
    r"^/dev/shm/",
    r"(^|/)\.tmp(/|$)",
    r"(^|/)tmp_[^/]+$",
    r"(^|/)scratch(/|$)",
)


@dataclass(frozen=True)
class LanguageOverride:
    line_comment: str | None = None
    block_start: str | None = None
    block_end: str | None = None
    nested_block: bool = False
    single_quote_string: bool = True
    triple_quote_docstring: bool = False


@dataclass
class RepoConfig:
    test_patterns: list[str] = field(default_factory=list)
    ignore_patterns: list[str] = field(default_factory=list)
    extra_code_extensions: list[str] = field(default_factory=list)
    language_overrides: dict[str, LanguageOverride] = field(default_factory=dict)


@dataclass
class ClauditConfig:
    machine_id: str = field(default_factory=socket.gethostname)
    db_path: Path = field(default_factory=lambda: DEFAULT_DB_PATH)
    claude_dir: Path = field(default_factory=lambda: DEFAULT_CLAUDE_DIR)
    events_dir: Path = field(default_factory=lambda: DEFAULT_EVENTS_DIR)
    test_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_TEST_PATTERNS))
    doc_extensions: list[str] = field(default_factory=lambda: list(DEFAULT_DOC_EXTENSIONS))
    config_extensions: list[str] = field(default_factory=lambda: list(DEFAULT_CONFIG_EXTENSIONS))
    temp_path_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_TEMP_PATH_PATTERNS))
    custom_languages: dict[str, LanguageOverride] = field(default_factory=dict)
    repos: dict[str, RepoConfig] = field(default_factory=dict)
    remote_url: str | None = None
    remote_token: str | None = None
    survival_horizons_days: list[int] = field(default_factory=lambda: [7, 30])

    def repo_config_for(self, repo_key: str | None, repo_root: Path | None = None) -> RepoConfig:
        """Return merged repo-specific configuration (global override + optional .claudit.toml)."""
        merged = RepoConfig()
        if repo_key:
            for key, rc in self.repos.items():
                if key == repo_key or repo_key.endswith(f"/{key}") or key == Path(repo_key).name:
                    merged.test_patterns.extend(rc.test_patterns)
                    merged.ignore_patterns.extend(rc.ignore_patterns)
                    merged.extra_code_extensions.extend(rc.extra_code_extensions)
                    merged.language_overrides.update(rc.language_overrides)
        if repo_root is not None:
            local_cfg_path = repo_root / ".claudit.toml"
            if local_cfg_path.is_file():
                try:
                    raw = tomllib.loads(local_cfg_path.read_text(encoding="utf-8"))
                    local_rc = _parse_repo_config(raw)
                    merged.test_patterns.extend(local_rc.test_patterns)
                    merged.ignore_patterns.extend(local_rc.ignore_patterns)
                    merged.extra_code_extensions.extend(local_rc.extra_code_extensions)
                    merged.language_overrides.update(local_rc.language_overrides)
                except Exception:
                    pass
        return merged


def _parse_language_override(raw: dict[str, Any]) -> LanguageOverride:
    return LanguageOverride(
        line_comment=raw.get("line_comment"),
        block_start=raw.get("block_start"),
        block_end=raw.get("block_end"),
        nested_block=bool(raw.get("nested_block", False)),
        single_quote_string=bool(raw.get("single_quote_string", True)),
        triple_quote_docstring=bool(raw.get("triple_quote_docstring", False)),
    )


def _parse_repo_config(raw: dict[str, Any]) -> RepoConfig:
    langs = {
        ext.lower(): _parse_language_override(spec)
        for ext, spec in (raw.get("languages") or {}).items()
        if isinstance(spec, dict)
    }
    return RepoConfig(
        test_patterns=list(raw.get("test_patterns") or []),
        ignore_patterns=list(raw.get("ignore_patterns") or []),
        extra_code_extensions=[e.lower() for e in (raw.get("extra_code_extensions") or [])],
        language_overrides=langs,
    )


def load_config(config_path: Path | None = None) -> ClauditConfig:
    """Load configuration from TOML file and environment variables."""
    cfg = ClauditConfig()
    env_cfg = os.environ.get("CLAUDIT_CONFIG")
    path = config_path or (Path(env_cfg).expanduser() if env_cfg else DEFAULT_CONFIG_PATH)

    if path.is_file():
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        if "machine_id" in raw:
            cfg.machine_id = str(raw["machine_id"])
        if "db_path" in raw:
            cfg.db_path = Path(raw["db_path"]).expanduser()
        if "claude_dir" in raw:
            cfg.claude_dir = Path(raw["claude_dir"]).expanduser()
        if "events_dir" in raw:
            cfg.events_dir = Path(raw["events_dir"]).expanduser()
        if "test_patterns" in raw:
            cfg.test_patterns = list(raw["test_patterns"])
        if "extra_test_patterns" in raw:
            cfg.test_patterns.extend(raw["extra_test_patterns"])
        if "doc_extensions" in raw:
            cfg.doc_extensions = [e.lower() for e in raw["doc_extensions"]]
        if "config_extensions" in raw:
            cfg.config_extensions = [e.lower() for e in raw["config_extensions"]]
        if "temp_path_patterns" in raw:
            cfg.temp_path_patterns = list(raw["temp_path_patterns"])
        if "survival_horizons_days" in raw:
            cfg.survival_horizons_days = [int(d) for d in raw["survival_horizons_days"]]

        remote = raw.get("remote") or {}
        if isinstance(remote, dict):
            if "url" in remote:
                cfg.remote_url = str(remote["url"])
            if "token" in remote:
                cfg.remote_token = str(remote["token"])

        for ext, spec in (raw.get("languages") or {}).items():
            if isinstance(spec, dict):
                cfg.custom_languages[ext.lower()] = _parse_language_override(spec)

        for repo_name, repo_raw in (raw.get("repos") or {}).items():
            if isinstance(repo_raw, dict):
                cfg.repos[repo_name] = _parse_repo_config(repo_raw)

    if env_machine := os.environ.get("CLAUDIT_MACHINE_ID"):
        cfg.machine_id = env_machine
    if env_db := os.environ.get("CLAUDIT_DB"):
        cfg.db_path = Path(env_db).expanduser()
    if env_claude := os.environ.get("CLAUDIT_CLAUDE_DIR"):
        cfg.claude_dir = Path(env_claude).expanduser()
    if env_events := os.environ.get("CLAUDIT_EVENTS_DIR"):
        cfg.events_dir = Path(env_events).expanduser()
    if env_remote := os.environ.get("CLAUDIT_REMOTE_URL"):
        cfg.remote_url = env_remote
    if env_token := os.environ.get("CLAUDIT_REMOTE_TOKEN"):
        cfg.remote_token = env_token

    return cfg


def default_config_toml(machine_id: str | None = None) -> str:
    mid = machine_id or socket.gethostname()
    return f'''# claudit configuration
machine_id = "{mid}"
db_path = "~/.local/share/claudit/claudit.db"
claude_dir = "~/.claude"
events_dir = "~/.local/share/claudit/events"
survival_horizons_days = [7, 30]

# Optional remote server for `claudit push`
# [remote]
# url = "http://central-host:8420"
# token = "your-shared-secret"

# Optional custom language comment syntax overrides (by lowercase extension)
# [languages.".9score"]
# line_comment = ";"
# block_start = "#|"
# block_end = "|#"
# nested_block = true
# single_quote_string = false

# Optional per-repository overrides (key can be repo_key like "github.com/user/repo" or repo basename)
# [repos."9s"]
# test_patterns = ["(^|/)tests/behavioral/probes/"]
# extra_code_extensions = [".9score", ".9s"]
'''
