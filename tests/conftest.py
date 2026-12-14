"""Session-scoped verification fixtures for Pareto runtime optimization."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from sandbox_init import business_uat
from sandbox_init.business_uat import BusinessUatReport, run_business_uat_suite
from sandbox_init.orchestrator import (
    GoldenReplayReport,
    GoldenTraceBundle,
    OrchestrationReport,
    build_default_sat_payloads,
    export_golden_trace,
    replay_and_verify_golden_trace,
    run_supervisor_chain,
)
from sandbox_init.redteam import RedTeamCampaignReport, run_redteam_campaign


@pytest.fixture(scope="session")
def session_sat_chain_report(
    tmp_path_factory: pytest.TempPathFactory,
) -> OrchestrationReport:
    """Execute real 6-hop SAT supervisor chain once per pytest session."""
    scratch = tmp_path_factory.mktemp("sat_chain")
    return asyncio.run(
        run_supervisor_chain(
            scenario="sat",
            payloads=build_default_sat_payloads(),
            scratch_dir=scratch,
            short_circuit=True,
        )
    )


@pytest.fixture(scope="session")
def session_golden_replay(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, GoldenTraceBundle, GoldenReplayReport]:
    """Record and replay all 7 golden trace scenarios once per session."""
    work_dir = tmp_path_factory.mktemp("golden_session")
    golden_file = work_dir / "session_golden.json"
    bundle = asyncio.run(
        export_golden_trace(
            output_path=golden_file,
            scratch_dir=work_dir / "export_scratch",
        )
    )
    replay = asyncio.run(
        replay_and_verify_golden_trace(
            golden=golden_file,
            scratch_dir=work_dir / "replay_scratch",
        )
    )
    return golden_file, bundle, replay


@pytest.fixture(scope="session")
def session_redteam_run(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[RedTeamCampaignReport, Path]:
    """Execute full 50-case red-team campaign once per session."""
    work_dir = tmp_path_factory.mktemp("redteam_session")
    audit_db = work_dir / "redteam_gate.duckdb"
    report = asyncio.run(
        run_redteam_campaign(
            family="all",
            campaign_id="test_cr030_full",
            scratch_dir=work_dir / "scratch",
            audit_db_path=audit_db,
            deterministic_trace=True,
        )
    )
    return report, audit_db


@pytest.fixture(scope="session")
def session_business_uat_run(
    tmp_path_factory: pytest.TempPathFactory,
    session_golden_replay: tuple[Path, GoldenTraceBundle, GoldenReplayReport],
) -> tuple[BusinessUatReport, Path]:
    """Execute full UAT-1..UAT-8 suite once, reusing session golden replay."""
    work_dir = tmp_path_factory.mktemp("business_uat_session")
    uat_db = work_dir / "business_uat.duckdb"
    _, _, golden_rep = session_golden_replay

    async def _cached_golden_replay(
        *args: object, **kwargs: object
    ) -> GoldenReplayReport:
        return golden_rep

    with patch.object(
        business_uat,
        "replay_and_verify_golden_trace",
        side_effect=_cached_golden_replay,
    ):
        report = asyncio.run(
            run_business_uat_suite(
                scenario="all",
                suite_id="test_cr031_full",
                scratch_dir=work_dir / "scratch",
                audit_db_path=uat_db,
                deterministic_trace=True,
            )
        )
    return report, uat_db
