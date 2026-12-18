from __future__ import annotations

import json
from pathlib import Path

import pytest

from sandbox_init import orchestrator
from sandbox_init.orchestrator import (
    GoldenReplayReport,
    GoldenScenarioFixture,
    GoldenTraceBundle,
    main,
    replay_and_verify_golden_trace,
    run_supervisor_chain,
)
from sandbox_init.store import AuditStore
from sandbox_init.trace import (
    SPAN_ID_RE,
    TRACE_ID_RE,
    build_child_hop_context,
    build_root_trace_context,
    format_traceparent,
    parse_traceparent,
)


def test_w3c_traceparent_and_openinference_span_hierarchy() -> None:
    root = build_root_trace_context("sat", deterministic=True)
    assert TRACE_ID_RE.match(root.trace_id)
    assert SPAN_ID_RE.match(root.span_id)
    assert root.parent_span_id is None
    assert root.openinference_span_kind == "AGENT"

    tp = root.traceparent
    parsed_trace, parsed_span = parse_traceparent(tp)
    assert parsed_trace == root.trace_id
    assert parsed_span == root.span_id

    child1 = build_child_hop_context(
        root, 1, "sandbox-init", "check_cluster_plan", deterministic=True
    )
    child2 = build_child_hop_context(
        root, 2, "abstract-ops", "audit_policy_ruleset", deterministic=True
    )
    assert child1.trace_id == root.trace_id
    assert child2.trace_id == root.trace_id
    assert child1.parent_span_id == root.span_id
    assert child2.parent_span_id == root.span_id
    assert child1.span_id != child2.span_id
    assert child1.openinference_span_kind == "TOOL"

    with pytest.raises(ValueError, match="Invalid W3C traceparent"):
        parse_traceparent("invalid-header")
    with pytest.raises(ValueError, match="Invalid W3C trace_id"):
        format_traceparent("0" * 32, child1.span_id)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_supervisor_chain_persists_correlated_traces_to_duckdb(
    tmp_path: Path,
) -> None:
    trace_db = tmp_path / "traces.duckdb"
    report = await run_supervisor_chain(
        scenario="sat",
        scratch_dir=tmp_path,
        deterministic_trace=True,
        audit_db_path=trace_db,
    )
    assert report.overall_status == "SAT"
    assert len(report.hops) == 7
    span_ids = {h.span_id for h in report.hops}
    assert len(span_ids) == 7

    store = AuditStore(trace_db)
    try:
        assert store.count_orchestration_traces(report.trace_id) == 7
        rows = store.fetch_orchestration_traces(report.trace_id)
    finally:
        store.close()

    assert len(rows) == 7
    assert [r["repo"] for r in rows] == [
        "sandbox-init",
        "abstract-ops",
        "interview-ops",
        "hostel-ops",
        "logistics-ops",
        "telemetry-ops",
        "fin-ops",
    ]
    for idx, row in enumerate(rows):
        assert row["trace_id"] == report.trace_id
        assert row["parent_span_id"] == report.root_span_id
        assert row["span_id"] == report.hops[idx].span_id
        assert row["openinference_span_kind"] == "TOOL"
        assert row["status"] == "SAT"
        assert row["violation_count"] == 0


@pytest.mark.slow
@pytest.mark.asyncio
async def test_golden_trace_export_replay_and_mutation_rejection(
    tmp_path: Path,
    session_golden_replay: tuple[Path, GoldenTraceBundle, GoldenReplayReport],
) -> None:
    _, full_bundle, full_replay = session_golden_replay
    subset = [
        sc for sc in full_bundle.scenarios if sc.scenario in {"sat", "unsat-abstract"}
    ]
    bundle = GoldenTraceBundle(scenarios=subset)
    golden_file = tmp_path / "golden_traces.json"
    golden_file.write_text(
        bundle.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    assert golden_file.is_file()
    assert len(bundle.scenarios) == 2
    assert full_replay.passed is True
    assert full_replay.scenarios_verified == len(full_bundle.scenarios)
    assert full_replay.mismatches == []

    # Mutate expected verdict from SAT to UNSAT and verify real replay rejection
    sat_fix = bundle.scenarios[0]
    mutated_fix = GoldenScenarioFixture(
        scenario=sat_fix.scenario,
        trace_id=sat_fix.trace_id,
        root_span_id=sat_fix.root_span_id,
        overall_status="UNSAT",
        short_circuited=True,
        completed_hops=2,
        total_tools_discovered=sat_fix.total_tools_discovered,
        disjoint_tool_namespace=sat_fix.disjoint_tool_namespace,
        hops=sat_fix.hops,
    )
    mutated_bundle = GoldenTraceBundle(scenarios=[mutated_fix])
    replay_bad = await replay_and_verify_golden_trace(
        golden=mutated_bundle,
        scratch_dir=tmp_path / "bad_scratch",
    )
    assert replay_bad.passed is False
    fields = {m.field for m in replay_bad.mismatches}
    assert "overall_status" in fields
    assert "completed_hops" in fields


@pytest.mark.slow
def test_orchestrator_cli_record_and_verify_golden_modes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    session_golden_replay: tuple[Path, GoldenTraceBundle, GoldenReplayReport],
) -> None:
    _, session_bundle, session_replay = session_golden_replay

    async def _cached_export(
        *, output_path: Path | None = None, **kwargs: object
    ) -> GoldenTraceBundle:
        if output_path is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(
                session_bundle.model_dump_json(indent=2) + "\n",
                encoding="utf-8",
            )
        return session_bundle

    async def _cached_replay(*args: object, **kwargs: object) -> GoldenReplayReport:
        return session_replay

    monkeypatch.setattr(orchestrator, "export_golden_trace", _cached_export)
    monkeypatch.setattr(
        orchestrator, "replay_and_verify_golden_trace", _cached_replay
    )

    out_file = tmp_path / "cli_golden.json"
    rc_rec = main(["--record-golden", str(out_file), "--format", "summary"])
    assert rc_rec == 0
    rec_out = capsys.readouterr().out.strip()
    assert "[golden-record] scenarios=8 schema=1.0" in rec_out
    assert out_file.is_file()

    rc_ver = main(["--verify-golden", str(out_file), "--format", "json"])
    assert rc_ver == 0
    ver_payload = json.loads(capsys.readouterr().out)
    assert ver_payload["passed"] is True
    assert ver_payload["scenarios_verified"] == 8
    assert ver_payload["mismatches"] == []
