"""Read-only SDLC telemetry reporting exporter (ClusterDomainReport v1.0.0)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field

from sandbox_init.test_planner import resolve_default_db_path


class ClusterDomainReport(BaseModel):
    """Standardized v1.0.0 cross-cluster domain health and metrics report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0.0"] = "1.0.0"
    repo: str = Field(min_length=1)
    domain: str = Field(min_length=1)
    generated_at_utc: str = Field(min_length=1)
    status: Literal["OK", "WARN", "ERROR"]
    metrics: dict[str, Any]
    alerts: list[str] = Field(default_factory=list)


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def export_sdlc_report(
    db_path: Path | str | None = None,
) -> ClusterDomainReport:
    """Export read-only SDLC test telemetry metrics from DuckDB.

    Args:
        db_path: Optional path to test_telemetry.duckdb. Uses the standard
            telemetry resolver when omitted.

    Returns:
        Schema-validated ClusterDomainReport (v1.0.0) without mutating or
        creating any DuckDB file on disk.
    """
    ts = _utc_now_iso()
    resolved = resolve_default_db_path(db_path)
    empty_metrics: dict[str, Any] = {
        "total_runs": 0,
        "total_timings": 0,
        "failed_runs": 0,
        "total_failures": 0,
        "total_duration_ms": 0,
        "repos_observed": [],
    }

    if isinstance(resolved, str) or not resolved.is_file():
        return ClusterDomainReport(
            repo="sandbox-init",
            domain="sdlc_telemetry",
            generated_at_utc=ts,
            status="WARN",
            metrics=empty_metrics,
            alerts=["SDLC_TELEMETRY_DB_MISSING"],
        )

    # INVARIANT: Open strictly read_only=True to avoid file mutations or locks.
    conn = duckdb.connect(str(resolved), read_only=True)
    try:
        table_rows = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main'"
        ).fetchall()
        tables = {str(row[0]) for row in table_rows}

        total_runs = 0
        failed_runs = 0
        total_failures = 0
        total_duration_ms = 0
        repos_observed: list[str] = []
        total_timings = 0

        if "test_runs" in tables:
            agg = conn.execute(
                "SELECT COUNT(*), "
                "COALESCE(SUM(CASE WHEN failed_count > 0 THEN 1 ELSE 0 END), 0), "
                "COALESCE(SUM(failed_count), 0), "
                "COALESCE(SUM(total_duration_ms), 0) "
                "FROM test_runs"
            ).fetchone()
            if agg is not None:
                total_runs = int(agg[0])
                failed_runs = int(agg[1])
                total_failures = int(agg[2])
                total_duration_ms = int(agg[3])
            repo_rows = conn.execute(
                "SELECT DISTINCT repo FROM test_runs ORDER BY repo ASC"
            ).fetchall()
            repos_observed = [str(row[0]) for row in repo_rows]

        if "test_timings" in tables:
            t_row = conn.execute("SELECT COUNT(*) FROM test_timings").fetchone()
            if t_row is not None:
                total_timings = int(t_row[0])
    finally:
        conn.close()

    metrics: dict[str, Any] = {
        "total_runs": total_runs,
        "total_timings": total_timings,
        "failed_runs": failed_runs,
        "total_failures": total_failures,
        "total_duration_ms": total_duration_ms,
        "repos_observed": repos_observed,
    }

    if total_runs == 0:
        return ClusterDomainReport(
            repo="sandbox-init",
            domain="sdlc_telemetry",
            generated_at_utc=ts,
            status="WARN",
            metrics=metrics,
            alerts=["SDLC_TELEMETRY_EMPTY_DB"],
        )

    if failed_runs > 0:
        return ClusterDomainReport(
            repo="sandbox-init",
            domain="sdlc_telemetry",
            generated_at_utc=ts,
            status="ERROR",
            metrics=metrics,
            alerts=[f"SDLC_FAILED_RUNS:{failed_runs}"],
        )

    return ClusterDomainReport(
        repo="sandbox-init",
        domain="sdlc_telemetry",
        generated_at_utc=ts,
        status="OK",
        metrics=metrics,
        alerts=[],
    )
