from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from sandbox_init.business_uat import (
    ALL_UAT_SCENARIOS,
    main,
    run_business_uat_suite,
)
from sandbox_init.store import AuditStore
from sandbox_init.trace import TRACE_ID_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_business_uat.sh"


@pytest.mark.asyncio
async def test_business_uat_all_five_scenarios_pass_and_persist_to_duckdb(
    tmp_path: Path,
) -> None:
    uat_db = tmp_path / "business_uat.duckdb"
    report = await run_business_uat_suite(
        scenario="all",
        suite_id="test_cr031_full",
        scratch_dir=tmp_path / "scratch",
        audit_db_path=uat_db,
        deterministic_trace=True,
    )
    assert report.passed is True
    assert report.total_scenarios == 5
    assert report.passed_scenarios == 5
    assert report.failed_scenarios == 0
    assert report.product_guide_verified is True
    assert [s.uat_id for s in report.scenarios] == list(ALL_UAT_SCENARIOS)

    by_id = {s.uat_id: s for s in report.scenarios}
    assert by_id["UAT-1"].metrics["hippo_slack_gb"] == 1
    assert by_id["UAT-1"].metrics["removed_file_refs"] == 1
    assert by_id["UAT-2"].metrics["cegis_iterations"] <= 2
    assert by_id["UAT-2"].metrics["repaired_policy_status"] == "SAT"
    assert by_id["UAT-3"].metrics["recall_at_3"] >= 0.90
    assert by_id["UAT-3"].metrics["mrr"] >= 0.85
    assert by_id["UAT-3"].metrics["missing_required_skills"] == ["Kubernetes"]
    assert by_id["UAT-4"].metrics["clean_state"] == "CLEAN"
    assert by_id["UAT-4"].metrics["total_volume_cents"] == 12000
    assert by_id["UAT-5"].metrics["completed_hops"] == 4
    assert by_id["UAT-5"].metrics["disjoint_tool_namespace"] is True
    assert by_id["UAT-5"].metrics["golden_scenarios_verified"] == 5

    for sc in report.scenarios:
        assert sc.passed is True
        assert len(sc.invariants_verified) >= 3
        assert TRACE_ID_RE.match(sc.trace_id)

    store = AuditStore(uat_db)
    try:
        assert store.count_business_uat_runs("test_cr031_full") == 5
        rows = store.fetch_business_uat_runs("test_cr031_full")
    finally:
        store.close()

    assert len(rows) == 5
    assert [str(r["uat_id"]) for r in rows] == list(ALL_UAT_SCENARIOS)
    assert all(r["passed"] is True for r in rows)


def test_business_uat_cli_and_runner_script_dry_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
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
