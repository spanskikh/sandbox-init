from __future__ import annotations

from pathlib import Path

import duckdb

from sandbox_init.contracts import (
    NodeMemorySnapshot,
    RagBenchmarkTelemetry,
    VerificationVerdict,
)


class AuditStore:
    """Local append-only verification and telemetry log in DuckDB."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._conn = duckdb.connect(str(db_path))
        self._conn.execute("SET memory_limit='512MB'; SET threads=2;")
        self._conn.execute(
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

        self._conn.execute(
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

        self._conn.execute(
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

        self._conn.execute(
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

        self._conn.execute(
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

    def record_snapshot(self, snap: NodeMemorySnapshot) -> None:
        self._conn.execute(
            """
            INSERT INTO node_memory_snapshots (
                node, total_gb, available_gb, used_gb, min_headroom_gb, within_budget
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
        row = self._conn.execute("SELECT COUNT(*) FROM node_memory_snapshots").fetchone()
        return int(row[0]) if row else 0

    def record_rag_benchmark(self, bench: RagBenchmarkTelemetry) -> None:
        self._conn.execute(
            """
            INSERT INTO rag_benchmarks (
                suite_name, mode, query_count, recall_at_k, mrr, p95_latency_ms, passed_gate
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
        row = self._conn.execute("SELECT COUNT(*) FROM rag_benchmarks").fetchone()
        return int(row[0]) if row else 0

    def record(self, verdict: VerificationVerdict) -> None:
        p = verdict.proposal
        self._conn.execute(
            """
            INSERT INTO verdicts (
                node, status, llm_ram_gb, db_ram_gb, total_budget_gb, slack_gb, counterexample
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
        rows = self._conn.execute(query).fetchall()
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
        self._conn.execute(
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

    def count_orchestration_traces(
        self, trace_id: str | None = None
    ) -> int:
        if trace_id is None:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM orchestration_traces"
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM orchestration_traces WHERE trace_id = ?",
                [trace_id],
            ).fetchone()
        return int(row[0]) if row else 0

    def fetch_orchestration_traces(
        self, trace_id: str
    ) -> list[dict[str, object]]:
        rows = self._conn.execute(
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
        self._conn.execute(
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
        if campaign_id is None:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM redteam_audits"
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM redteam_audits WHERE campaign_id = ?",
                [campaign_id],
            ).fetchone()
        return int(row[0]) if row else 0

    def fetch_redteam_audits(
        self, campaign_id: str
    ) -> list[dict[str, object]]:
        rows = self._conn.execute(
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

    def close(self) -> None:
        self._conn.close()
