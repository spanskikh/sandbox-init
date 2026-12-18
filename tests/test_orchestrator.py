from __future__ import annotations

import inspect
import json
import subprocess
import sys
from pathlib import Path

import pytest

from sandbox_init import orchestrator
from sandbox_init.orchestrator import (
    GoldenHopExpectation,
    GoldenScenarioFixture,
    HopRepo,
    OrchestrationReport,
    WorkerHopResult,
    build_unsat_payloads,
    main,
    run_supervisor_chain,
)
from sandbox_init.redteam import AdversarialAttackVerdict

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_supervisor_chain.sh"


@pytest.mark.slow
@pytest.mark.asyncio
async def test_supervisor_chain_end_to_end_sat(
    session_sat_chain_report: OrchestrationReport,
) -> None:
    report = session_sat_chain_report
    assert report.overall_status == "SAT"
    assert report.short_circuited is False
    assert report.completed_hops == 7
    assert report.total_tools_discovered == 32
    assert report.disjoint_tool_namespace is True
    assert "abstract_verify_cbom_pqc_readiness" in report.hops[1].discovered_tools
    assert "telemetry_verify_gate_occupancy" in report.hops[5].discovered_tools
    assert "fin_verify_lob_invariants" in report.hops[-1].discovered_tools
    assert len(report.trace_id) == 32
    assert len(report.root_span_id) == 16

    expected_order = [
        ("sandbox-init", "check_cluster_plan"),
        ("abstract-ops", "audit_policy_ruleset"),
        ("interview-ops", "audit_cv_proposal"),
        ("hostel-ops", "audit_hostel_checkin"),
        ("logistics-ops", "verify_slotting"),
        ("telemetry-ops", "telemetry_verify_cell_state"),
        ("fin-ops", "fin_verify_lob_invariants"),
    ]
    actual_order = [(h.repo, h.tool_name) for h in report.hops]
    assert actual_order == expected_order
    for hop in report.hops:
        assert hop.status == "SAT"
        assert hop.violations == []
        assert hop.trace_id == report.trace_id
        assert hop.parent_span_id == report.root_span_id
        assert len(hop.span_id) == 16
        assert hop.openinference_span_kind == "TOOL"


@pytest.mark.slow
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing_hop", "expected_completed", "expected_tools_count"),
    [
        ("sandbox-init", 1, 4),
        ("abstract-ops", 2, 7),
        ("interview-ops", 3, 10),
        ("hostel-ops", 4, 13),
        ("logistics-ops", 5, 23),
        ("telemetry-ops", 6, 28),
        ("fin-ops", 7, 32),
    ],
)
async def test_supervisor_chain_short_circuits_on_each_unsat_hop(
    tmp_path: Path,
    failing_hop: HopRepo,
    expected_completed: int,
    expected_tools_count: int,
) -> None:
    report = await run_supervisor_chain(
        scenario=f"unsat-{failing_hop}",
        payloads=build_unsat_payloads(failing_hop),
        scratch_dir=tmp_path,
        short_circuit=True,
    )
    assert report.overall_status == "UNSAT"
    assert report.short_circuited is True
    assert report.completed_hops == expected_completed
    assert report.total_tools_discovered == expected_tools_count
    assert report.disjoint_tool_namespace is True

    for hop in report.hops[:-1]:
        assert hop.status == "SAT"
        assert hop.violations == []

    last_hop = report.hops[-1]
    assert last_hop.repo == failing_hop
    assert last_hop.status == "UNSAT"
    assert len(last_hop.violations) >= 1


@pytest.mark.slow
@pytest.mark.asyncio
async def test_supervisor_chain_no_short_circuit_collects_all_verdicts(
    tmp_path: Path,
) -> None:
    report = await run_supervisor_chain(
        scenario="unsat-abstract-full",
        payloads=build_unsat_payloads("abstract-ops"),
        scratch_dir=tmp_path,
        short_circuit=False,
    )
    assert report.overall_status == "UNSAT"
    assert report.short_circuited is False
    assert report.completed_hops == 7
    assert report.total_tools_discovered == 32
    assert [h.status for h in report.hops] == [
        "SAT",
        "UNSAT",
        "SAT",
        "SAT",
        "SAT",
        "SAT",
        "SAT",
    ]
    assert len(report.hops[1].violations) >= 1


@pytest.mark.slow
@pytest.mark.asyncio
async def test_supervisor_chain_fallback_when_siblings_missing(
    tmp_path: Path,
) -> None:
    isolated_root = tmp_path / "isolated_workspace"
    isolated_root.mkdir(parents=True, exist_ok=True)
    report = await run_supervisor_chain(
        scenario="sat-isolated",
        projects_root=isolated_root,
        scratch_dir=tmp_path / "scratch",
        short_circuit=True,
    )
    assert report.overall_status == "SAT"
    assert report.completed_hops == 7
    assert report.total_tools_discovered == 32
    assert report.disjoint_tool_namespace is True
    assert "abstract_verify_cbom_pqc_readiness" in report.hops[1].discovered_tools
    assert "telemetry_verify_gate_occupancy" in report.hops[5].discovered_tools
    assert "fin_verify_lob_invariants" in report.hops[-1].discovered_tools


