"""Incremental ingestor for Claude Code session JSONLs, plugin history, and collector events."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

import pydantic_core

from claudit.code_metrics import (
    analyze_bash_command,
    analyze_code_text,
    classify_path,
    diff_added_text,
    hash_code_line,
)
from claudit.config import ClauditConfig, RepoConfig
from claudit.db import Database, resolve_git_repo, utc_now_iso


@dataclass
class IngestStats:
    files_scanned: int = 0
    files_ingested: int = 0
    files_skipped: int = 0
    sessions_updated: int = 0
    api_calls_upserted: int = 0
    tool_events_upserted: int = 0
    written_lines_inserted: int = 0
    rate_limit_samples_upserted: int = 0
    plugin_snapshots_upserted: int = 0
    repos_discovered: int = 0
    errors: list[str] = field(default_factory=list)


class _RepoCache:
    """Caches cwd -> (repo_root, repo_key, display_name, remote_url, repo_cfg) lookups."""

    def __init__(self, cfg: ClauditConfig) -> None:
        self.cfg = cfg
        self._cache: dict[str, tuple[Path | None, str | None, str | None, str | None, RepoConfig]] = {}
        self.discovered: dict[str, tuple[Path, str, str | None]] = {}  # repo_key -> (root, display, remote)

    def resolve(
        self, path_str: str | None
    ) -> tuple[Path | None, str | None, str | None, str | None, RepoConfig]:
        if not path_str:
            return None, None, None, None, RepoConfig()
        if path_str in self._cache:
            return self._cache[path_str]

        # Fast path: check if path lies under an already-discovered git repo root (avoids git subprocesses)
        for rk, (r_root, r_display, r_remote) in self.discovered.items():
            root_str = str(r_root)
            if path_str == root_str or path_str.startswith(root_str + "/"):
                rc = self.cfg.repo_config_for(rk, r_root)
                res = (r_root, rk, r_display, r_remote, rc)
                self._cache[path_str] = res
                return res

        p = Path(path_str)
        # Walk up to an existing directory if the specific path was deleted/worktree removed
        probe = p
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        key = str(probe)
        if key not in self._cache:
            root, repo_key, display, remote = resolve_git_repo(probe, self.cfg.machine_id)
            rc = self.cfg.repo_config_for(repo_key, root)
            self._cache[key] = (root, repo_key, display, remote, rc)
            if root is not None and repo_key is not None and display is not None:
                self.discovered[repo_key] = (root, display, remote)
        self._cache[path_str] = self._cache[key]
        return self._cache[key]


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def _extract_usage(usage: dict[str, Any] | None) -> dict[str, int]:
    """Extract accurate token counts from a Claude Code assistant usage payload.

    Newer Claude Code builds sometimes set top-level token fields to 0 while populating
    `usage.iterations`. Summing `iterations` when non-empty and falling back to top-level
    fields handles both formats accurately.
    """
    if not isinstance(usage, dict):
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "cache_5m_tokens": 0,
            "cache_1h_tokens": 0,
        }

    iterations = usage.get("iterations")
    if isinstance(iterations, list) and len(iterations) > 0:
        inp = sum(int(it.get("input_tokens") or 0) for it in iterations if isinstance(it, dict))
        out = sum(int(it.get("output_tokens") or 0) for it in iterations if isinstance(it, dict))
        cr = sum(int(it.get("cache_read_input_tokens") or 0) for it in iterations if isinstance(it, dict))
        cc = sum(int(it.get("cache_creation_input_tokens") or 0) for it in iterations if isinstance(it, dict))
        c5m = sum(
            int(((it.get("cache_creation") or {}).get("ephemeral_5m_input_tokens")) or 0)
            for it in iterations
            if isinstance(it, dict)
        )
        c1h = sum(
            int(((it.get("cache_creation") or {}).get("ephemeral_1h_input_tokens")) or 0)
            for it in iterations
            if isinstance(it, dict)
        )
    else:
        inp = int(usage.get("input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        cr = int(usage.get("cache_read_input_tokens") or 0)
        cc = int(usage.get("cache_creation_input_tokens") or 0)
        cc_detail = usage.get("cache_creation") or {}
        c5m = int(cc_detail.get("ephemeral_5m_input_tokens") or 0)
        c1h = int(cc_detail.get("ephemeral_1h_input_tokens") or 0)

    out_details = usage.get("output_tokens_details") or {}
    thinking = int(out_details.get("thinking_tokens") or 0)

    return {
        "input_tokens": inp,
        "output_tokens": out,
        "thinking_tokens": thinking,
        "cache_read_tokens": cr,
        "cache_creation_tokens": cc,
        "cache_5m_tokens": c5m,
        "cache_1h_tokens": c1h,
    }


def _detect_subagent_path(jsonl_path: Path) -> tuple[bool, str | None, str]:
    """Return (is_subagent, agent_id, root_session_id)."""
    parts = jsonl_path.parts
    if "subagents" in parts:
        idx = parts.index("subagents")
        parent_session_id = parts[idx - 1] if idx > 0 else jsonl_path.stem
        agent_id = jsonl_path.stem
        return True, agent_id, parent_session_id
    return False, None, jsonl_path.stem


def _relative_to_repo(file_path: str, repo_root: Path | None) -> str:
    if repo_root is None:
        return file_path
    try:
        p = Path(file_path)
        if not p.is_absolute():
            return file_path.replace("\\", "/")
        rel = str(p.resolve().relative_to(repo_root.resolve())).replace("\\", "/")
        # Strip .claude/worktrees/<name>/ prefix if editing inside a worktree
        parts = rel.split("/")
        if len(parts) >= 4 and parts[0] == ".claude" and parts[1] == "worktrees":
            rel = "/".join(parts[3:])
        return rel
    except Exception:
        return file_path


def _parse_jsonl_file(
    jsonl_path: Path,
    cfg: ClauditConfig,
    repo_cache: _RepoCache,
) -> dict[str, Any]:
    """Parse a single Claude Code JSONL transcript (main or subagent)."""
    is_subagent, agent_id, root_session_id = _detect_subagent_path(jsonl_path)

    cwds: list[str] = []
    git_branch: str | None = None
    claude_version: str | None = None
    attribution_plugin: str | None = None
    attribution_skill: str | None = None
    first_ts: str | None = None
    last_ts: str | None = None
    user_turns = 0
    compaction_count = 0

    api_calls: dict[str, dict[str, Any]] = {}
    tool_events: dict[str, dict[str, Any]] = {}
    tool_errors: set[str] = set()
    written_lines_by_tool: dict[str, list[tuple[str | None, str | None, str, str, str, int]]] = {}
    removed_paths_in_session: set[str] = set()
    written_files_in_session: list[tuple[str, str]] = []  # (tool_use_id, resolved_or_raw_path)

    with jsonl_path.open("rb") as f:
        for raw_bytes in f:
            raw_bytes = raw_bytes.strip()
            if not raw_bytes:
                continue

            # Fast byte-level pre-filter: skip multi-MB api-request / api-request-blob /
            # data-flow-records / file-history-snapshot / successful tool_result lines
            # without paying json.loads() overhead.
            is_asst = b'"type":"assistant"' in raw_bytes or b'"type": "assistant"' in raw_bytes
            is_user = (not is_asst) and (b'"type":"user"' in raw_bytes or b'"type": "user"' in raw_bytes)
            if is_user:
                # Successful tool_result lines can be megabytes of Read/Bash output;
                # only parse user lines that are real user prompts or failed tool_results.
                if (
                    b'"tool_result"' in raw_bytes
                    and b'"is_error":true' not in raw_bytes
                    and b'"is_error": true' not in raw_bytes
                ):
                    continue
            elif not is_asst:
                is_sys_compact = (
                    b'"type":"system"' in raw_bytes or b'"type": "system"' in raw_bytes
                ) and b"compact" in raw_bytes
                is_summary = b'"type":"summary"' in raw_bytes or b'"type": "summary"' in raw_bytes
                if not (is_sys_compact or is_summary):
                    continue

            try:
                obj = pydantic_core.from_json(raw_bytes)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue

            entry_type = obj.get("type")
            ts = obj.get("timestamp")
            if isinstance(ts, str):
                if first_ts is None or ts < first_ts:
                    first_ts = ts
                if last_ts is None or ts > last_ts:
                    last_ts = ts

            if isinstance(obj.get("cwd"), str) and obj["cwd"]:
                cwds.append(obj["cwd"])
            if isinstance(obj.get("gitBranch"), str) and obj["gitBranch"]:
                git_branch = obj["gitBranch"]
            if isinstance(obj.get("version"), str) and obj["version"]:
                claude_version = obj["version"]
            if obj.get("attributionPlugin"):
                attribution_plugin = str(obj["attributionPlugin"])
            if obj.get("attributionSkill"):
                attribution_skill = str(obj["attributionSkill"])
            if obj.get("sessionId") and not is_subagent:
                root_session_id = str(obj["sessionId"])

            # Compaction detection
            if entry_type == "system":
                subtype = str(obj.get("subtype") or "").lower()
                if "compact" in subtype:
                    compaction_count += 1
            elif entry_type == "summary":
                compaction_count += 1

            msg = obj.get("message")
            if entry_type == "user" and isinstance(msg, dict):
                content = msg.get("content")
                has_tool_result = False
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            has_tool_result = True
                            tid = block.get("tool_use_id")
                            if tid and block.get("is_error"):
                                tool_errors.add(str(tid))
                if not has_tool_result:
                    user_turns += 1

            elif entry_type == "assistant" and isinstance(msg, dict):
                req_id = obj.get("requestId") or msg.get("id") or obj.get("uuid")
                if req_id:
                    req_key = (
                        f"{agent_id}:{req_id}"
                        if is_subagent and not str(req_id).startswith("req_")
                        else str(req_id)
                    )
                    u = _extract_usage(msg.get("usage"))
                    prev = api_calls.get(req_key)
                    if prev is None:
                        api_calls[req_key] = {
                            "request_id": req_key,
                            "timestamp": ts,
                            "model": msg.get("model"),
                            "effort": obj.get("effort") or obj.get("perTurnEffort"),
                            "is_subagent": 1 if is_subagent else 0,
                            "agent_id": agent_id,
                            "stop_reason": msg.get("stop_reason"),
                            "claude_version": obj.get("version") or claude_version,
                            "attribution_plugin": obj.get("attributionPlugin"),
                            "attribution_skill": obj.get("attributionSkill"),
                            **u,
                        }
                    else:
                        # Streaming writes multiple content blocks per requestId; take max usage
                        for k, v in u.items():
                            if v > prev[k]:
                                prev[k] = v
                        if ts and (prev["timestamp"] is None or ts > prev["timestamp"]):
                            prev["timestamp"] = ts
                        if msg.get("stop_reason"):
                            prev["stop_reason"] = msg.get("stop_reason")
                        if msg.get("model") and not prev["model"]:
                            prev["model"] = msg.get("model")
                        if obj.get("effort") and not prev["effort"]:
                            prev["effort"] = obj.get("effort")

                content = msg.get("content")
                if isinstance(content, list):
                    primary_cwd = cwds[-1] if cwds else None
                    repo_root, repo_key, _disp, _rem, repo_cfg = repo_cache.resolve(primary_cwd)
                    for block in content:
                        if not isinstance(block, dict) or block.get("type") != "tool_use":
                            continue
                        tid = str(block.get("id") or f"{obj.get('uuid')}:{block.get('name')}")
                        if tid in tool_events:
                            continue
                        tname = str(block.get("name") or "unknown")
                        raw_inp = block.get("input")
                        tool_inp: dict[str, Any] = raw_inp if isinstance(raw_inp, dict) else {}

                        ev: dict[str, Any] = {
                            "tool_use_id": tid,
                            "timestamp": ts,
                            "tool_name": tname,
                            "is_subagent": 1 if is_subagent else 0,
                            "agent_id": agent_id,
                            "is_error": 0,
                            "target_path": None,
                            "file_category": None,
                            "lines_total": 0,
                            "prod_lines": 0,
                            "test_lines": 0,
                            "doc_lines": 0,
                            "config_lines": 0,
                            "temp_lines": 0,
                            "comment_blank_lines": 0,
                            "is_temp_script": 0,
                            "temp_reason": None,
                        }

                        if tname in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
                            fpath = tool_inp.get("file_path") or tool_inp.get("notebook_path")
                            if isinstance(fpath, str) and fpath:
                                ev["target_path"] = fpath
                                # Resolve repo for target file if different from cwd
                                f_root, f_repo_key, _fd, _fr, f_rc = repo_cache.resolve(
                                    str(Path(fpath).parent)
                                )
                                use_root = f_root or repo_root
                                use_repo_key = f_repo_key or repo_key
                                use_rc = f_rc if f_root else repo_cfg

                                cat = classify_path(fpath, cfg, use_rc, use_root)
                                ev["file_category"] = cat

                                text_to_analyze = ""
                                if tname == "Write":
                                    text_to_analyze = str(tool_inp.get("content") or "")
                                    written_files_in_session.append((tid, fpath))
                                elif tname == "Edit":
                                    old_s = str(tool_inp.get("old_string") or "")
                                    new_s = str(tool_inp.get("new_string") or "")
                                    text_to_analyze = diff_added_text(old_s, new_s)
                                elif tname == "MultiEdit":
                                    parts = []
                                    for ed in tool_inp.get("edits") or []:
                                        if isinstance(ed, dict):
                                            parts.append(
                                                diff_added_text(
                                                    str(ed.get("old_string") or ""),
                                                    str(ed.get("new_string") or ""),
                                                )
                                            )
                                    text_to_analyze = "\n".join(p for p in parts if p)
                                elif tname == "NotebookEdit":
                                    text_to_analyze = str(tool_inp.get("new_source") or "")

                                stats = analyze_code_text(text_to_analyze, fpath, cfg, use_rc)
                                ev["lines_total"] = stats.total_lines
                                ev["comment_blank_lines"] = stats.comment_or_blank_lines
                                if cat == "prod":
                                    ev["prod_lines"] = stats.code_lines
                                elif cat == "test":
                                    ev["test_lines"] = stats.code_lines
                                elif cat == "doc" or cat == "memory":
                                    ev["doc_lines"] = stats.code_lines
                                elif cat == "config":
                                    ev["config_lines"] = stats.code_lines
                                elif cat == "temp":
                                    ev["temp_lines"] = stats.code_lines
                                    ev["is_temp_script"] = 1
                                    ev["temp_reason"] = "temp_path"

                                if cat in ("prod", "test") and use_repo_key and stats.normalized_code_lines:
                                    rel = _relative_to_repo(fpath, use_root)
                                    written_lines_by_tool[tid] = [
                                        (ts, use_repo_key, rel, cat, hash_code_line(ln), 0)
                                        for ln in stats.normalized_code_lines
                                    ]

                        elif tname == "Bash":
                            cmd = str(tool_inp.get("command") or "")
                            bash_info = analyze_bash_command(cmd)
                            if bash_info.is_temp_script:
                                ev["is_temp_script"] = 1
                                ev["temp_reason"] = bash_info.reason
                                ev["temp_lines"] = bash_info.temp_lines
                                ev["lines_total"] = bash_info.total_script_lines
                                ev["file_category"] = "temp"
                            for rp in bash_info.removed_paths:
                                removed_paths_in_session.add(rp)
                                removed_paths_in_session.add(Path(rp).name)
                        elif tname in ("Read", "Glob", "Grep", "LSP"):
                            tp = tool_inp.get("file_path") or tool_inp.get("path")
                            if isinstance(tp, str):
                                ev["target_path"] = tp

                        tool_events[tid] = ev

    # Attach tool error flags
    for tid in tool_errors:
        if tid in tool_events:
            tool_events[tid]["is_error"] = 1

    # Reconcile files written and deleted within the same session -> temporary scripts!
    if removed_paths_in_session and written_files_in_session:
        for tid, fpath in written_files_in_session:
            ev_hit = tool_events.get(tid)
            if not ev_hit or ev_hit["is_temp_script"]:
                continue
            fname = Path(fpath).name
            if fpath in removed_paths_in_session or fname in removed_paths_in_session:
                moved = (
                    ev_hit["prod_lines"] + ev_hit["test_lines"] + ev_hit["doc_lines"] + ev_hit["config_lines"]
                )
                ev_hit["temp_lines"] += moved
                ev_hit["prod_lines"] = 0
                ev_hit["test_lines"] = 0
                ev_hit["doc_lines"] = 0
                ev_hit["config_lines"] = 0
                ev_hit["file_category"] = "temp"
                ev_hit["is_temp_script"] = 1
                ev_hit["temp_reason"] = "created_and_deleted"
                # Remove from written_lines so it isn't double-counted alongside tool_events.temp_lines
                written_lines_by_tool.pop(tid, None)

    # Pick dominant repo / project_path
    primary_cwd = cwds[0] if cwds else None
    repo_root, repo_key, _disp, _rem, _rc = repo_cache.resolve(primary_cwd)
    project_path = str(repo_root) if repo_root else primary_cwd

    duration_s = 0.0
    dt_start = _parse_iso(first_ts)
    dt_end = _parse_iso(last_ts)
    if dt_start and dt_end:
        duration_s = max(0.0, (dt_end - dt_start).total_seconds())

    return {
        "session_id": root_session_id,
        "is_subagent": is_subagent,
        "agent_id": agent_id,
        "repo_key": repo_key,
        "project_path": project_path,
        "git_branch": git_branch,
        "claude_version": claude_version,
        "started_at": first_ts,
        "ended_at": last_ts,
        "duration_s": duration_s,
        "user_turns": user_turns,
        "assistant_turns": len(api_calls),
        "compaction_count": compaction_count,
        "attribution_plugin": attribution_plugin,
        "attribution_skill": attribution_skill,
        "api_calls": list(api_calls.values()),
        "tool_events": list(tool_events.values()),
        "written_lines_by_tool": written_lines_by_tool,
        "discovered_repos": {
            rk: (str(root), disp, rem) for rk, (root, disp, rem) in repo_cache.discovered.items()
        },
    }


_WORKER_CFG: ClauditConfig | None = None
_WORKER_REPO_CACHE: _RepoCache | None = None


def _init_parse_worker(cfg: ClauditConfig) -> None:
    global _WORKER_CFG, _WORKER_REPO_CACHE
    _WORKER_CFG = cfg
    _WORKER_REPO_CACHE = _RepoCache(cfg)


def _parse_worker_task(item: tuple[str, int, int]) -> tuple[str, int, int, dict[str, Any] | None, str | None]:
    fpath_str, mtime_ns, size_bytes = item
    assert _WORKER_CFG is not None and _WORKER_REPO_CACHE is not None
    try:
        parsed = _parse_jsonl_file(Path(fpath_str), _WORKER_CFG, _WORKER_REPO_CACHE)
        return fpath_str, mtime_ns, size_bytes, parsed, None
    except Exception as exc:
        return fpath_str, mtime_ns, size_bytes, None, f"{fpath_str}: {exc}"


def ingest_plugin_history(
    conn: sqlite3.Connection,
    cfg: ClauditConfig,
    stats: IngestStats,
) -> None:
    """Ingest current installed plugins plus historical plugin version markers from cache dirs."""
    plugins_file = cfg.claude_dir / "plugins" / "installed_plugins.json"
    settings_file = cfg.claude_dir / "settings.json"
    enabled_map: dict[str, bool] = {}

    if settings_file.is_file():
        try:
            sdata = json.loads(settings_file.read_text(encoding="utf-8"))
            for pid, val in (sdata.get("enabledPlugins") or {}).items():
                enabled_map[str(pid)] = bool(val)
        except Exception:
            pass

    if plugins_file.is_file():
        try:
            pdata = json.loads(plugins_file.read_text(encoding="utf-8"))
            for plugin_id, entries in (pdata.get("plugins") or {}).items():
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    version = str(entry.get("version") or "unknown")
                    sha = entry.get("gitCommitSha")
                    scope = entry.get("scope")
                    snap_at = str(entry.get("lastUpdated") or entry.get("installedAt") or utc_now_iso())
                    enabled = 1 if enabled_map.get(plugin_id, True) else 0
                    conn.execute(
                        """
                        INSERT INTO plugin_snapshots(
                            machine_id, snapshot_at, plugin_id, session_id,
                            version, git_commit_sha, enabled, scope, source
                        ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, 'installed_plugins')
                        ON CONFLICT(machine_id, snapshot_at, plugin_id) DO UPDATE SET
                            version = excluded.version,
                            git_commit_sha = excluded.git_commit_sha,
                            enabled = excluded.enabled,
                            scope = excluded.scope
                        """,
                        (cfg.machine_id, snap_at, plugin_id, version, sha, enabled, scope),
                    )
                    stats.plugin_snapshots_upserted += 1
        except Exception as exc:
            stats.errors.append(f"installed_plugins.json: {exc}")

    # Reconstruct past cached versions from ~/.claude/plugins/cache/<marketplace>/<plugin>/<version>/
    cache_dir = cfg.claude_dir / "plugins" / "cache"
    if cache_dir.is_dir():
        for mp_dir in sorted(cache_dir.iterdir()):
            if not mp_dir.is_dir():
                continue
            for plug_dir in sorted(mp_dir.iterdir()):
                if not plug_dir.is_dir():
                    continue
                plugin_id = f"{plug_dir.name}@{mp_dir.name}"
                for ver_dir in sorted(plug_dir.iterdir()):
                    if not ver_dir.is_dir():
                        continue
                    version = ver_dir.name
                    try:
                        mtime = datetime.fromtimestamp(ver_dir.stat().st_mtime, tz=UTC)
                        snap_at = mtime.isoformat(timespec="seconds").replace("+00:00", "Z")
                    except Exception:
                        continue
                    enabled = 1 if enabled_map.get(plugin_id, True) else 0
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO plugin_snapshots(
                            machine_id, snapshot_at, plugin_id, session_id,
                            version, git_commit_sha, enabled, scope, source
                        ) VALUES (?, ?, ?, NULL, ?, NULL, ?, 'user', 'plugin_cache')
                        """,
                        (cfg.machine_id, snap_at, plugin_id, version, enabled),
                    )

    # Also snapshot current CLAUDE.md + settings.json hashes (deduplicated by minute/content)
    claude_md = cfg.claude_dir / "CLAUDE.md"
    cm_hash = hashlib.sha256(claude_md.read_bytes()).hexdigest()[:16] if claude_md.is_file() else None
    st_hash = hashlib.sha256(settings_file.read_bytes()).hexdigest()[:16] if settings_file.is_file() else None
    default_model = None
    if settings_file.is_file():
        with contextlib.suppress(Exception):
            default_model = json.loads(settings_file.read_text(encoding="utf-8")).get("model")
    if cm_hash or st_hash:
        row = conn.execute(
            """
            SELECT claude_md_sha256, settings_sha256, default_model
            FROM config_snapshots
            WHERE machine_id = ?
            ORDER BY snapshot_at DESC LIMIT 1
            """,
            (cfg.machine_id,),
        ).fetchone()
        if (
            row is None
            or row["claude_md_sha256"] != cm_hash
            or row["settings_sha256"] != st_hash
            or row["default_model"] != default_model
        ):
            conn.execute(
                """
                INSERT OR IGNORE INTO config_snapshots(
                    machine_id, snapshot_at, session_id, claude_version,
                    default_model, claude_md_sha256, settings_sha256
                ) VALUES (?, ?, NULL, NULL, ?, ?, ?)
                """,
                (cfg.machine_id, utc_now_iso(), default_model, cm_hash, st_hash),
            )


