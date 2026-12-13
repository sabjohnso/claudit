"""FastAPI web dashboard and remote multi-machine ingest API for claudit."""

from __future__ import annotations

import gzip
from pathlib import Path
import secrets
import tempfile
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from claudit.analytics import (
    QueryFilter,
    get_breakdowns,
    get_correlations,
    get_filter_options,
    get_overview,
    get_plugin_impact,
    get_timeseries,
)
from claudit.db import Database
from claudit.sync_merge import merge_databases

STATIC_DIR = Path(__file__).parent / "static"


def _build_filter(
    machine: list[str] | None,
    repo: list[str] | None,
    model: list[str] | None,
    since: str | None,
    until: str | None,
) -> QueryFilter:
    return QueryFilter(
        machines=[m for m in (machine or []) if m],
        repos=[r for r in (repo or []) if r],
        models=[m for m in (model or []) if m],
        since=since or None,
        until=until or None,
    )


def create_app(db_path: Path, *, ingest_token: str | None = None) -> FastAPI:
    db = Database(db_path)
    app = FastAPI(title="claudit", version="0.1.0")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "db": str(db.path)}

    @app.get("/api/filters")
    def api_filters() -> dict[str, Any]:
        return get_filter_options(db)

    @app.get("/api/overview")
    def api_overview(
        machine: list[str] | None = Query(default=None),
        repo: list[str] | None = Query(default=None),
        model: list[str] | None = Query(default=None),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
    ) -> dict[str, Any]:
        flt = _build_filter(machine, repo, model, since, until)
        return get_overview(db, flt)

    @app.get("/api/timeseries")
    def api_timeseries(
        bucket: str = Query(default="day"),
        machine: list[str] | None = Query(default=None),
        repo: list[str] | None = Query(default=None),
        model: list[str] | None = Query(default=None),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
    ) -> dict[str, Any]:
        flt = _build_filter(machine, repo, model, since, until)
        return get_timeseries(db, flt, bucket=bucket)

    @app.get("/api/correlations")
    def api_correlations(
        granularity: str = Query(default="session"),
        machine: list[str] | None = Query(default=None),
        repo: list[str] | None = Query(default=None),
        model: list[str] | None = Query(default=None),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
    ) -> dict[str, Any]:
        flt = _build_filter(machine, repo, model, since, until)
        return get_correlations(db, flt, granularity=granularity)

    @app.get("/api/plugins")
    def api_plugins(
        machine: list[str] | None = Query(default=None),
        repo: list[str] | None = Query(default=None),
        model: list[str] | None = Query(default=None),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
    ) -> dict[str, Any]:
        flt = _build_filter(machine, repo, model, since, until)
        return get_plugin_impact(db, flt)

    @app.get("/api/breakdowns")
    def api_breakdowns(
        machine: list[str] | None = Query(default=None),
        repo: list[str] | None = Query(default=None),
        model: list[str] | None = Query(default=None),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
    ) -> dict[str, Any]:
        flt = _build_filter(machine, repo, model, since, until)
        return get_breakdowns(db, flt)

    @app.post("/api/ingest")
    async def api_ingest(request: Request) -> dict[str, Any]:
        """Receive a gzipped (or raw) SQLite snapshot from another machine and merge it idempotently."""
        if ingest_token:
            auth = request.headers.get("Authorization", "")
            expected = f"Bearer {ingest_token}"
            if not secrets.compare_digest(auth, expected):
                raise HTTPException(status_code=401, detail="Invalid or missing bearer token")

        body = await request.body()
        if not body:
            raise HTTPException(status_code=400, detail="Empty payload")

        encoding = request.headers.get("Content-Encoding", "").lower()
        try:
            raw_db = gzip.decompress(body) if encoding == "gzip" or body[:2] == b"\x1f\x8b" else body
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Failed to decompress payload: {exc}") from exc

        if not raw_db.startswith(b"SQLite format 3\x00"):
            raise HTTPException(status_code=400, detail="Payload is not a valid SQLite database")

        with tempfile.TemporaryDirectory(prefix="claudit_ingest_") as tmpdir:
            tmp_db = Path(tmpdir) / "incoming.db"
            tmp_db.write_bytes(raw_db)
            try:
                stats = merge_databases(db, [tmp_db])
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        return {
            "status": "merged",
            "sources_merged": stats.sources_merged,
            "rows_merged": stats.rows_merged_by_table,
        }

    return app
