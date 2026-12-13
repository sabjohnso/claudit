"""Opt-in lightweight Claude Code live collectors (statusline rate-limit tap & SessionStart hook)."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import stat
from typing import Any

from claudit.config import ClauditConfig


@dataclass
class CollectorStatus:
    bin_dir: Path
    statusline_script: Path
    session_hook_script: Path
    statusline_installed: bool
    session_hook_installed: bool
    rate_limit_events: int
    session_env_events: int
    current_statusline_command: str | None


def _count_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    with path.open("rb") as f:
        return sum(1 for _ in f)


def _bin_dir(cfg: ClauditConfig) -> Path:
    return cfg.events_dir.parent / "bin"


def _statusline_script_content(cfg: ClauditConfig, delegate_cmd: str | None) -> str:
    events_dir = str(cfg.events_dir)
    machine_id = cfg.machine_id
    delegate_block = (
        f'printf "%s" "$payload" | {delegate_cmd}'
        if delegate_cmd
        else ":"
    )
    return f"""#!/usr/bin/env bash
# Managed by claudit — wraps Claude Code statusLine to log 5h/7d rate limits & context usage.
# Original command: {delegate_cmd or "(none)"}
set -u

payload="$(cat)"
events_dir="{events_dir}"
out_file="$events_dir/rate_limits.jsonl"
state_file="$events_dir/.rate_limit_last_state"
machine_id="{machine_id}"

