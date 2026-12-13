"""CLI interface for claudit."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, MofNCompleteColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
import typer

from claudit.analytics import (
    QueryFilter,
    get_breakdowns,
    get_correlations,
    get_overview,
    get_plugin_impact,
)
from claudit.collectors import (
    get_collector_status,
    install_collectors,
    uninstall_collectors,
)
from claudit.config import (
    DEFAULT_CONFIG_PATH,
    default_config_toml,
    load_config,
)
from claudit.db import Database
from claudit.ingest_claude import ingest_claude_logs
from claudit.ingest_git import ingest_git_repos
from claudit.sync_merge import merge_databases, push_to_remote

app = typer.Typer(
    name="claudit",
    help="Audit, monitor, and evaluate Claude Code output, waste, churn, and ROI over time.",
    no_args_is_help=True,
)
collectors_app = typer.Typer(help="Manage opt-in live collectors (rate-limit statusline tap & SessionStart hook).")
config_app = typer.Typer(help="Inspect or initialize claudit configuration.")
app.add_typer(collectors_app, name="collectors")
app.add_typer(config_app, name="config")

console = Console()


def _fmt_num(val: int | float | None) -> str:
    if val is None:
        return "—"
    if abs(val) >= 1_000_000_000:
        return f"{val / 1_000_000_000:.2f}B"
    if abs(val) >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if abs(val) >= 1_000:
        return f"{val / 1_000:.1f}K"
    if isinstance(val, float):
        return f"{val:.1f}"
    return str(val)


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "—"
    return f"{val * 100:.1f}%"


@app.command()
def sync(
    config_file: Optional[Path] = typer.Option(None, "--config", "-c", help="Path to config.toml"),
    db_path: Optional[Path] = typer.Option(None, "--db", help="Override SQLite DB path"),
    force: bool = typer.Option(False, "--force", help="Re-ingest all Claude JSONL files from scratch"),
    skip_git: bool = typer.Option(False, "--skip-git", help="Skip scanning git repos and churn"),
    since_days: int = typer.Option(180, "--since-days", help="Git history lookback window in days"),
    push: bool = typer.Option(False, "--push", help="Push synced snapshot to configured remote server"),
) -> None:
    """Incrementally ingest Claude Code session logs, collector events, and auto-discovered git repos."""
    cfg = load_config(config_file)
    if db_path:
        cfg.db_path = db_path
    db = Database(cfg.db_path)

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold cyan]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
        transient=True,
    ) as progress:
        task_id = progress.add_task("Ingesting Claude Code logs...", total=None)

        def _on_progress(done: int, total: int) -> None:
            progress.update(task_id, completed=done, total=total)

        c_stats = ingest_claude_logs(db, cfg, force=force, progress_cb=_on_progress)

    console.print(
        f"[green]Claude logs synced[/green] ({cfg.machine_id}): "
        f"{c_stats.files_ingested} ingested, {c_stats.files_skipped} unchanged "
        f"({c_stats.api_calls_upserted} API calls, {c_stats.tool_events_upserted} tools, "
        f"{c_stats.rate_limit_samples_upserted} rate-limit samples, "
        f"{c_stats.repos_discovered} git repos discovered)"
    )
    if c_stats.errors:
        console.print(f"[yellow]Warnings ({len(c_stats.errors)}):[/yellow] {c_stats.errors[:3]}")

    if not skip_git:
        with console.status("[bold cyan]Scanning git repositories, code survival, and churn..."):
            g_stats = ingest_git_repos(db, cfg, since_days=since_days)
        surv_pct = (
            f"{(g_stats.written_lines_survived / g_stats.written_lines_checked * 100):.1f}%"
            if g_stats.written_lines_checked > 0
            else "n/a"
        )
        console.print(
            f"[green]Git synced[/green]: {g_stats.repos_scanned} repos, "
            f"{g_stats.commits_ingested} commits, "
            f"{g_stats.written_lines_survived}/{g_stats.written_lines_checked} Claude lines surviving ({surv_pct}), "
            f"{g_stats.churn_windows_computed} churn windows"
        )
        if g_stats.errors:
            console.print(f"[yellow]Git warnings ({len(g_stats.errors)}):[/yellow] {g_stats.errors[:3]}")

    if push:
        if not cfg.remote_url:
            console.print("[red]No remote.url configured in config.toml or CLAUDIT_REMOTE_URL[/red]")
            raise typer.Exit(1)
        with console.status(f"[bold cyan]Pushing snapshot to {cfg.remote_url}..."):
            res = push_to_remote(db, cfg.remote_url, token=cfg.remote_token)
        console.print(
            f"[green]Pushed[/green] {res.get('uploaded_bytes', 0):,} bytes to {cfg.remote_url}"
        )


@app.command()
def report(
    config_file: Optional[Path] = typer.Option(None, "--config", "-c"),
    db_path: Optional[Path] = typer.Option(None, "--db"),
    since: Optional[str] = typer.Option(None, "--since", help="Start date (YYYY-MM-DD)"),
    until: Optional[str] = typer.Option(None, "--until", help="End date (YYYY-MM-DD)"),
    machine: list[str] = typer.Option([], "--machine", "-m", help="Filter by machine_id"),
    repo: list[str] = typer.Option([], "--repo", "-r", help="Filter by repo_key"),
    model: list[str] = typer.Option([], "--model", help="Filter by model"),
) -> None:
    """Display a summary report of tokens, usage limits, prod/test/temp LOC, churn, plugins, and correlations."""
    cfg = load_config(config_file)
    if db_path:
        cfg.db_path = db_path
    db = Database(cfg.db_path)

    flt = QueryFilter(machines=machine, repos=repo, models=model, since=since, until=until)
    ov = get_overview(db, flt)
    bd = get_breakdowns(db, flt)
    corr = get_correlations(db, flt, granularity="session")
    plug = get_plugin_impact(db, flt)

    tok = ov["tokens"]
    code = ov["code"]
    churn = ov["churn"]
    eff = ov["efficiency"]
    rl = ov["rate_limits"]

    rw_ratio = eff["read_to_write_ratio"]
    rw_str = f"{rw_ratio:.1f}x" if rw_ratio is not None else "—"
    summary_lines = [
        f"[bold]Sessions:[/bold] {ov['sessions']}   [bold]API Calls:[/bold] {ov['api_calls']}   "
        f"[bold]Compactions:[/bold] {ov['compactions']}   [bold]Duration:[/bold] {ov['total_duration_hours']}h",
        f"[bold]Tokens:[/bold] Total {_fmt_num(tok['total'])} | Weighted {_fmt_num(tok['weighted'])} | "
        f"Out {_fmt_num(tok['output'])} (Thinking {_fmt_pct(tok['thinking_share'])}) | "
        f"Cache Hit {_fmt_pct(tok['cache_hit_rate'])} | Subagent {_fmt_pct(tok['subagent_share'])}",
        f"[bold]Usage Limits:[/bold] {rl['samples']} samples | "
        f"5h Δ {rl['total_5h_delta_pct']:.1f}% (peak {rl['peak_5h_pct'] if rl['peak_5h_pct'] is not None else '—'}%) | "
        f"7d Δ {rl['total_7d_delta_pct']:.1f}% (peak {rl['peak_7d_pct'] if rl['peak_7d_pct'] is not None else '—'}%)",
        f"[bold]Lines Written (Claude):[/bold] Total {_fmt_num(code['total_lines_written'])} | "
        f"[green]Prod {_fmt_num(code['prod_lines_written'])}[/green] | "
        f"[cyan]Test {_fmt_num(code['test_lines_written'])}[/cyan] | "
        f"[yellow]Temp/Trash {_fmt_num(code['temp_lines_written'])}[/yellow] | "
        f"Doc {_fmt_num(code['doc_lines_written'])}",
        f"[bold]Git Landed:[/bold] {code['git_commits_total']} commits ({code['git_commits_claude']} Claude-assisted) | "
        f"Prod +{_fmt_num(code['git_prod_added'])}/-{_fmt_num(code['git_prod_deleted'])} | "
        f"Test +{_fmt_num(code['git_test_added'])}/-{_fmt_num(code['git_test_deleted'])}",
        f"[bold]Survival & Churn:[/bold] Claude HEAD Survival [bold]{_fmt_pct(churn['claude_survival_rate'])}[/bold] "
        f"({churn['claude_lines_survived']}/{churn['claude_lines_tracked']}) | "
        f"7d Git Churn {_fmt_pct(churn['git_churn_7d'])} | 30d Git Churn {_fmt_pct(churn['git_churn_30d'])}",
        f"[bold]Efficiency:[/bold] {_fmt_num(eff['weighted_tokens_per_surviving_prod_loc'])} weighted tok / surviving prod LOC | "
        f"Waste Ratio {_fmt_pct(eff['waste_ratio'])} | Tool Error Rate {_fmt_pct(eff['tool_error_rate'])} | "
        f"Read:Write {rw_str}",
    ]
    console.print(Panel("\n".join(summary_lines), title="claudit Summary", border_style="cyan"))

    if bd["by_repo"]:
        t = Table(title="Repositories", show_lines=False)
        t.add_column("Repo", style="bold")
        t.add_column("Sessions", justify="right")
        t.add_column("Weighted Tok", justify="right")
        t.add_column("Prod LOC", justify="right", style="green")
        t.add_column("Test LOC", justify="right", style="cyan")
        t.add_column("Temp LOC", justify="right", style="yellow")
        t.add_column("Survival", justify="right")
        t.add_column("Tok / Prod LOC", justify="right")
        for r in bd["by_repo"][:12]:
            t.add_row(
                r["display_name"],
                str(r["sessions"]),
                _fmt_num(r["weighted_tokens"]),
                _fmt_num(r["prod_lines"]),
                _fmt_num(r["test_lines"]),
                _fmt_num(r["temp_lines"]),
                _fmt_pct(r["survival_rate"]),
                _fmt_num(r["tokens_per_prod_loc"]),
            )
        console.print(t)

    if bd["by_model"]:
        tm = Table(title="Models & Effort")
        tm.add_column("Model", style="bold")
        tm.add_column("Effort")
        tm.add_column("Calls", justify="right")
        tm.add_column("Subagent", justify="right")
        tm.add_column("Output Tok", justify="right")
        tm.add_column("Thinking %", justify="right")
        tm.add_column("Cache Hit", justify="right")
        tm.add_column("Weighted Tok", justify="right")
        for m in bd["by_model"][:12]:
            tm.add_row(
                m["model"],
                m["effort"],
                str(m["api_calls"]),
                str(m["subagent_calls"]),
                _fmt_num(m["output_tokens"]),
                _fmt_pct(m["thinking_share"]),
                _fmt_pct(m["cache_hit_rate"]),
                _fmt_num(m["weighted_tokens"]),
            )
        console.print(tm)

    if corr["correlations"]:
        tc = Table(title="Strongest Metric Relationships (Session-level Pearson r)")
        tc.add_column("Metric X", style="bold")
        tc.add_column("Metric Y", style="bold")
        tc.add_column("r", justify="right")
        tc.add_column("n", justify="right")
        for p in corr["correlations"][:8]:
            color = "green" if p["r"] > 0 else "red"
            tc.add_row(p["x"], p["y"], f"[{color}]{p['r']:+.3f}[/{color}]", str(p["n"]))
        console.print(tc)

    if plug["plugins"]:
        tp = Table(title="Tracked Plugin Versions (Latest)")
        tp.add_column("Plugin", style="bold")
        tp.add_column("Version")
        tp.add_column("Commit")
        tp.add_column("First Seen")
        tp.add_column("Source")
        for p in plug["plugins"][:12]:
            tp.add_row(
                p["plugin_id"],
                str(p["version"] or ""),
                (p["git_commit_sha"] or "")[:8],
                (p["first_seen"] or "")[:10],
                str(p["source"] or ""),
            )
        console.print(tp)


@app.command()
def merge(
    sources: list[Path] = typer.Argument(..., help="One or more SQLite .db files from other machines"),
    config_file: Optional[Path] = typer.Option(None, "--config", "-c"),
    db_path: Optional[Path] = typer.Option(None, "--db", help="Target SQLite DB path"),
) -> None:
    """Idempotently merge claudit SQLite databases from multiple machines."""
    cfg = load_config(config_file)
    if db_path:
        cfg.db_path = db_path
    db = Database(cfg.db_path)
    stats = merge_databases(db, sources)
    console.print(
        f"[green]Merged {stats.sources_merged} database(s)[/green] into {cfg.db_path}: "
        + ", ".join(f"{k}={v}" for k, v in stats.rows_merged_by_table.items() if v > 0)
    )


@app.command()
def push(
    to: Optional[str] = typer.Option(None, "--to", help="Remote claudit server URL (e.g. http://host:8420)"),
    token: Optional[str] = typer.Option(None, "--token", help="Optional bearer token"),
    config_file: Optional[Path] = typer.Option(None, "--config", "-c"),
    db_path: Optional[Path] = typer.Option(None, "--db"),
) -> None:
    """Push this machine's SQLite snapshot to a remote claudit dashboard server."""
    cfg = load_config(config_file)
    if db_path:
        cfg.db_path = db_path
    url = to or cfg.remote_url
    if not url:
        console.print("[red]Specify --to <url> or set remote.url in config.toml[/red]")
        raise typer.Exit(1)
    db = Database(cfg.db_path)
    with console.status(f"[bold cyan]Uploading compressed snapshot to {url}..."):
        res = push_to_remote(db, url, token=token or cfg.remote_token)
    console.print(f"[green]Push complete[/green]: {res}")


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", "-H", help="Bind address (use 0.0.0.0 for remote access)"),
    port: int = typer.Option(8420, "--port", "-p", help="Port number"),
    token: Optional[str] = typer.Option(None, "--token", help="Optional bearer token protecting POST /api/ingest"),
    config_file: Optional[Path] = typer.Option(None, "--config", "-c"),
    db_path: Optional[Path] = typer.Option(None, "--db"),
) -> None:
    """Run the remote-viewable web dashboard and multi-machine ingest API."""
    import uvicorn

    from claudit.server import create_app

    cfg = load_config(config_file)
    if db_path:
        cfg.db_path = db_path
    ingest_token = token or cfg.remote_token
    fastapi_app = create_app(cfg.db_path, ingest_token=ingest_token)
    console.print(
        f"[bold green]claudit dashboard[/bold green] listening on [cyan]http://{host}:{port}[/cyan] "
        f"(DB: {cfg.db_path})"
    )
    if host == "0.0.0.0" and not ingest_token:
        console.print("[yellow]Tip:[/yellow] set --token or CLAUDIT_REMOTE_TOKEN to protect POST /api/ingest.")
    uvicorn.run(fastapi_app, host=host, port=port, log_level="info")


