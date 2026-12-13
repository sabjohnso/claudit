# claudit

Longitudinal auditing, telemetry, and ROI analytics for **Claude Code** across sessions, git repositories, plugins, and multiple machines.

## What `claudit` tracks

- **Tokens & Cost Weight**: input, output, thinking tokens, cache reads, `5m`/`1h` cache creations, cache hit rate, and subagent token share (deduplicated per `requestId`, properly handling `usage.iterations` and `subagents/agent-*.jsonl`).
- **Usage Limit Consumption**: exact `5h` and `7d` rate-limit deltas, peaks, and context window utilization via an opt-in lightweight `statusLine` tap.
- **Code Production (comments & whitespace stripped)**:
  - **Production LOC** vs **Test LOC** vs **Doc / Config** vs **Total raw lines written** across C/C++, Python, OCaml, Racket, `.9score`, Rust, Go, JS/TS, Bash, CMake, etc. (plus custom per-repo language & test-path rules).
- **Churn & Code Survival**:
  - **Claude-to-HEAD survival**: tracks normalized code lines written by Claude via `Write`/`Edit` and measures what percentage survives in `HEAD`.
  - **Git time-horizon churn**: 7-day and 30-day rolling rework rates on production lines.
- **Temporary / Throwaway Code**:
  - Files written to `/tmp` or scratch paths, files written and deleted within the same session, uncommitted/vanished files, and inline throwaway scripts/heredocs executed via `Bash`.
- **Plugin & Version Tracking**:
  - Installed/enabled plugin versions and git commit SHAs (`installed_plugins.json`, plugin cache history, and opt-in `SessionStart` hook snapshots) plus Claude Code versions — overlaid as change-point markers on time-series charts and compared across release eras.
- **Relationships & Correlations**:
  - Interactive X-vs-Y scatter plots with OLS trendlines and Pearson correlation rankings across sessions or days.

## Quickstart

```bash
# Sync local Claude Code logs & auto-discovered git repositories
uv run claudit sync

# Print a rich CLI summary report
uv run claudit report

# Start the remote-viewable web dashboard (bind 0.0.0.0 for LAN/Tailscale, or 127.0.0.1 for SSH tunneling)
uv run claudit serve --host 0.0.0.0 --port 8420 --token your-secret-token
```

## Opt-in live collectors (5h/7d rate limits & per-session plugin snapshots)

Claude Code does not persist `5h`/`7d` rate-limit percentages or historical plugin versions in its session JSONL logs. To log them passively going forward (wrapping your existing `statusLine` command and backing up `~/.claude/settings.json` first):

```bash
uv run claudit collectors status
uv run claudit collectors install --dry-run   # preview first
uv run claudit collectors install             # enable
uv run claudit collectors uninstall           # cleanly restore original settings.json
```

## Multi-machine aggregation

Every table is keyed by `machine_id` and canonical git-remote `repo_key`, so merging across machines is idempotent:

```bash
# Option A: Push directly from a secondary machine to your dashboard server
uv run claudit sync
uv run claudit push --to http://central-host:8420 --token your-secret-token

# Or configure [remote] in ~/.config/claudit/config.toml and run:
uv run claudit sync --push

# Option B: Copy SQLite DBs and merge locally
scp other-machine:~/.local/share/claudit/claudit.db /tmp/other.db
uv run claudit merge /tmp/other.db
```

## Configuration

Generate a starter `~/.config/claudit/config.toml` (and optionally add `.claudit.toml` inside individual repositories for per-repo `test_patterns` or custom language comment rules):

```bash
uv run claudit config init
uv run claudit config show
```