(
    mkdir -p "$events_dir" 2>/dev/null || exit 0
    if command -v jq >/dev/null 2>&1; then
        now_iso="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
        now_epoch="$(date +%s)"
        line="$(printf '%s' "$payload" | jq -c --arg ts "$now_iso" --arg mid "$machine_id" '{{
            sampled_at: $ts,
            machine_id: $mid,
            session_id: (.session_id // null),
            cwd: (.workspace.current_dir // .cwd // null),
            model: (.model.id // .model.display_name // null),
            context_used_pct: (.context_window.used_percentage // null),
            five_hour_pct: (.rate_limits.five_hour.used_percentage // null),
            five_hour_resets_at: (.rate_limits.five_hour.resets_at // null),
            seven_day_pct: (.rate_limits.seven_day.used_percentage // null),
            seven_day_resets_at: (.rate_limits.seven_day.resets_at // null)
        }}' 2>/dev/null)" || exit 0

        sig="$(printf '%s' "$line" | jq -r '[.session_id, .five_hour_pct, .seven_day_pct, .context_used_pct] | join("|")' 2>/dev/null)"
        prev_sig=""
        prev_epoch=0
        if [ -f "$state_file" ]; then
            IFS=$'\\t' read -r prev_epoch prev_sig < "$state_file" 2>/dev/null || true
        fi
        elapsed=$(( now_epoch - prev_epoch ))
        if [ "$sig" != "$prev_sig" ] || [ "$elapsed" -ge 30 ]; then
            printf '%s\\n' "$line" >> "$out_file" 2>/dev/null || true
            printf '%s\\t%s\\n' "$now_epoch" "$sig" > "$state_file" 2>/dev/null || true
        fi
    fi
) >/dev/null 2>&1

{delegate_block}
"""


def _session_hook_script_content(cfg: ClauditConfig) -> str:
    events_dir = str(cfg.events_dir)
    claude_dir = str(cfg.claude_dir)
    machine_id = cfg.machine_id
    return f"""#!/usr/bin/env python3
\"\"\"Managed by claudit — logs installed/enabled plugin versions & config hashes on SessionStart.\"\"\"
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

EVENTS_DIR = Path({events_dir!r})
CLAUDE_DIR = Path({claude_dir!r})
MACHINE_ID = {machine_id!r}


def sha16(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def main() -> None:
    try:
        raw_in = sys.stdin.read()
        hook_payload = json.loads(raw_in) if raw_in.strip() else {{}}
    except Exception:
        hook_payload = {{}}

    settings_path = CLAUDE_DIR / "settings.json"
    plugins_path = CLAUDE_DIR / "plugins" / "installed_plugins.json"
    claude_md_path = CLAUDE_DIR / "CLAUDE.md"

    enabled_map = {{}}
    default_model = None
    if settings_path.is_file():
        try:
            sdata = json.loads(settings_path.read_text(encoding="utf-8"))
            enabled_map = {{k: bool(v) for k, v in (sdata.get("enabledPlugins") or {{}}).items()}}
            default_model = sdata.get("model")
        except Exception:
            pass

    plugins = []
    if plugins_path.is_file():
        try:
            pdata = json.loads(plugins_path.read_text(encoding="utf-8"))
            for pid, entries in (pdata.get("plugins") or {{}}).items():
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    plugins.append({{
                        "plugin_id": pid,
                        "version": entry.get("version"),
                        "git_commit_sha": entry.get("gitCommitSha"),
                        "scope": entry.get("scope"),
                        "enabled": enabled_map.get(pid, True),
                    }})
        except Exception:
            pass

    record = {{
        "snapshot_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "machine_id": MACHINE_ID,
        "session_id": hook_payload.get("session_id"),
        "cwd": hook_payload.get("cwd"),
        "claude_version": hook_payload.get("version"),
        "default_model": default_model,
        "claude_md_sha256": sha16(claude_md_path),
        "settings_sha256": sha16(settings_path),
        "plugins": plugins,
    }}

    EVENTS_DIR.mkdir(parents=True, exist_ok=True)
    with (EVENTS_DIR / "session_env.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\\n")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
"""


def get_collector_status(cfg: ClauditConfig) -> CollectorStatus:
    bdir = _bin_dir(cfg)
    sl_script = bdir / "statusline-tap.sh"
    sh_script = bdir / "session-start-hook.py"

    settings_path = cfg.claude_dir / "settings.json"
    current_sl_cmd: str | None = None
    sl_installed = False
    sh_installed = False

    if settings_path.is_file():
        try:
            sdata = json.loads(settings_path.read_text(encoding="utf-8"))
            sl = sdata.get("statusLine") or {}
            if isinstance(sl, dict):
                current_sl_cmd = sl.get("command")
                if current_sl_cmd and str(sl_script) in current_sl_cmd:
                    sl_installed = True
            hooks = (sdata.get("hooks") or {}).get("SessionStart") or []
            for group in hooks:
                for h in (group.get("hooks") or []):
                    if str(sh_script) in str(h.get("command") or ""):
                        sh_installed = True
        except Exception:
            pass

    return CollectorStatus(
        bin_dir=bdir,
        statusline_script=sl_script,
        session_hook_script=sh_script,
        statusline_installed=sl_installed,
        session_hook_installed=sh_installed,
        rate_limit_events=_count_lines(cfg.events_dir / "rate_limits.jsonl"),
        session_env_events=_count_lines(cfg.events_dir / "session_env.jsonl"),
        current_statusline_command=current_sl_cmd,
    )


def install_collectors(cfg: ClauditConfig, *, dry_run: bool = False) -> dict[str, Any]:
    """Install lightweight opt-in statusLine tap and SessionStart hook into ~/.claude/settings.json."""
    bdir = _bin_dir(cfg)
    sl_script = bdir / "statusline-tap.sh"
    sh_script = bdir / "session-start-hook.py"
    settings_path = cfg.claude_dir / "settings.json"

    sdata: dict[str, Any] = {}
    if settings_path.is_file():
        sdata = json.loads(settings_path.read_text(encoding="utf-8"))

    existing_sl_cmd: str | None = None
    if isinstance(sdata.get("statusLine"), dict):
        cmd = sdata["statusLine"].get("command")
        if cmd and str(sl_script) not in cmd:
            existing_sl_cmd = cmd
        elif cmd and str(sl_script) in cmd and sl_script.is_file():
            # Preserve previously recorded original command if re-installing
            for ln in sl_script.read_text(encoding="utf-8").splitlines():
                if ln.startswith("# Original command: "):
                    orig = ln.removeprefix("# Original command: ").strip()
                    if orig != "(none)":
                        existing_sl_cmd = orig
                    break

    sl_content = _statusline_script_content(cfg, existing_sl_cmd)
    sh_content = _session_hook_script_content(cfg)

    new_sl_cmd = f"bash {sl_script}"
    new_sh_cmd = f"python3 {sh_script}"

    actions = {
        "statusline_script": str(sl_script),
        "session_hook_script": str(sh_script),
        "wrapped_original_statusline": existing_sl_cmd,
        "settings_path": str(settings_path),
        "dry_run": dry_run,
    }

    if dry_run:
        return actions

    bdir.mkdir(parents=True, exist_ok=True)
    cfg.events_dir.mkdir(parents=True, exist_ok=True)

    sl_script.write_text(sl_content, encoding="utf-8")
    sl_script.chmod(sl_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    sh_script.write_text(sh_content, encoding="utf-8")
    sh_script.chmod(sh_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    if settings_path.is_file():
        backup = settings_path.with_name("settings.json.bak-claudit")
        if not backup.exists():
            shutil.copy2(settings_path, backup)

    sdata["statusLine"] = {"type": "command", "command": new_sl_cmd}

    hooks = sdata.setdefault("hooks", {})
    ss_hooks = hooks.setdefault("SessionStart", [])
    already_hooked = any(
        str(sh_script) in str(h.get("command") or "")
        for g in ss_hooks
        if isinstance(g, dict)
        for h in (g.get("hooks") or [])
        if isinstance(h, dict)
    )
    if not already_hooked:
        ss_hooks.append({"hooks": [{"type": "command", "command": new_sh_cmd}]})

    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(sdata, indent=2) + "\n", encoding="utf-8")
    return actions


def uninstall_collectors(cfg: ClauditConfig) -> dict[str, Any]:
    """Remove claudit hooks/statusline tap from ~/.claude/settings.json and restore original statusLine."""
    bdir = _bin_dir(cfg)
    sl_script = bdir / "statusline-tap.sh"
    sh_script = bdir / "session-start-hook.py"
    settings_path = cfg.claude_dir / "settings.json"

    restored_cmd: str | None = None
    if sl_script.is_file():
        for ln in sl_script.read_text(encoding="utf-8").splitlines():
            if ln.startswith("# Original command: "):
                orig = ln.removeprefix("# Original command: ").strip()
                if orig != "(none)":
                    restored_cmd = orig
                break

    if settings_path.is_file():
        sdata = json.loads(settings_path.read_text(encoding="utf-8"))
        sl = sdata.get("statusLine")
        if isinstance(sl, dict) and str(sl_script) in str(sl.get("command") or ""):
            if restored_cmd:
                sdata["statusLine"]["command"] = restored_cmd
            else:
                sdata.pop("statusLine", None)

        hooks = sdata.get("hooks")
        if isinstance(hooks, dict) and isinstance(hooks.get("SessionStart"), list):
            new_groups = []
            for g in hooks["SessionStart"]:
                if not isinstance(g, dict):
                    continue
                filtered = [
                    h
                    for h in (g.get("hooks") or [])
                    if not (isinstance(h, dict) and str(sh_script) in str(h.get("command") or ""))
                ]
                if filtered:
                    g_copy = dict(g)
                    g_copy["hooks"] = filtered
                    new_groups.append(g_copy)
            if new_groups:
                hooks["SessionStart"] = new_groups
            else:
                hooks.pop("SessionStart", None)

        settings_path.write_text(json.dumps(sdata, indent=2) + "\n", encoding="utf-8")

    return {"restored_statusline": restored_cmd, "settings_path": str(settings_path)}