@collectors_app.command("status")
def collectors_status(config_file: Optional[Path] = typer.Option(None, "--config", "-c")) -> None:
    """Show whether live rate-limit and plugin-snapshot collectors are installed."""
    cfg = load_config(config_file)
    st = get_collector_status(cfg)
    t = Table(title="Live Collectors Status")
    t.add_column("Collector", style="bold")
    t.add_column("Installed")
    t.add_column("Events Logged", justify="right")
    t.add_column("Script")
    t.add_row(
        "StatusLine rate-limit tap",
        "[green]Yes[/green]" if st.statusline_installed else "[yellow]No[/yellow]",
        str(st.rate_limit_events),
        str(st.statusline_script),
    )
    t.add_row(
        "SessionStart plugin hook",
        "[green]Yes[/green]" if st.session_hook_installed else "[yellow]No[/yellow]",
        str(st.session_env_events),
        str(st.session_hook_script),
    )
    console.print(t)


@collectors_app.command("install")
def collectors_install(
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview changes without modifying ~/.claude/settings.json"),
    config_file: Optional[Path] = typer.Option(None, "--config", "-c"),
) -> None:
    """Install lightweight opt-in statusLine tap & SessionStart hook (backs up settings.json first)."""
    cfg = load_config(config_file)
    res = install_collectors(cfg, dry_run=dry_run)
    prefix = "[yellow]Dry run[/yellow]" if dry_run else "[green]Collectors installed[/green]"
    console.print(f"{prefix}:")
    for k, v in res.items():
        console.print(f"  {k}: {v}")


