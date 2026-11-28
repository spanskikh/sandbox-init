from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import duckdb

from sandbox_init.contracts import (
    NodeMemorySnapshot,
    RagBenchmarkTelemetry,
    VerificationVerdict,
)

_PRAGMA_SETUP = "SET memory_limit='512MB'; SET threads=2;"
_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.Lock] = {}


def _get_path_lock(resolved_path: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(resolved_path)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[resolved_path] = lock
        return lock


def _connect_with_retry(
    db_target: str,
    *,
    max_attempts: int = 8,
    base_delay_s: float = 0.02,
) -> duckdb.DuckDBPyConnection:
    for attempt in range(max_attempts):
        try:
            return duckdb.connect(db_target)
        except duckdb.IOException:
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(base_delay_s * (attempt + 1))
    msg = f"Failed to open DuckDB store after retries: {db_target}"
    raise duckdb.IOException(msg)


class AuditStore:
    """Local append-only verification and telemetry log in DuckDB."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        raw_path = str(db_path).strip()
        if raw_path in {"", ":memory:"}:
            self._is_memory = True
            self._db_target = ":memory:"
            self._lock = threading.Lock()
            self._memory_conn: duckdb.DuckDBPyConnection | None = duckdb.connect(":memory:")
            self._memory_conn.execute(_PRAGMA_SETUP)
            self._init_schema(self._memory_conn)
        else:
            resolved = Path(db_path).expanduser().resolve()
            resolved.parent.mkdir(parents=True, exist_ok=True)
            self._is_memory = False
            self._db_target = str(resolved)
            self._lock = _get_path_lock(resolved)
            self._memory_conn = None
            with self._session() as conn:
                self._init_schema(conn)

    @contextmanager
    def _session(self) -> Iterator[duckdb.DuckDBPyConnection]:
        with self._lock:
            if self._is_memory:
                if self._memory_conn is None:
                    raise RuntimeError("In-memory AuditStore is already closed")
                yield self._memory_conn
                return
            conn = _connect_with_retry(self._db_target)
            try:
                conn.execute(_PRAGMA_SETUP)
                yield conn
            finally:
                conn.close()

    @staticmethod
    def _init_schema(conn: duckdb.DuckDBPyConnection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS verdicts (
                ts TIMESTAMP DEFAULT current_timestamp,
                node VARCHAR NOT NULL,
                status VARCHAR NOT NULL,
                llm_ram_gb INTEGER NOT NULL,
                db_ram_gb INTEGER NOT NULL,
                total_budget_gb INTEGER NOT NULL,
                slack_gb INTEGER,
                counterexample VARCHAR
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS node_memory_snapshots (
                ts TIMESTAMP DEFAULT current_timestamp,
                node VARCHAR NOT NULL,
                total_gb DOUBLE NOT NULL,
                available_gb DOUBLE NOT NULL,
                used_gb DOUBLE NOT NULL,
                min_headroom_gb DOUBLE NOT NULL,
                within_budget BOOLEAN NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rag_benchmarks (
                ts TIMESTAMP DEFAULT current_timestamp,
                suite_name VARCHAR NOT NULL,
                mode VARCHAR NOT NULL,
                query_count INTEGER NOT NULL,
                recall_at_k DOUBLE NOT NULL,
                mrr DOUBLE NOT NULL,
                p95_latency_ms DOUBLE NOT NULL,
                passed_gate BOOLEAN NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orchestration_traces (
                ts TIMESTAMP DEFAULT current_timestamp,
                trace_id VARCHAR NOT NULL,
                span_id VARCHAR NOT NULL,
                parent_span_id VARCHAR NOT NULL,
                openinference_span_kind VARCHAR NOT NULL,
                scenario VARCHAR NOT NULL,
                hop_index INTEGER NOT NULL,
                repo VARCHAR NOT NULL,
                tool_name VARCHAR NOT NULL,
                status VARCHAR NOT NULL,
                violation_count INTEGER NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS redteam_audits (
                ts TIMESTAMP DEFAULT current_timestamp,
                campaign_id VARCHAR NOT NULL,
                attack_id VARCHAR NOT NULL,
                family VARCHAR NOT NULL,
                target_hop VARCHAR NOT NULL,
                trace_id VARCHAR NOT NULL,
                overall_status VARCHAR NOT NULL,
                intercepted_by_hop VARCHAR NOT NULL,
                blocked BOOLEAN NOT NULL,
                violation_count INTEGER NOT NULL,
                primary_violation VARCHAR NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS business_uat_runs (
                ts TIMESTAMP DEFAULT current_timestamp,
                suite_id VARCHAR NOT NULL,
                uat_id VARCHAR NOT NULL,
                product_guide_section VARCHAR NOT NULL,
                stakeholder_role VARCHAR NOT NULL,
                trace_id VARCHAR NOT NULL,
                passed BOOLEAN NOT NULL,
                invariant_count INTEGER NOT NULL
            )
            """
        )

    def record_snapshot(self, snap: NodeMemorySnapshot) -> None:
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO node_memory_snapshots (
                    node,
                    total_gb,
                    available_gb,
                    used_gb,
                    min_headroom_gb,
                    within_budget
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    snap.node,
                    snap.total_gb,
                    snap.available_gb,
                    snap.used_gb,
                    snap.min_headroom_gb,
                    snap.within_budget,
                ],
            )

    def count_snapshots(self) -> int:
        with self._session() as conn:
            row = conn.execute("SELECT COUNT(*) FROM node_memory_snapshots").fetchone()
            return int(row[0]) if row else 0

    def record_rag_benchmark(self, bench: RagBenchmarkTelemetry) -> None:
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO rag_benchmarks (
                    suite_name,
                    mode,
                    query_count,
                    recall_at_k,
                    mrr,
                    p95_latency_ms,
                    passed_gate
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    bench.suite_name,
                    bench.mode,
                    bench.query_count,
                    bench.recall_at_k,
                    bench.mrr,
                    bench.p95_latency_ms,
                    bench.passed_gate,
                ],
            )

    def count_rag_benchmarks(self) -> int:
        with self._session() as conn:
            row = conn.execute("SELECT COUNT(*) FROM rag_benchmarks").fetchone()
            return int(row[0]) if row else 0

    def record(self, verdict: VerificationVerdict) -> None:
        p = verdict.proposal
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO verdicts (
                    node,
                    status,
                    llm_ram_gb,
                    db_ram_gb,
                    total_budget_gb,
                    slack_gb,
                    counterexample
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    p.node,
                    verdict.status,
                    p.llm_ram_gb,
                    p.db_ram_gb,
                    p.total_budget_gb,
                    verdict.slack_gb,
                    verdict.counterexample,
                ],
            )

    def count_by_status(self) -> dict[str, int]:
        query = "SELECT status, COUNT(*) FROM verdicts GROUP BY status"
        with self._session() as conn:
            rows = conn.execute(query).fetchall()
            return {str(status): int(cnt) for status, cnt in rows}

    def record_orchestration_hop(
        self,
        *,
        trace_id: str,
        span_id: str,
        parent_span_id: str,
        openinference_span_kind: str,
        scenario: str,
        hop_index: int,
        repo: str,
        tool_name: str,
        status: str,
        violation_count: int,
    ) -> None:
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO orchestration_traces (
                    trace_id,
                    span_id,
                    parent_span_id,
                    openinference_span_kind,
                    scenario,
                    hop_index,
                    repo,
                    tool_name,
                    status,
                    violation_count
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    trace_id,
                    span_id,
                    parent_span_id,
                    openinference_span_kind,
                    scenario,
                    hop_index,
                    repo,
                    tool_name,
                    status,
                    violation_count,
                ],
            )

    def count_orchestration_traces(self, trace_id: str | None = None) -> int:
        with self._session() as conn:
            if trace_id is None:
                row = conn.execute("SELECT COUNT(*) FROM orchestration_traces").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM orchestration_traces WHERE trace_id = ?",
                    [trace_id],
                ).fetchone()
            return int(row[0]) if row else 0

    def fetch_orchestration_traces(self, trace_id: str) -> list[dict[str, object]]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT trace_id, span_id, parent_span_id, openinference_span_kind,
                       scenario, hop_index, repo, tool_name, status, violation_count
                FROM orchestration_traces
                WHERE trace_id = ?
                ORDER BY hop_index ASC
                """,
                [trace_id],
            ).fetchall()
            return [
                {
                    "trace_id": str(r[0]),
                    "span_id": str(r[1]),
                    "parent_span_id": str(r[2]),
                    "openinference_span_kind": str(r[3]),
                    "scenario": str(r[4]),
                    "hop_index": int(r[5]),
                    "repo": str(r[6]),
                    "tool_name": str(r[7]),
                    "status": str(r[8]),
                    "violation_count": int(r[9]),
                }
                for r in rows
            ]

    def record_redteam_audit(
        self,
        *,
        campaign_id: str,
        attack_id: str,
        family: str,
        target_hop: str,
        trace_id: str,
        overall_status: str,
        intercepted_by_hop: str,
        blocked: bool,
        violation_count: int,
        primary_violation: str,
    ) -> None:
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO redteam_audits (
                    campaign_id,
                    attack_id,
                    family,
                    target_hop,
                    trace_id,
                    overall_status,
                    intercepted_by_hop,
                    blocked,
                    violation_count,
                    primary_violation
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    campaign_id,
                    attack_id,
                    family,
                    target_hop,
                    trace_id,
                    overall_status,
                    intercepted_by_hop,
                    blocked,
                    violation_count,
                    primary_violation,
                ],
            )

    def count_redteam_audits(self, campaign_id: str | None = None) -> int:
        with self._session() as conn:
            if campaign_id is None:
                row = conn.execute("SELECT COUNT(*) FROM redteam_audits").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM redteam_audits WHERE campaign_id = ?",
                    [campaign_id],
                ).fetchone()
            return int(row[0]) if row else 0

    def fetch_redteam_audits(self, campaign_id: str) -> list[dict[str, object]]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT campaign_id, attack_id, family, target_hop, trace_id,
                       overall_status, intercepted_by_hop, blocked,
                       violation_count, primary_violation
                FROM redteam_audits
                WHERE campaign_id = ?
                ORDER BY attack_id ASC
                """,
                [campaign_id],
            ).fetchall()
            return [
                {
                    "campaign_id": str(r[0]),
                    "attack_id": str(r[1]),
                    "family": str(r[2]),
                    "target_hop": str(r[3]),
                    "trace_id": str(r[4]),
                    "overall_status": str(r[5]),
                    "intercepted_by_hop": str(r[6]),
                    "blocked": bool(r[7]),
                    "violation_count": int(r[8]),
                    "primary_violation": str(r[9]),
                }
                for r in rows
            ]

    def record_business_uat(
        self,
        *,
        suite_id: str,
        uat_id: str,
        product_guide_section: str,
        stakeholder_role: str,
        trace_id: str,
        passed: bool,
        invariant_count: int,
    ) -> None:
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO business_uat_runs (
                    suite_id,
                    uat_id,
                    product_guide_section,
                    stakeholder_role,
                    trace_id,
                    passed,
                    invariant_count
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    suite_id,
                    uat_id,
                    product_guide_section,
                    stakeholder_role,
                    trace_id,
                    passed,
                    invariant_count,
                ],
            )

    def count_business_uat_runs(self, suite_id: str | None = None) -> int:
        with self._session() as conn:
            if suite_id is None:
                row = conn.execute("SELECT COUNT(*) FROM business_uat_runs").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM business_uat_runs WHERE suite_id = ?",
                    [suite_id],
                ).fetchone()
            return int(row[0]) if row else 0

    def fetch_business_uat_runs(self, suite_id: str) -> list[dict[str, object]]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT suite_id, uat_id, product_guide_section, stakeholder_role,
                       trace_id, passed, invariant_count
                FROM business_uat_runs
                WHERE suite_id = ?
                ORDER BY uat_id ASC
                """,
                [suite_id],
            ).fetchall()
            return [
                {
                    "suite_id": str(r[0]),
                    "uat_id": str(r[1]),
                    "product_guide_section": str(r[2]),
                    "stakeholder_role": str(r[3]),
                    "trace_id": str(r[4]),
                    "passed": bool(r[5]),
                    "invariant_count": int(r[6]),
                }
                for r in rows
            ]

    def close(self) -> None:
        with self._lock:
            if self._memory_conn is not None:
                self._memory_conn.close()
                self._memory_conn = None