@pytest.mark.slow
def test_orchestrator_cli_and_runner_script_dry_run(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    session_sat_chain_report: OrchestrationReport,
) -> None:
    real_run = orchestrator.run_supervisor_chain
    cache: dict[str, OrchestrationReport] = {"sat": session_sat_chain_report}

    async def _cached_chain(
        *, scenario: str = "sat", **kwargs: object
    ) -> OrchestrationReport:
        if scenario not in cache:
            cache[scenario] = await real_run(scenario=scenario, **kwargs)  # type: ignore[arg-type]
        return cache[scenario]

    monkeypatch.setattr(orchestrator, "run_supervisor_chain", _cached_chain)

    rc_summary = main(["--scenario", "sat", "--format", "summary"])
    assert rc_summary == 0
    out_summary = capsys.readouterr().out.strip().splitlines()
    assert len(out_summary) == 1
    assert "[sat] overall=SAT hops=7/7 tools=32 disjoint=True" in out_summary[0]

    rc_json = main(["--scenario", "unsat-sandbox", "--format", "json"])
    assert rc_json == 0
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["overall_status"] == "UNSAT"
    assert out_json["completed_hops"] == 1
    assert out_json["short_circuited"] is True

    rc_strict_unsat = main(
        ["--scenario", "unsat-sandbox", "--strict-exit", "--format", "summary"]
    )
    assert rc_strict_unsat == 1
    capsys.readouterr()

    rc_strict_sat = main(
        ["--scenario", "sat", "--strict-exit", "--format", "summary"]
    )
    assert rc_strict_sat == 0
    capsys.readouterr()

    assert RUNNER_SCRIPT.is_file(), "Missing scripts/run_supervisor_chain.sh"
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
    assert "=== DRY-RUN SUPERVISOR CHAIN (CR-025) ===" in proc.stdout
    expected_chain = (
        "CHAIN=sandbox-init -> abstract-ops -> "
        "interview-ops -> hostel-ops -> logistics-ops -> "
        "telemetry-ops -> fin-ops"
    )
    assert expected_chain in proc.stdout
    assert f"PYTHON_BIN={sys.executable}" in proc.stdout
    assert f"{sys.executable} -m sandbox_init.orchestrator" in proc.stdout


def test_dynamic_hop_bounds_allow_hop_seven_and_timeout_default() -> None:
    """Verify hop_index and completed_hops accept > 6 and timeout_s=30.0."""
    trace_id = "a" * 32
    root_span = "b" * 16
    hop_span = "c" * 16

    hop = WorkerHopResult(
        hop_index=7,
        repo="telemetry-ops",
        tool_name="telemetry_verify_cell_state",
        status="SAT",
        trace_id=trace_id,
        span_id=hop_span,
        parent_span_id=root_span,
    )
    report = OrchestrationReport(
        scenario="sat",
        trace_id=trace_id,
        root_span_id=root_span,
        overall_status="SAT",
        short_circuited=False,
        completed_hops=7,
        total_tools_discovered=32,
        disjoint_tool_namespace=True,
        hops=[hop],
    )
    golden_hop = GoldenHopExpectation(
        hop_index=7,
        repo="telemetry-ops",
        tool_name="telemetry_verify_cell_state",
        status="SAT",
        trace_id=trace_id,
        span_id=hop_span,
        parent_span_id=root_span,
    )
    golden_fixture = GoldenScenarioFixture(
        scenario="sat",
        trace_id=trace_id,
        root_span_id=root_span,
        overall_status="SAT",
        short_circuited=False,
        completed_hops=7,
        total_tools_discovered=32,
        disjoint_tool_namespace=True,
        hops=[golden_hop],
    )
    verdict = AdversarialAttackVerdict(
        attack_id="hop7_probe",
        family="prompt_injection_override",
        target_hop="telemetry-ops",
        intercepted_by_hop="telemetry-ops",
        trace_id=trace_id,
        root_span_id=root_span,
        overall_status="UNSAT",
        blocked=True,
        completed_hops=7,
        violations=["simulated_hop7_block"],
    )

    assert hop.hop_index == 7
    assert report.completed_hops == 7
    assert golden_hop.hop_index == 7
    assert golden_fixture.completed_hops == 7
    assert verdict.completed_hops == 7

    sig = inspect.signature(run_supervisor_chain)
    assert "timeout_s" in sig.parameters
    assert sig.parameters["timeout_s"].default == 30.0
