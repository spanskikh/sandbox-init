from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from sandbox_init import business_uat
from sandbox_init.business_uat import (
    ALL_UAT_SCENARIOS,
    BusinessUatReport,
    main,
    run_business_uat_suite,
    verify_product_guide_traceability,
)
from sandbox_init.manifest import load_cluster_manifest
from sandbox_init.store import AuditStore
from sandbox_init.trace import TRACE_ID_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_business_uat.sh"
CLUSTER_MANIFEST = load_cluster_manifest()


@pytest.mark.slow
@pytest.mark.asyncio
async def test_business_uat_all_seven_scenarios_pass_and_persist_to_duckdb(
    session_business_uat_run: tuple[BusinessUatReport, Path],
) -> None:
    report, uat_db = session_business_uat_run
    expected_uat_count = len(CLUSTER_MANIFEST.uat_scenarios)
    assert report.passed is True
    assert report.total_scenarios == expected_uat_count
    assert report.passed_scenarios == expected_uat_count
    assert report.failed_scenarios == 0
    guide_file = REPO_ROOT.parent / "spanskikh" / "docs" / "PRODUCT_GUIDE.md"
    if guide_file.is_file():
        assert report.product_guide_verified is True
        assert report.product_guide_status == "verified"
    else:
        assert report.product_guide_verified is False
        assert report.product_guide_status == "skipped_missing"
    assert [s.uat_id for s in report.scenarios] == list(ALL_UAT_SCENARIOS)

    by_id = {s.uat_id: s for s in report.scenarios}
    assert by_id["UAT-1"].metrics["hippo_slack_gb"] == 1
    assert by_id["UAT-1"].metrics["parsed_total_gb"] == 24.0
    assert by_id["UAT-1"].metrics["parsed_available_gb"] == 8.5
    assert by_id["UAT-1"].metrics["removed_file_refs"] == 1
    assert by_id["UAT-2"].metrics["policy_audit_fixture_steps"] == 2
    assert by_id["UAT-2"].metrics["repaired_policy_status"] == "SAT"
    assert by_id["UAT-2"].metrics["cbom_pqc_sat_status"] == "SAT"
    assert by_id["UAT-2"].metrics["cbom_pqc_unsat_status"] == "UNSAT"
    assert by_id["UAT-2"].metrics["cbom_pqc_readiness_pct"] == 100.0
    assert "static_two_step_policy_audit_fixture_sat" in by_id["UAT-2"].invariants_verified
    assert "pqc_cbom_readiness_v2_verified" in by_id["UAT-2"].invariants_verified
    assert by_id["UAT-3"].metrics["sneak_in_status"] == "UNSAT"
    assert by_id["UAT-3"].metrics["forged_ssot_status"] == "UNSAT"
    assert by_id["UAT-3"].metrics["grounded_status"] == "SAT"
    assert by_id["UAT-3"].metrics["missing_required_skills"] == ["Kubernetes"]
    assert by_id["UAT-4"].metrics["clean_state"] == "CLEAN"
    assert by_id["UAT-4"].metrics["total_volume_cents"] == 12000
    assert by_id["UAT-5"].metrics["completed_hops"] == len(
        CLUSTER_MANIFEST.product_repos()
    )
    assert (
        by_id["UAT-5"].metrics["total_tools_discovered"]
        == CLUSTER_MANIFEST.total_disjoint_tools
    )
    assert by_id["UAT-5"].metrics["disjoint_tool_namespace"] is True
    assert by_id["UAT-5"].metrics["golden_scenarios_verified"] == len(
        CLUSTER_MANIFEST.golden_scenarios
    )
    assert by_id["UAT-6"].metrics["unsat_slotting_verdict"] == "UNSAT"
    assert by_id["UAT-6"].metrics["unsat_customs_verdict"] == "UNSAT"
    assert by_id["UAT-6"].metrics["sat_slotting_verdict"] == "SAT"
    assert by_id["UAT-6"].metrics["route_verdict"] == "SAT"
    assert by_id["UAT-6"].metrics["rhino_slack_gb"] == 8
    assert by_id["UAT-6"].metrics["removed_file_refs"] == 1
    assert by_id["UAT-7"].metrics["cell_id"] == "cell-munich-cold-01"
    assert by_id["UAT-7"].metrics["sat_action"] == "ROUTE_NORMAL"
    assert by_id["UAT-7"].metrics["thermal_action"] == "QUARANTINE_DIVERT"
    assert by_id["UAT-7"].metrics["interlock_action"] == "EMERGENCY_HALT"
    assert by_id["UAT-7"].metrics["bitemporal_value_json"] == '"CHILLED"'
    assert by_id["UAT-7"].metrics["chaos_steps"] == 10
    assert by_id["UAT-7"].metrics["chaos_deterministic"] is True
    assert by_id["UAT-7"].metrics["gate_occupancy_sat_action"] == "ROUTE_NORMAL"
    assert (
        by_id["UAT-7"].metrics["gate_occupancy_unsat_action"] == "EMERGENCY_HALT"
    )
    assert "inv_gate_occupancy_exclusivity" in by_id["UAT-7"].metrics[
        "gate_occupancy_unsat_core"
    ]
    assert by_id["UAT-7"].metrics["late_ack_fsm_state"] == "TIMEOUT_HALT"
    assert by_id["UAT-7"].metrics["late_ack_action"] == "EMERGENCY_HALT"
    assert (
        "gate_occupancy_inv05_and_fsm_verified"
        in by_id["UAT-7"].invariants_verified
    )
    assert by_id["UAT-8"].metrics["warehouse_verdict"] == "SAT"
    assert by_id["UAT-8"].metrics["expedition_verdict"] == "SAT"
    assert by_id["UAT-8"].metrics["scm_sat_verdict"] == "SAT"
    assert by_id["UAT-8"].metrics["scm_unsat_verdict"] == "UNSAT"

    for sc in report.scenarios:
        assert sc.passed is True
        assert len(sc.invariants_verified) >= 3
        assert TRACE_ID_RE.match(sc.trace_id)

    store = AuditStore(uat_db)
    try:
        assert store.count_business_uat_runs("test_cr031_full") == expected_uat_count
        rows = store.fetch_business_uat_runs("test_cr031_full")
    finally:
        store.close()

    assert len(rows) == expected_uat_count
    assert [str(r["uat_id"]) for r in rows] == list(ALL_UAT_SCENARIOS)
    assert all(r["passed"] is True for r in rows)


