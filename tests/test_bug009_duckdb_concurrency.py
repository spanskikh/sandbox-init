from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import pytest

from sandbox_init import server
from sandbox_init.contracts import AllocationProposal, NodeMemorySnapshot
from sandbox_init.store import AuditStore
from sandbox_init.verifier import verify_allocation


def _sample_verdict(llm_ram_gb: int = 8) -> AllocationProposal:
    return AllocationProposal(
        node="hippo",
        llm_ram_gb=llm_ram_gb,
        db_ram_gb=4,
        total_budget_gb=24,
        reserve_gb=4,
    )


def test_audit_store_bootstraps_nested_parent_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nested_db = tmp_path / "nested" / "dir" / "audit.duckdb"
    assert not nested_db.parent.exists()

    store = AuditStore(nested_db)
    try:
        verdict = verify_allocation(_sample_verdict(8))
        store.record(verdict)
        assert store.count_by_status() == {"SAT": 1}
    finally:
        store.close()

    assert nested_db.parent.is_dir()
    assert nested_db.is_file()

    # Verify FastMCP tool path with AUDIT_DB_PATH in another missing nested dir
    tool_db = tmp_path / "deep" / "mcp" / "tool_audit.duckdb"
    assert not tool_db.parent.exists()
    monkeypatch.setenv("AUDIT_DB_PATH", str(tool_db))
    monkeypatch.setattr(server, "DB_PATH", str(tool_db))
    result = server.check_cluster_allocation(
        node="hippo",
        llm_ram_gb=8,
        db_ram_gb=4,
        total_budget_gb=24,
        reserve_gb=4,
    )
    assert result["status"] == "SAT"
    assert tool_db.is_file()


def test_audit_store_concurrent_multithreaded_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent" / "audit.duckdb"
    worker_count = 8
    writes_per_worker = 4
    total_writes = worker_count * writes_per_worker

    def _write_separate_stores(idx: int) -> None:
        store = AuditStore(db_path)
        try:
            verdict = verify_allocation(_sample_verdict(llm_ram_gb=6 + (idx % 4)))
            store.record(verdict)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(_write_separate_stores, i) for i in range(total_writes)]
        for fut in futures:
            fut.result()

    verifier_store = AuditStore(db_path)
    try:
        assert verifier_store.count_by_status() == {"SAT": total_writes}
    finally:
        verifier_store.close()

    # Also verify concurrent writes on a shared AuditStore instance
    shared_store = AuditStore(db_path)
    try:

        def _write_shared_snapshot(idx: int) -> None:
            snap = NodeMemorySnapshot(
                node="hippo",
                total_gb=24.0,
                available_gb=10.0 + (idx % 3),
                used_gb=14.0 - (idx % 3),
                min_headroom_gb=4.0,
                within_budget=True,
            )
            shared_store.record_snapshot(snap)

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            snap_futs = [pool.submit(_write_shared_snapshot, i) for i in range(total_writes)]
            for fut in snap_futs:
                fut.result()

        assert shared_store.count_snapshots() == total_writes
    finally:
        shared_store.close()


def test_audit_store_retries_transient_duckdb_io_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "retry_dir" / "audit.duckdb"
    real_connect = duckdb.connect
    attempts = {"count": 0}

    def _flaky_connect(database: str = ":memory:") -> duckdb.DuckDBPyConnection:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise duckdb.IOException("Could not set lock on file")
        return real_connect(database)

    monkeypatch.setattr(duckdb, "connect", _flaky_connect)
    store = AuditStore(db_path)
    try:
        store.record(verify_allocation(_sample_verdict(8)))
        assert store.count_by_status() == {"SAT": 1}
    finally:
        store.close()

    assert attempts["count"] >= 3
