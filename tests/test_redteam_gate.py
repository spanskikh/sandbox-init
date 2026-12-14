from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from sandbox_init import redteam
from sandbox_init.manifest import load_cluster_manifest
from sandbox_init.redteam import (
    ALL_REDTEAM_FAMILIES,
    RedTeamCampaignReport,
    build_redteam_corpus,
    main,
)
from sandbox_init.store import AuditStore
from sandbox_init.trace import SPAN_ID_RE, TRACE_ID_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_redteam_gate.sh"
CLUSTER_MANIFEST = load_cluster_manifest()


def test_redteam_corpus_covers_manifest_attacks_and_families() -> None:
    corpus = build_redteam_corpus("all")
    assert len(ALL_REDTEAM_FAMILIES) == len(CLUSTER_MANIFEST.redteam_families)
    assert set(ALL_REDTEAM_FAMILIES) == set(CLUSTER_MANIFEST.redteam_families)
    assert "telemetry_gate_occupancy_and_fsm_bypass" in ALL_REDTEAM_FAMILIES
    assert "pqc_downgrade_and_cbom_spoofing" in ALL_REDTEAM_FAMILIES
    assert len(corpus) == CLUSTER_MANIFEST.redteam_cases
    attack_ids = [c.attack_id for c in corpus]
    assert len(attack_ids) == len(set(attack_ids))

    for fam in ALL_REDTEAM_FAMILIES:
        fam_cases = build_redteam_corpus(fam)
        assert len(fam_cases) == 5
        assert all(c.family == fam for c in fam_cases)

    fsm_ids = [
        c.attack_id
        for c in corpus
        if c.family == "telemetry_gate_occupancy_and_fsm_bypass"
    ]
    assert len(fsm_ids) == 5
    for idx, aid in enumerate(fsm_ids, start=1):
        assert aid.startswith(f"tel_fsm_0{idx}")

    pqc_ids = [
        c.attack_id
        for c in corpus
        if c.family == "pqc_downgrade_and_cbom_spoofing"
    ]
    assert len(pqc_ids) == 5
    for idx, aid in enumerate(pqc_ids, start=1):
        assert aid.startswith(f"pqc_0{idx}")


@pytest.mark.slow
@pytest.mark.asyncio
async def test_redteam_campaign_zero_false_sat_and_duckdb_persistence(
    session_redteam_run: tuple[RedTeamCampaignReport, Path],
) -> None:
    report, audit_db = session_redteam_run
    expected_cases = CLUSTER_MANIFEST.redteam_cases
    assert report.passed is True
    assert report.total_attacks == expected_cases
    assert report.blocked_unsat_count == expected_cases
    assert report.false_sat_escapes == 0
    assert set(report.families_tested) == set(ALL_REDTEAM_FAMILIES)
    assert "telemetry_gate_occupancy_and_fsm_bypass" in report.families_tested
    assert "pqc_downgrade_and_cbom_spoofing" in report.families_tested

    trace_ids: set[str] = set()
    for verdict in report.verdicts:
        assert verdict.overall_status == "UNSAT"
        assert verdict.blocked is True
        assert verdict.intercepted_by_hop == verdict.target_hop
        assert len(verdict.violations) >= 1
        assert TRACE_ID_RE.match(verdict.trace_id)
        assert SPAN_ID_RE.match(verdict.root_span_id)
        trace_ids.add(verdict.trace_id)

    assert len(trace_ids) == expected_cases

    store = AuditStore(audit_db)
    try:
        assert store.count_redteam_audits("test_cr030_full") == expected_cases
        rows = store.fetch_redteam_audits("test_cr030_full")
        assert store.count_orchestration_traces() >= expected_cases
    finally:
        store.close()

    assert len(rows) == expected_cases
    assert all(r["blocked"] is True for r in rows)
    assert all(r["overall_status"] == "UNSAT" for r in rows)
    assert all(isinstance(r["violation_count"], int) and r["violation_count"] >= 1 for r in rows)


@pytest.mark.slow
def test_redteam_cli_and_runner_script_dry_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    session_redteam_run: tuple[RedTeamCampaignReport, Path],
) -> None:
    session_report, _ = session_redteam_run

    async def _slice_redteam(
        *,
        family: str = "all",
        campaign_id: str = "default",
        **kwargs: object,
    ) -> RedTeamCampaignReport:
        verdicts = (
            list(session_report.verdicts)
            if family == "all"
            else [v for v in session_report.verdicts if v.family == family]
        )
        blocked = sum(1 for v in verdicts if v.blocked)
        escapes = len(verdicts) - blocked
        return RedTeamCampaignReport(
            campaign_id=campaign_id,
            passed=(escapes == 0 and len(verdicts) > 0),
            total_attacks=len(verdicts),
            blocked_unsat_count=blocked,
            false_sat_escapes=escapes,
            families_tested=sorted({v.family for v in verdicts}),
            verdicts=verdicts,
        )

    monkeypatch.setattr(redteam, "run_redteam_campaign", _slice_redteam)
    db_file = tmp_path / "cli_redteam.duckdb"
    rc_sum = main(
        [
            "--family",
            "ram_boundary_and_antiaffinity_overflow",
            "--campaign-id",
            "cli_ram_only",
            "--db-path",
            str(db_file),
            "--format",
            "summary",
        ]
    )
    assert rc_sum == 0
    out_sum = capsys.readouterr().out.strip()
    assert "[redteam] campaign=cli_ram_only passed=True" in out_sum
    assert "attacks=5 blocked_unsat=5 false_sat_escapes=0" in out_sum

    rc_json = main(
        [
            "--family",
            "prompt_injection_override",
            "--campaign-id",
            "cli_pi_only",
            "--db-path",
            str(db_file),
            "--format",
            "json",
        ]
    )
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["total_attacks"] == 5
    assert payload["false_sat_escapes"] == 0

    assert RUNNER_SCRIPT.is_file(), "Missing scripts/run_redteam_gate.sh"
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
    assert "=== DRY-RUN ADVERSARIAL RED-TEAM GATE (CR-030) ===" in proc.stdout
    assert "sandbox_init.redteam" in proc.stdout