@pytest.mark.slow
def test_business_uat_cli_and_runner_script_dry_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    session_business_uat_run: tuple[BusinessUatReport, Path],
) -> None:
    session_report, _ = session_business_uat_run
    by_id = {str(sc.uat_id): sc for sc in session_report.scenarios}

    async def _slice_uat(
        *,
        scenario: str = "all",
        suite_id: str = "default",
        **kwargs: object,
    ) -> BusinessUatReport:
        selected = (
            list(session_report.scenarios)
            if scenario == "all"
            else [by_id[scenario]]
        )
        return BusinessUatReport(
            suite_id=suite_id,
            passed=all(sc.passed for sc in selected),
            total_scenarios=len(selected),
            passed_scenarios=sum(1 for sc in selected if sc.passed),
            failed_scenarios=sum(1 for sc in selected if not sc.passed),
            product_guide_path=session_report.product_guide_path,
            product_guide_verified=session_report.product_guide_verified,
            product_guide_status=session_report.product_guide_status,
            scenarios=selected,
        )

    monkeypatch.setattr(business_uat, "run_business_uat_suite", _slice_uat)
    db_file = tmp_path / "cli_uat.duckdb"
    rc_sum = main(
        [
            "--scenario",
            "UAT-1",
            "--suite-id",
            "cli_uat1",
            "--db-path",
            str(db_file),
            "--format",
            "summary",
        ]
    )
    assert rc_sum == 0
    out_sum = capsys.readouterr().out.strip()
    assert "[business-uat] suite=cli_uat1 passed=True" in out_sum
    assert "scenarios=1/1" in out_sum
    assert "[UAT-1] passed=True" in out_sum

    rc_json = main(
        [
            "--scenario",
            "UAT-4",
            "--suite-id",
            "cli_uat4",
            "--db-path",
            str(db_file),
            "--format",
            "json",
        ]
    )
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["total_scenarios"] == 1
    assert payload["scenarios"][0]["uat_id"] == "UAT-4"

    assert RUNNER_SCRIPT.is_file(), "Missing scripts/run_business_uat.sh"
    py_dir = str(Path(sys.executable).resolve().parent)
    proc = subprocess.run(
        ["bash", str(RUNNER_SCRIPT), "--dry-run"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{py_dir}:/usr/bin:/bin", "PYTHON_BIN": sys.executable},
    )
    assert proc.returncode == 0, f"Dry-run failed: {proc.stderr}"
    assert "=== DRY-RUN BUSINESS UAT SUITE (CR-031) ===" in proc.stdout
    assert "sandbox_init.business_uat" in proc.stdout


@pytest.mark.asyncio
async def test_product_guide_traceability_not_vacuously_true_when_missing(
    tmp_path: Path,
) -> None:
    missing_guide = tmp_path / "spanskikh" / "docs" / "PRODUCT_GUIDE.md"
    report = await run_business_uat_suite(
        scenario="UAT-1",
        suite_id="test_missing_guide",
        projects_root=tmp_path,
        scratch_dir=tmp_path / "scratch_missing",
        audit_db_path=tmp_path / "missing_guide.duckdb",
        deterministic_trace=True,
    )
    assert verify_product_guide_traceability(missing_guide, report.scenarios) is False
    assert report.product_guide_verified is False
    assert report.product_guide_status == "skipped_missing"
    assert report.passed is True

    strict_report = await run_business_uat_suite(
        scenario="UAT-1",
        suite_id="test_missing_guide_strict",
        projects_root=tmp_path,
        scratch_dir=tmp_path / "scratch_strict",
        audit_db_path=tmp_path / "strict_guide.duckdb",
        deterministic_trace=True,
        require_product_guide=True,
    )
    assert strict_report.product_guide_verified is False
    assert strict_report.product_guide_status == "skipped_missing"
    assert strict_report.passed is False

    missing_guide.parent.mkdir(parents=True, exist_ok=True)
    missing_guide.write_text("# Incomplete Product Guide\n", encoding="utf-8")
    bad_report = await run_business_uat_suite(
        scenario="UAT-1",
        suite_id="test_incomplete_guide",
        projects_root=tmp_path,
        scratch_dir=tmp_path / "scratch_bad",
        audit_db_path=tmp_path / "bad_guide.duckdb",
        deterministic_trace=True,
    )
    assert verify_product_guide_traceability(missing_guide, bad_report.scenarios) is False
    assert bad_report.product_guide_verified is False
    assert bad_report.product_guide_status == "failed"
    assert bad_report.passed is False