@collectors_app.command("uninstall")
def collectors_uninstall(config_file: Optional[Path] = typer.Option(None, "--config", "-c")) -> None:
    """Remove claudit hooks from ~/.claude/settings.json and restore original statusLine."""
    cfg = load_config(config_file)
    res = uninstall_collectors(cfg)
    console.print(f"[green]Collectors removed[/green]: {res}")


@config_app.command("init")
def config_init(
    path: Path = typer.Option(DEFAULT_CONFIG_PATH, "--path", help="Config file path to create"),
    force: bool = typer.Option(False, "--force", help="Overwrite existing config"),
) -> None:
    """Write a starter ~/.config/claudit/config.toml file."""
    path = path.expanduser()
    if path.exists() and not force:
        console.print(f"[yellow]Config already exists at {path}[/yellow] (use --force to overwrite)")
        raise typer.Exit(1)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(default_config_toml(), encoding="utf-8")
    console.print(f"[green]Wrote starter config to {path}[/green]")


@config_app.command("show")
def config_show(config_file: Optional[Path] = typer.Option(None, "--config", "-c")) -> None:
    """Show effective claudit configuration."""
    cfg = load_config(config_file)
    console.print(
        Panel(
            f"machine_id: {cfg.machine_id}\n"
            f"db_path:    {cfg.db_path}\n"
            f"claude_dir: {cfg.claude_dir}\n"
            f"events_dir: {cfg.events_dir}\n"
            f"remote_url: {cfg.remote_url or '(none)'}\n"
            f"repos overrides: {list(cfg.repos.keys()) or '(none)'}\n"
            f"custom languages: {list(cfg.custom_languages.keys()) or '(none)'}",
            title="Effective claudit Config",
        )
    )


def main() -> None:
    app()


if __name__ == "__main__":
    main()
