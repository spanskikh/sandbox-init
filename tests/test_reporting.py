"""Red-phase tests for sandbox_init.reporting (CR-052 / AC-04)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from pydantic import ValidationError

from sandbox_init.reporting import ClusterDomainReport, export_sdlc_report
from sandbox_init.test_planner import TestTelemetryStore


def _write_junit_xml(path: Path, *, include_failure: bool = False) -> Path:
    """Write a minimal JUnit XML artifact for TestTelemetryStore ingestion.

    Args:
        path: Output XML file path inside tmp_path.
        include_failure: Whether to include a failing testcase node.

    Returns:
        Path to the created JUnit XML file.
    """
    fail_block = (
        '  <testcase classname="tests.test_demo" name="test_fail" time="0.12">'
        '<failure message="boom">AssertionError</failure></testcase>\n'
        if include_failure
        else ""
    )
    xml_text = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<testsuite name="pytest" tests="2">\n'
        '  <testcase classname="tests.test_demo" name="test_ok_1" time="0.05"/>\n'
        '  <testcase classname="tests.test_demo" name="test_ok_2" time="0.08"/>\n'
        f"{fail_block}"
        "</testsuite>\n"
    )
    path.write_text(xml_text, encoding="utf-8")
    return path


@pytest.mark.ac("AC-04")
def test_cluster_domain_report_schema_forbids_extra_fields() -> None:
    """Verify ClusterDomainReport enforces schema_version 1.0.0 and extra=forbid."""
    report = ClusterDomainReport(
        repo="sandbox-init",
        domain="sdlc_telemetry",
        generated_at_utc="2026-12-15T18:00:00Z",
        status="OK",
        metrics={"total_runs": 1},
        alerts=[],
    )
    assert report.schema_version == "1.0.0"

    with pytest.raises(ValidationError):
        ClusterDomainReport.model_validate(
            {
                "schema_version": "1.0.0",
                "repo": "sandbox-init",
                "domain": "sdlc_telemetry",
                "generated_at_utc": "2026-12-15T18:00:00Z",
                "status": "OK",
                "metrics": {},
                "alerts": [],
                "extra_unapproved": True,
            }
        )


@pytest.mark.ac("AC-04")
def test_export_sdlc_report_missing_db_safe_fallback(tmp_path: Path) -> None:
    """Verify missing DuckDB returns WARN fallback without creating a file."""
    missing_db = tmp_path / "absent_telemetry.duckdb"
    report = export_sdlc_report(missing_db)
    assert isinstance(report, ClusterDomainReport)
    assert report.schema_version == "1.0.0"
    assert report.repo == "sandbox-init"
    assert report.domain == "sdlc_telemetry"
    assert report.status == "WARN"
    assert report.metrics["total_runs"] == 0
    assert len(report.alerts) >= 1
    assert not missing_db.exists()


@pytest.mark.ac("AC-04")
def test_export_sdlc_report_read_only_duckdb_behavior(tmp_path: Path) -> None:
    """Verify export_sdlc_report reads DuckDB in read-only mode without mutation."""
    db_path = tmp_path / "test_telemetry.duckdb"
    xml_path = _write_junit_xml(tmp_path / "pass.xml", include_failure=False)
    store = TestTelemetryStore(db_path)
    store.ingest_junit_xml(xml_path, repo="sandbox-init", run_id="run-pass-1")

    before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    report = export_sdlc_report(db_path)
    after_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

    assert before_sha == after_sha
    assert report.repo == "sandbox-init"
    assert report.domain == "sdlc_telemetry"
    assert report.status == "OK"
    assert report.metrics["total_runs"] == 1
    assert report.metrics["total_timings"] == 2
    assert report.metrics["failed_runs"] == 0
    assert report.alerts == []


@pytest.mark.ac("AC-04")
def test_export_sdlc_report_flags_failed_runs(tmp_path: Path) -> None:
    """Verify failed test runs escalate status and emit alerts."""
    db_path = tmp_path / "test_telemetry_fail.duckdb"
    xml_path = _write_junit_xml(tmp_path / "fail.xml", include_failure=True)
    store = TestTelemetryStore(db_path)
    store.ingest_junit_xml(xml_path, repo="sandbox-init", run_id="run-fail-1")

    report = export_sdlc_report(db_path)
    assert report.status in {"WARN", "ERROR"}
    assert report.metrics["failed_runs"] == 1
    assert len(report.alerts) >= 1