def ingest_collector_events(
    conn: sqlite3.Connection,
    cfg: ClauditConfig,
    repo_cache: _RepoCache,
    stats: IngestStats,
) -> None:
    """Ingest live collector JSONL logs (rate_limits.jsonl and session_env.jsonl)."""
    if not cfg.events_dir.is_dir():
        return

    rl_path = cfg.events_dir / "rate_limits.jsonl"
    if rl_path.is_file():
        with rl_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sampled_at = ev.get("sampled_at") or ev.get("timestamp")
                if not sampled_at:
                    continue
                cwd = ev.get("cwd") or (ev.get("workspace") or {}).get("current_dir")
                _root, repo_key, _d, _r, _rc = repo_cache.resolve(cwd)
                rl = ev.get("rate_limits") or {}
                fh = rl.get("five_hour") or {}
                sd = rl.get("seven_day") or {}
                ctx = ev.get("context_window") or {}
                model = ev.get("model")
                if isinstance(model, dict):
                    model = model.get("id") or model.get("display_name")

                five_pct = ev.get("five_hour_pct") if "five_hour_pct" in ev else fh.get("used_percentage")
                five_rst = (
                    ev.get("five_hour_resets_at") if "five_hour_resets_at" in ev else fh.get("resets_at")
                )
                seven_pct = ev.get("seven_day_pct") if "seven_day_pct" in ev else sd.get("used_percentage")
                seven_rst = (
                    ev.get("seven_day_resets_at") if "seven_day_resets_at" in ev else sd.get("resets_at")
                )
                ctx_pct = (
                    ev.get("context_used_pct") if "context_used_pct" in ev else ctx.get("used_percentage")
                )

                conn.execute(
                    """
                    INSERT INTO rate_limit_samples(
                        machine_id, sampled_at, session_id, cwd, repo_key, model,
                        context_used_pct, five_hour_pct, five_hour_resets_at,
                        seven_day_pct, seven_day_resets_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(machine_id, sampled_at) DO UPDATE SET
                        session_id = COALESCE(excluded.session_id, rate_limit_samples.session_id),
                        five_hour_pct = COALESCE(excluded.five_hour_pct, rate_limit_samples.five_hour_pct),
                        seven_day_pct = COALESCE(excluded.seven_day_pct, rate_limit_samples.seven_day_pct),
                        context_used_pct = COALESCE(excluded.context_used_pct, rate_limit_samples.context_used_pct)
                    """,
                    (
                        ev.get("machine_id") or cfg.machine_id,
                        str(sampled_at),
                        ev.get("session_id"),
                        cwd,
                        repo_key,
                        model,
                        float(ctx_pct) if ctx_pct is not None and ctx_pct != "" else None,
                        float(five_pct) if five_pct is not None and five_pct != "" else None,
                        int(five_rst) if five_rst is not None and five_rst != "" else None,
                        float(seven_pct) if seven_pct is not None and seven_pct != "" else None,
                        int(seven_rst) if seven_rst is not None and seven_rst != "" else None,
                    ),
                )
                stats.rate_limit_samples_upserted += 1

    env_path = cfg.events_dir / "session_env.jsonl"
    if env_path.is_file():
        with env_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                snap_at = ev.get("snapshot_at") or ev.get("timestamp")
                if not snap_at:
                    continue
                mid = ev.get("machine_id") or cfg.machine_id
                sid = ev.get("session_id")
                for pl in ev.get("plugins") or []:
                    if not isinstance(pl, dict) or not pl.get("plugin_id"):
                        continue
                    conn.execute(
                        """
                        INSERT INTO plugin_snapshots(
                            machine_id, snapshot_at, plugin_id, session_id,
                            version, git_commit_sha, enabled, scope, source
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'hook')
                        ON CONFLICT(machine_id, snapshot_at, plugin_id) DO UPDATE SET
                            version = excluded.version,
                            git_commit_sha = excluded.git_commit_sha,
                            enabled = excluded.enabled
                        """,
                        (
                            mid,
                            str(snap_at),
                            str(pl["plugin_id"]),
                            sid,
                            pl.get("version"),
                            pl.get("git_commit_sha"),
                            1 if pl.get("enabled", True) else 0,
                            pl.get("scope"),
                        ),
                    )
                    stats.plugin_snapshots_upserted += 1
                conn.execute(
                    """
                    INSERT OR IGNORE INTO config_snapshots(
                        machine_id, snapshot_at, session_id, claude_version,
                        default_model, claude_md_sha256, settings_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        str(snap_at),
                        sid,
                        ev.get("claude_version"),
                        ev.get("default_model"),
                        ev.get("claude_md_sha256"),
                        ev.get("settings_sha256"),
                    ),
                )


def ingest_claude_logs(
    db: Database,
    cfg: ClauditConfig,
    *,
    force: bool = False,
    progress_cb: Callable[[int, int], None] | None = None,
) -> IngestStats:
    """Incrementally ingest all Claude Code session logs, plugins, and collector events."""
    stats = IngestStats()
    db.register_machine(cfg.machine_id)
    repo_cache = _RepoCache(cfg)

    projects_dir = cfg.claude_dir / "projects"
    jsonl_files: list[Path] = []
    if projects_dir.is_dir():
        for root, _dirs, files in os.walk(projects_dir):
            for fname in files:
                if fname.endswith(".jsonl"):
                    jsonl_files.append(Path(root) / fname)

    # Process main sessions before subagent files, largest first to avoid worker stragglers
    work_candidates: list[tuple[Path, int, int]] = []
    for jpath in jsonl_files:
        try:
            st = jpath.stat()
            work_candidates.append((jpath, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    work_candidates.sort(key=lambda item: (1 if "subagents" in item[0].parts else 0, -item[2]))

    conn = db.connect()
    try:
        existing_files: dict[str, tuple[int, int]] = {}
        if not force:
            for row in conn.execute(
                "SELECT file_path, mtime_ns, size_bytes FROM ingested_files WHERE machine_id = ?",
                (cfg.machine_id,),
            ):
                existing_files[row["file_path"]] = (row["mtime_ns"], row["size_bytes"])

        to_parse: list[tuple[str, int, int]] = []
        for jpath, mtime_ns, size_bytes in work_candidates:
            stats.files_scanned += 1
            fpath_str = str(jpath)
            if not force and existing_files.get(fpath_str) == (mtime_ns, size_bytes):
                stats.files_skipped += 1
            else:
                to_parse.append((fpath_str, mtime_ns, size_bytes))

        total_to_parse = len(to_parse)
        subagents_seen_per_session: dict[str, set[str]] = {}
        discovered_all: dict[str, tuple[str, str, str | None]] = {}
        uncommitted = 0

        def _iter_parsed() -> Iterator[tuple[str, int, int, dict[str, Any] | None, str | None]]:
            if total_to_parse >= 16:
                workers = min(os.cpu_count() or 4, 16)
                with ProcessPoolExecutor(
                    max_workers=workers,
                    initializer=_init_parse_worker,
                    initargs=(cfg,),
                ) as pool:
                    yield from pool.map(_parse_worker_task, to_parse, chunksize=4)
            else:
                for fpath_str, mtime_ns, size_bytes in to_parse:
                    try:
                        parsed = _parse_jsonl_file(Path(fpath_str), cfg, repo_cache)
                        yield fpath_str, mtime_ns, size_bytes, parsed, None
                    except Exception as exc:
                        yield fpath_str, mtime_ns, size_bytes, None, f"{fpath_str}: {exc}"

        for idx, (fpath_str, mtime_ns, size_bytes, parsed, err) in enumerate(_iter_parsed(), start=1):
            if progress_cb and (idx == 1 or idx % 50 == 0 or idx == total_to_parse):
                progress_cb(idx, total_to_parse)
            if err or parsed is None:
                if err:
                    stats.errors.append(err)
                continue

            for rk, rinfo in (parsed.get("discovered_repos") or {}).items():
                discovered_all[rk] = rinfo

            sid = parsed["session_id"]
            is_sub = parsed["is_subagent"]

            if not is_sub:
                conn.execute(
                    """
                    INSERT INTO sessions(
                        machine_id, session_id, repo_key, project_path, git_branch,
                        claude_version, started_at, ended_at, duration_s,
                        user_turns, assistant_turns, subagent_count, compaction_count,
                        is_subagent, parent_session_id, agent_id,
                        attribution_plugin, attribution_skill
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, NULL, NULL, ?, ?)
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
                        user_turns = excluded.user_turns,
                        assistant_turns = excluded.assistant_turns,
                        compaction_count = excluded.compaction_count,
                        attribution_plugin = COALESCE(excluded.attribution_plugin, sessions.attribution_plugin),
                        attribution_skill = COALESCE(excluded.attribution_skill, sessions.attribution_skill)
                    """,
                    (
                        cfg.machine_id,
                        sid,
                        parsed["repo_key"],
                        parsed["project_path"],
                        parsed["git_branch"],
                        parsed["claude_version"],
                        parsed["started_at"],
                        parsed["ended_at"],
                        parsed["duration_s"],
                        parsed["user_turns"],
                        parsed["assistant_turns"],
                        parsed["compaction_count"],
                        parsed["attribution_plugin"],
                        parsed["attribution_skill"],
                    ),
                )
                stats.sessions_updated += 1
            else:
                # Ensure parent session row exists even if only subagent file was modified
                conn.execute(
                    """
                    INSERT OR IGNORE INTO sessions(
                        machine_id, session_id, repo_key, project_path, git_branch,
                        claude_version, started_at, ended_at, duration_s,
                        user_turns, assistant_turns, subagent_count, compaction_count, is_subagent
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0)
                    """,
                    (
                        cfg.machine_id,
                        sid,
                        parsed["repo_key"],
                        parsed["project_path"],
                        parsed["git_branch"],
                        parsed["claude_version"],
                        parsed["started_at"],
                        parsed["ended_at"],
                        parsed["duration_s"],
                    ),
                )
                if parsed["agent_id"]:
                    subagents_seen_per_session.setdefault(sid, set()).add(parsed["agent_id"])

            # Upsert API calls
            if parsed["api_calls"]:
                conn.executemany(
                    """
                    INSERT INTO api_calls(
                        machine_id, session_id, request_id, timestamp, model, effort,
                        is_subagent, agent_id, input_tokens, output_tokens, thinking_tokens,
                        cache_read_tokens, cache_creation_tokens, cache_5m_tokens, cache_1h_tokens,
                        stop_reason, claude_version, attribution_plugin, attribution_skill
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(machine_id, session_id, request_id) DO UPDATE SET
                        timestamp = COALESCE(excluded.timestamp, api_calls.timestamp),
                        model = COALESCE(excluded.model, api_calls.model),
                        effort = COALESCE(excluded.effort, api_calls.effort),
                        input_tokens = MAX(api_calls.input_tokens, excluded.input_tokens),
                        output_tokens = MAX(api_calls.output_tokens, excluded.output_tokens),
                        thinking_tokens = MAX(api_calls.thinking_tokens, excluded.thinking_tokens),
                        cache_read_tokens = MAX(api_calls.cache_read_tokens, excluded.cache_read_tokens),
                        cache_creation_tokens = MAX(api_calls.cache_creation_tokens, excluded.cache_creation_tokens),
                        cache_5m_tokens = MAX(api_calls.cache_5m_tokens, excluded.cache_5m_tokens),
                        cache_1h_tokens = MAX(api_calls.cache_1h_tokens, excluded.cache_1h_tokens),
                        stop_reason = COALESCE(excluded.stop_reason, api_calls.stop_reason),
                        claude_version = COALESCE(excluded.claude_version, api_calls.claude_version)
                    """,
                    [
                        (
                            cfg.machine_id,
                            sid,
                            c["request_id"],
                            c["timestamp"],
                            c["model"],
                            c["effort"],
                            c["is_subagent"],
                            c["agent_id"],
                            c["input_tokens"],
                            c["output_tokens"],
                            c["thinking_tokens"],
                            c["cache_read_tokens"],
                            c["cache_creation_tokens"],
                            c["cache_5m_tokens"],
                            c["cache_1h_tokens"],
                            c["stop_reason"],
                            c["claude_version"],
                            c["attribution_plugin"],
                            c["attribution_skill"],
                        )
                        for c in parsed["api_calls"]
                    ],
                )
                stats.api_calls_upserted += len(parsed["api_calls"])

            # Upsert tool events
            if parsed["tool_events"]:
                conn.executemany(
                    """
                    INSERT INTO tool_events(
                        machine_id, session_id, tool_use_id, timestamp, tool_name,
                        is_subagent, agent_id, is_error, target_path, file_category,
                        lines_total, prod_lines, test_lines, doc_lines, config_lines,
                        temp_lines, comment_blank_lines, is_temp_script, temp_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(machine_id, session_id, tool_use_id) DO UPDATE SET
                        is_error = MAX(tool_events.is_error, excluded.is_error),
                        file_category = excluded.file_category,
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
                    [
                        (
                            cfg.machine_id,
                            sid,
                            e["tool_use_id"],
                            e["timestamp"],
                            e["tool_name"],
                            e["is_subagent"],
                            e["agent_id"],
                            e["is_error"],
                            e["target_path"],
                            e["file_category"],
                            e["lines_total"],
                            e["prod_lines"],
                            e["test_lines"],
                            e["doc_lines"],
                            e["config_lines"],
                            e["temp_lines"],
                            e["comment_blank_lines"],
                            e["is_temp_script"],
                            e["temp_reason"],
                        )
                        for e in parsed["tool_events"]
                    ],
                )
                stats.tool_events_upserted += len(parsed["tool_events"])

            # Upsert written_lines for survival analysis
            wl_rows: list[tuple[Any, ...]] = []
            for tid, lines in parsed["written_lines_by_tool"].items():
                for idx, (ts, rk, rel, cat, lh, is_tmp) in enumerate(lines):
                    wl_rows.append((cfg.machine_id, sid, tid, idx, ts, rk, rel, cat, lh, is_tmp))
            if wl_rows:
                conn.executemany(
                    """
                    INSERT INTO written_lines(
                        machine_id, session_id, tool_use_id, line_index, timestamp,
                        repo_key, rel_path, file_category, line_hash, is_temp, survived_head
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    ON CONFLICT(machine_id, session_id, tool_use_id, line_index) DO UPDATE SET
                        is_temp = excluded.is_temp,
                        line_hash = excluded.line_hash
                    """,
                    wl_rows,
                )
                stats.written_lines_inserted += len(wl_rows)

            conn.execute(
                """
                INSERT INTO ingested_files(machine_id, file_path, mtime_ns, size_bytes, ingested_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(machine_id, file_path) DO UPDATE SET
                    mtime_ns = excluded.mtime_ns,
                    size_bytes = excluded.size_bytes,
                    ingested_at = excluded.ingested_at
                """,
                (cfg.machine_id, fpath_str, mtime_ns, size_bytes, utc_now_iso()),
            )
            stats.files_ingested += 1
            uncommitted += 1
            if uncommitted >= 200:
                conn.commit()
                uncommitted = 0

        # Refresh subagent_count on touched sessions from actual distinct agent_ids
        if subagents_seen_per_session:
            conn.execute(
                """
                UPDATE sessions
                SET subagent_count = (
                    SELECT COUNT(DISTINCT agent_id)
                    FROM api_calls
                    WHERE api_calls.machine_id = sessions.machine_id
                      AND api_calls.session_id = sessions.session_id
                      AND api_calls.is_subagent = 1
                      AND api_calls.agent_id IS NOT NULL
                )
                WHERE machine_id = ?
                """,
                (cfg.machine_id,),
            )

        # Register discovered git repositories & checkouts
        for repo_key, (root_str, display, remote) in discovered_all.items():
            conn.execute(
                """
                INSERT INTO repos(repo_key, display_name, remote_url)
                VALUES (?, ?, ?)
                ON CONFLICT(repo_key) DO UPDATE SET
                    display_name = excluded.display_name,
                    remote_url = COALESCE(excluded.remote_url, repos.remote_url)
                """,
                (repo_key, display, remote),
            )
            conn.execute(
                """
                INSERT INTO repo_checkouts(machine_id, root_path, repo_key)
                VALUES (?, ?, ?)
                ON CONFLICT(machine_id, root_path) DO UPDATE SET
                    repo_key = excluded.repo_key
                """,
                (cfg.machine_id, root_str, repo_key),
            )
            stats.repos_discovered += 1

        # Ingest plugin versions and collector JSONL events
        ingest_plugin_history(conn, cfg, stats)
        ingest_collector_events(conn, cfg, repo_cache, stats)
        conn.commit()
    finally:
        conn.close()

    return stats
