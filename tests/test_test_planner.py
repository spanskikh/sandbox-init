"""SDET RED tests for CR-047 DuckDB telemetry and Z3 test coverage planner."""

from __future__ import annotations

import ast
import importlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest
import z3

from sandbox_init.manifest import (
    get_fallback_manifest_path,
    load_cluster_manifest,
    verify_manifest_z3,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PROJECTS_ROOT = REPO_ROOT.parent
HOST_HOME_TOKEN = "/" + "home/"
HOST_USERS_TOKEN = "/" + "Users/"
MAX_STR_LEN = 85


def _write_sample_junit(xml_path: Path) -> None:
    """Create a deterministic JUnit XML fixture with mixed latencies."""
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<testsuites name="pytest tests">',
        '  <testsuite name="pytest" tests="4" failures="1" errors="0" time="6.040">',
        '    <testcase classname="tests.test_fast" name="test_unit_a" time="0.040" />',
        '    <testcase classname="tests.test_mid" name="test_mid_b" time="0.300" />',
        (
            '    <testcase classname="tests.test_verify" '
            'name="test_z3_c" time="1.200">'
        ),
        '      <failure message="assertion failed">AssertionError</failure>',
        "    </testcase>",
        (
            '    <testcase classname="tests.test_slow" '
            'name="test_e2e_d" time="4.500" />'
        ),
        "  </testsuite>",
        "</testsuites>",
    ]
    xml_path.write_text("\n".join(lines), encoding="utf-8")


@pytest.mark.ac("AC-01")
def test_manifest_execution_tiers_and_baseline_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify execution_tiers, offline test baseline >= 857, and 28 tools."""
    monkeypatch.setenv("CLUSTER_MANIFEST_PATH", "")
    fallback_path = get_fallback_manifest_path()
    fallback_raw: dict[str, Any] = json.loads(
        fallback_path.read_text(encoding="utf-8")
    )

    sibling_path = PROJECTS_ROOT / "spanskikh" / "cluster_manifest.json"
    payloads: list[tuple[str, dict[str, Any]]] = [("fallback", fallback_raw)]
    if sibling_path.is_file():
        sibling_raw: dict[str, Any] = json.loads(
            sibling_path.read_text(encoding="utf-8")
        )
        assert sibling_raw == fallback_raw, "Sibling and fallback manifest drift"
        payloads.append(("sibling", sibling_raw))

    for label, payload in payloads:
        assert payload["schema_version"] == "1.0.0", f"{label}: bad schema_version"
        assert payload["total_disjoint_tools"] == 28, f"{label}: expected 28 tools"
        assert (
            int(payload["total_offline_tests"]) >= 857
        ), f"{label}: expected total_offline_tests >= 857"
        assert "execution_tiers" in payload, f"{label}: missing execution_tiers"

        tiers = payload["execution_tiers"]
        assert set(tiers.keys()) == {"tier-1", "tier-2", "tier-3"}

        t1 = tiers["tier-1"]
        assert t1["label"] == "fast-impacted"
        assert t1["max_budget_ms"] == 5000
        assert t1["require_full_suite"] is False
        assert t1["selection_mode"] == "ast_risk_budget"

        t2 = tiers["tier-2"]
        assert t2["label"] == "pr-gate"
        assert t2["max_budget_ms"] == 20000
        assert t2["require_full_suite"] is False
        assert t2["selection_mode"] == "ast_risk_budget"

        t3 = tiers["tier-3"]
        assert t3["label"] == "release-gate"
        assert t3["max_budget_ms"] is None
        assert t3["require_full_suite"] is True
        assert t3["selection_mode"] == "full_cluster"

    manifest = load_cluster_manifest(prefer_sibling=False)
    verdict = verify_manifest_z3(manifest)
    assert verdict.passed is True
    assert verdict.z3_status == "SAT"
    assert verdict.total_disjoint_tools == 28
    assert verdict.total_offline_tests >= 857


@pytest.mark.ac("AC-02")
def test_junit_ingestion_and_pareto_idempotency(tmp_path: Path) -> None:
    """Verify DuckDB JUnit ingestion, schema, idempotency, and Pareto sort."""
    from sandbox_init.test_planner import TestTelemetryStore

    xml_path = tmp_path / "junit_demo.xml"
    _write_sample_junit(xml_path)
    db_path = tmp_path / "nested" / "telemetry" / "test_telemetry.duckdb"
    assert not db_path.parent.exists()

    store = TestTelemetryStore(db_path)
    try:
        first_count = store.ingest_junit_xml(
            xml_path,
            repo="demo-repo",
            run_id="run-001",
            git_sha="abc1234",
            tier="tier-3",
        )
        assert first_count == 4

        # Idempotent re-ingestion must not duplicate test_runs or test_timings
        second_count = store.ingest_junit_xml(
            xml_path,
            repo="demo-repo",
            run_id="run-001",
            git_sha="abc1234",
            tier="tier-3",
        )
        assert second_count == 4

        # Concurrent writes verify BUG-009 thread-locked DuckDB access
        def _worker(idx: int) -> int:
            return int(
                store.ingest_junit_xml(
                    xml_path,
                    repo="demo-repo",
                    run_id=f"run-conc-{idx}",
                    git_sha="abc1234",
                    tier="tier-3",
                )
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            counts = list(pool.map(_worker, range(4)))
        assert counts == [4, 4, 4, 4]

        pareto = store.get_pareto_tests(repo="demo-repo", limit=3)
        assert len(pareto) == 3
        durations = [item.p95_duration_ms for item in pareto]
        assert durations == sorted(durations, reverse=True)
        assert pareto[0].nodeid.endswith("test_e2e_d")
        assert pareto[1].nodeid.endswith("test_z3_c")
        assert pareto[2].nodeid.endswith("test_mid_b")
    finally:
        store.close()

    conn = duckdb.connect(str(db_path), read_only=True)
    try:
        table_rows = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main'"
        ).fetchall()
        names = {row[0] for row in table_rows}
        assert "test_runs" in names
        assert "test_timings" in names

        view_rows = conn.execute(
            "SELECT view_name FROM duckdb_views() WHERE schema_name = 'main'"
        ).fetchall()
        view_names = {row[0] for row in view_rows}
        assert "v_test_stats" in view_names

        run_row = conn.execute(
            "SELECT COUNT(*) FROM test_runs WHERE run_id = 'run-001'"
        ).fetchone()
        assert run_row is not None and run_row[0] == 1

        timing_row = conn.execute(
            "SELECT COUNT(*) FROM test_timings WHERE run_id = 'run-001'"
        ).fetchone()
        assert timing_row is not None and timing_row[0] == 4

        stats_rows = conn.execute(
            "SELECT nodeid FROM v_test_stats WHERE repo = 'demo-repo'"
        ).fetchall()
        assert len(stats_rows) == 4
        for (nodeid,) in stats_rows:
            assert HOST_HOME_TOKEN not in str(nodeid)
            assert HOST_USERS_TOKEN not in str(nodeid)
    finally:
        conn.close()


@pytest.mark.ac("AC-03")
def test_ast_reverse_import_and_fail_closed_fallback(tmp_path: Path) -> None:
    """Verify AST transitive impact, infra fail-closed, and doc zero-blast."""
    from sandbox_init.test_planner import analyze_ast_impact

    repo = tmp_path / "mini-repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "a.py").write_text("VALUE = 42\n", encoding="utf-8")
    (repo / "src" / "pkg" / "b.py").write_text(
        "from pkg.a import VALUE\n\n\ndef read_value() -> int:\n    return VALUE\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_b.py").write_text(
        "\n".join(
            [
                "from pkg.b import read_value",
                "",
                "def test_uses_b() -> None:",
                "    assert read_value() == 42",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_unrelated.py").write_text(
        "def test_independent() -> None:\n    assert True\n",
        encoding="utf-8",
    )

    # 1. Transitive .py edit impacts only test_b.py
    py_impact = analyze_ast_impact(repo, ["src/pkg/a.py"])
    assert py_impact.fail_closed_full_repo is False
    assert "tests/test_b.py" in py_impact.impacted_tests
    assert "tests/test_unrelated.py" not in py_impact.impacted_tests

    # 2. Manifest or shared infra edit triggers fail-closed full repo coverage
    for infra_file in (
        "cluster_manifest.json",
        "tests/conftest.py",
        "pyproject.toml",
    ):
        infra_impact = analyze_ast_impact(repo, [infra_file])
        assert infra_impact.fail_closed_full_repo is True
        assert set(infra_impact.impacted_tests) == {
            "tests/test_b.py",
            "tests/test_unrelated.py",
        }

    # 3. Pure Markdown doc edits produce zero Python test blast radius
    doc_impact = analyze_ast_impact(repo, ["README.md", "docs/GUIDE.md"])
    assert doc_impact.fail_closed_full_repo is False
    assert doc_impact.impacted_tests == ()

    # 4. SyntaxError in a modified Python module fails closed
    (repo / "src" / "pkg" / "broken.py").write_text(
        "def broken(:\n    pass\n", encoding="utf-8"
    )
    syntax_impact = analyze_ast_impact(repo, ["src/pkg/broken.py"])
    assert syntax_impact.fail_closed_full_repo is True
    assert set(syntax_impact.impacted_tests) == {
        "tests/test_b.py",
        "tests/test_unrelated.py",
    }


@pytest.mark.ac("AC-04")
@pytest.mark.ac("AC-05")
def test_tier_planning_invariants_z3(tmp_path: Path) -> None:
    """Formally verify tier-1/2/3 budget, slow, subset, and Z3 invariants."""
    from sandbox_init.test_planner import TestCaseSpec, TestCoveragePlanner

    budget_t1 = 5000
    budget_t2 = 20000
    candidates = [
        TestCaseSpec(
            repo="sandbox-init",
            nodeid="tests/test_verifier.py::test_fast_sat",
            est_duration_ms=400,
            risk_weight=40,
            is_slow=False,
        ),
        TestCaseSpec(
            repo="sandbox-init",
            nodeid="tests/test_manifest.py::test_manifest_z3",
            est_duration_ms=1500,
            risk_weight=40,
            is_slow=False,
        ),
        TestCaseSpec(
            repo="sandbox-init",
            nodeid="tests/test_store.py::test_duckdb_lock",
            est_duration_ms=2500,
            risk_weight=25,
            is_slow=False,
        ),
        TestCaseSpec(
            repo="sandbox-init",
            nodeid="tests/test_redteam.py::test_redteam_mid",
            est_duration_ms=6000,
            risk_weight=40,
            is_slow=False,
        ),
        TestCaseSpec(
            repo="sandbox-init",
            nodeid="tests/test_trace.py::test_replay_heavy",
            est_duration_ms=7000,
            risk_weight=30,
            is_slow=False,
        ),
        TestCaseSpec(
            repo="sandbox-init",
            nodeid="tests/test_compliance.py::test_bundle_slow",
            est_duration_ms=12000,
            risk_weight=35,
            is_slow=True,
        ),
        TestCaseSpec(
            repo="sandbox-init",
            nodeid="tests/test_uat.py::test_uat_slow",
            est_duration_ms=15000,
            risk_weight=30,
            is_slow=True,
        ),
    ]

    planner = TestCoveragePlanner(
        db_path=tmp_path / "absent.duckdb",
        budget_tier_1_ms=budget_t1,
        budget_tier_2_ms=budget_t2,
    )
    plan_t1 = planner.plan(tier="tier-1", candidates=candidates)
    plan_t1_repeat = planner.plan(tier="tier-1", candidates=candidates)
    plan_t2 = planner.plan(tier="tier-2", candidates=candidates)
    plan_t3 = planner.plan(tier="tier-3", candidates=candidates)

    assert plan_t1.z3_status == "SAT"
    assert plan_t2.z3_status == "SAT"
    assert plan_t3.z3_status == "SAT"
    assert plan_t1.selected_nodeids == plan_t1_repeat.selected_nodeids

    t1_set = set(plan_t1.selected_nodeids)
    t2_set = set(plan_t2.selected_nodeids)
    t3_set = set(plan_t3.selected_nodeids)
    all_ids = {c.nodeid for c in candidates}

    # Formal QF_LIA Z3 check of all tier planning invariants
    solver = z3.Solver()
    x_t1: list[z3.ArithRef] = []
    x_t2: list[z3.ArithRef] = []
    x_t3: list[z3.ArithRef] = []
    dur_t1_terms: list[z3.ArithRef] = []
    dur_t2_terms: list[z3.ArithRef] = []

    for idx, spec in enumerate(candidates):
        v1 = z3.Int(f"x_t1_{idx}")
        v2 = z3.Int(f"x_t2_{idx}")
        v3 = z3.Int(f"x_t3_{idx}")
        dur = int(spec.est_duration_ms or 250)

        solver.add(v1 == (1 if spec.nodeid in t1_set else 0))
        solver.add(v2 == (1 if spec.nodeid in t2_set else 0))
        solver.add(v3 == (1 if spec.nodeid in t3_set else 0))

        # Tier-1 excludes @pytest.mark.slow tests
        if spec.is_slow:
            solver.add(v1 == 0)

        # Monotonic nesting: tier-1 <= tier-2 <= tier-3
        solver.add(v1 <= v2)
        solver.add(v2 <= v3)

        # Tier-3 must cover 100% of offline tests
        solver.add(v3 == 1)

        x_t1.append(v1)
        x_t2.append(v2)
        x_t3.append(v3)
        dur_t1_terms.append(z3.IntVal(dur) * v1)
        dur_t2_terms.append(z3.IntVal(dur) * v2)

    solver.add(z3.Sum(x_t1) >= 1)
    solver.add(z3.Sum(dur_t1_terms) <= z3.IntVal(budget_t1))
    solver.add(z3.Sum(dur_t2_terms) <= z3.IntVal(budget_t2))

    assert solver.check() == z3.sat, "Tier planning violated QF_LIA invariants"
    assert t1_set.issubset(t2_set)
    assert t2_set.issubset(t3_set)
    assert t3_set == all_ids

    # Impossible pinned budget must return deterministic UNSAT with unsat_core
    over_budget_pinned = [
        TestCaseSpec(
            repo="sandbox-init",
            nodeid="tests/test_pinned.py::test_must_run",
            est_duration_ms=9000,
            risk_weight=100,
            pinned=True,
            is_slow=False,
        )
    ]
    unsat_plan = planner.plan(tier="tier-1", candidates=over_budget_pinned)
    assert unsat_plan.z3_status == "UNSAT"
    assert "inv_budget_within_limit" in unsat_plan.unsat_core
    assert "inv_pinned_tests_included" in unsat_plan.unsat_core


@pytest.mark.ac("AC-05")
def test_cold_start_without_duckdb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify planner uses deterministic fallback when DuckDB is absent."""
    from sandbox_init.test_planner import TestCaseSpec, TestCoveragePlanner

    missing_db = tmp_path / "does_not_exist" / "telemetry.duckdb"
    assert not missing_db.exists()
    monkeypatch.setenv("TEST_TELEMETRY_DB", str(missing_db))
    monkeypatch.setenv("TEST_TELEMETRY_DB_PATH", str(missing_db))

    candidates = [
        TestCaseSpec(
            repo="sandbox-init",
            nodeid="tests/test_alpha.py::test_one",
            est_duration_ms=None,
            risk_weight=20,
        ),
        TestCaseSpec(
            repo="sandbox-init",
            nodeid="tests/test_beta.py::test_two",
            est_duration_ms=None,
            risk_weight=10,
        ),
    ]

    planner = TestCoveragePlanner()
    plan = planner.plan(tier="tier-1", candidates=candidates)

    assert plan.cold_start is True
    assert plan.z3_status == "SAT"
    assert len(plan.selected_nodeids) == 2
    assert plan.estimated_total_ms == 500
    assert not missing_db.exists()


@pytest.mark.ac("AC-06")
def test_hygiene_string_length_and_no_host_paths() -> None:
    """AST-scan planner and test files for <= 85 char literals and no host paths."""
    targets: list[Path] = [REPO_ROOT / "tests" / "test_test_planner.py"]
    for src_name in ("test_planner.py", "test_telemetry.py"):
        candidate = REPO_ROOT / "src" / "sandbox_init" / src_name
        if candidate.is_file():
            targets.append(candidate)

    violations: list[str] = []
    for path in targets:
        raw = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT).as_posix()
        if HOST_HOME_TOKEN in raw:
            violations.append(f"{rel}: raw host home path detected")
        if HOST_USERS_TOKEN in raw:
            violations.append(f"{rel}: raw host Users path detected")

        tree = ast.parse(raw, filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            val = node.value
            lineno = getattr(node, "lineno", 0)
            end_lineno = getattr(node, "end_lineno", lineno)
            if HOST_HOME_TOKEN in val or HOST_USERS_TOKEN in val:
                violations.append(f"{rel}:{lineno}: host path in string literal")
            if lineno == end_lineno and len(val) > MAX_STR_LEN:
                violations.append(
                    f"{rel}:{lineno}: string literal len {len(val)} > {MAX_STR_LEN}"
                )

    assert not violations, "Hygiene violations:\n" + "\n".join(violations)


def _load_planner_module() -> Any:
    """Load sandbox_init.test_planner dynamically for CR-049 Red/Green tests."""
    return importlib.import_module("sandbox_init.test_planner")


def _load_manifest_module() -> Any:
    """Load sandbox_init.manifest dynamically for RiskRegisterEntry fixtures."""
    return importlib.import_module("sandbox_init.manifest")


def _seed_dynamic_telemetry_db(
    db_path: Path,
    runs: list[tuple[str, str, str, str, int, int, int, datetime]],
    timings: list[tuple[str, str, str, int, str, datetime]],
) -> None:
    """Seed deterministic test_runs and test_timings rows into DuckDB."""
    planner_mod = _load_planner_module()
    store = planner_mod.TestTelemetryStore(db_path)
    store.close()

    conn = duckdb.connect(str(db_path), read_only=False)
    try:
        conn.executemany(
            "INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            runs,
        )
        conn.executemany(
            "INSERT INTO test_timings VALUES (?, ?, ?, ?, ?, ?)",
            timings,
        )
    finally:
        conn.close()


def _sample_risk_register() -> tuple[Any, ...]:
    """Build deterministic RiskRegisterEntry fixtures for AC-02/AC-03 tests."""
    manifest_mod = _load_manifest_module()
    entry_cls = manifest_mod.RiskRegisterEntry
    return (
        entry_cls(
            risk_id="RSK-001",
            repo="*",
            module_patterns=("verifier", "z3"),
            tags=("smt",),
            severity=10,
            occurrence=6,
            detection=7,
            rpn=420,
            description="Formal Z3 SMT invariant soundness",
        ),
        entry_cls(
            risk_id="RSK-005",
            repo="*",
            module_patterns=("store", "duckdb"),
            tags=("storage",),
            severity=9,
            occurrence=5,
            detection=5,
            rpn=225,
            description="DuckDB concurrency and audit durability",
        ),
    )


@pytest.mark.ac("AC-02")
def test_ast_impact_edges_import_call_direct_and_syntax_error(
    tmp_path: Path,
) -> None:
    """Verify static AST import, call, direct_test edges and SyntaxError guard."""
    planner_mod = _load_planner_module()
    analyze_ast_impact = planner_mod.analyze_ast_impact
    edge_cls = planner_mod.AstImpactEdge

    repo = tmp_path / "ast-edges-repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "core.py").write_text(
        "\n".join(
            [
                "def compute_signature_hash(val: str) -> str:",
                "    return val",
                "",
                "def helper_fn() -> int:",
                "    return 7",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "src" / "pkg" / "service.py").write_text(
        "\n".join(
            [
                "from pkg.core import helper_fn",
                "",
                "def run_service() -> int:",
                "    return helper_fn()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_service.py").write_text(
        "\n".join(
            [
                "import pkg.service",
                "from pkg.core import helper_fn",
                "",
                "def test_service_flow() -> None:",
                "    assert pkg.service.run_service() == helper_fn()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_call_only.py").write_text(
        "\n".join(
            [
                "def test_unique_symbol_call(fn: object) -> None:",
                "    compute_signature_hash('abc')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_unrelated.py").write_text(
        "def test_ok() -> None:\n    assert True\n",
        encoding="utf-8",
    )

    impact = analyze_ast_impact(repo, ["src/pkg/core.py"])
    assert impact.fail_closed_full_repo is False
    assert "tests/test_service.py" in impact.impacted_tests
    assert "tests/test_call_only.py" in impact.impacted_tests
    assert "tests/test_unrelated.py" not in impact.impacted_tests

    edges = impact.impact_edges
    assert edges and all(isinstance(edge, edge_cls) for edge in edges)
    assert any(
        e.edge_kind == "import"
        and e.source_file == "src/pkg/core.py"
        and e.target_file == "tests/test_service.py"
        for e in edges
    )
    assert any(
        e.edge_kind == "call"
        and e.source_file == "src/pkg/core.py"
        and e.target_file == "tests/test_call_only.py"
        and e.symbol == "compute_signature_hash"
        for e in edges
    )

    direct_impact = analyze_ast_impact(repo, ["tests/test_unrelated.py"])
    assert direct_impact.fail_closed_full_repo is False
    assert any(
        e.edge_kind == "direct_test"
        and e.source_file == "tests/test_unrelated.py"
        and e.target_file == "tests/test_unrelated.py"
        and e.symbol == "test_unrelated"
        for e in direct_impact.impact_edges
    )

    # INVARIANT: SyntaxError in any non-target repo module fails closed safely.
    (repo / "src" / "pkg" / "broken_other.py").write_text(
        "def bad_syntax(:\n    pass\n",
        encoding="utf-8",
    )
    syntax_impact = analyze_ast_impact(repo, ["src/pkg/core.py"])
    assert syntax_impact.fail_closed_full_repo is True
    assert any("syntax-error" in reason for reason in syntax_impact.fail_closed_reasons)
    assert set(syntax_impact.impacted_tests) == {
        "tests/test_call_only.py",
        "tests/test_service.py",
        "tests/test_unrelated.py",
    }


@pytest.mark.ac("AC-02")
def test_dynamic_planner_duckdb_telemetry_flaky_and_cold_start(
    tmp_path: Path,
) -> None:
    """Verify read-only DuckDB failures, flaky bonus, RPN, and cold start."""
    planner_mod = _load_planner_module()
    spec_cls = planner_mod.TestCaseSpec
    planner_cls = planner_mod.TestCoveragePlanner
    risk_reg = _sample_risk_register()

    t0 = datetime(2026, 12, 14, 8, 0, 0)
    t1 = t0 + timedelta(minutes=5)
    t2 = t0 + timedelta(minutes=10)
    db_path = tmp_path / "telemetry_dynamic.duckdb"

    unhealed_id = "tests/test_verifier.py::test_unhealed_fail"
    flaky_id = "tests/test_store.py::test_flaky_transition"
    high_rpn_id = "tests/test_verifier.py::test_high_rpn"
    low_rpn_id = "tests/test_misc.py::test_low_rpn"
    skipped_id = "tests/test_skip.py::test_skipped_case"

    _seed_dynamic_telemetry_db(
        db_path,
        runs=[
            ("r1", "sandbox-init", "aaa", "tier-3", 1200, 5, 0, t0),
            ("r2", "sandbox-init", "bbb", "tier-3", 1300, 5, 2, t1),
            ("r3", "sandbox-init", "ccc", "tier-3", 1250, 5, 1, t2),
        ],
        timings=[
            ("r1", "sandbox-init", unhealed_id, 300, "passed", t0),
            ("r2", "sandbox-init", unhealed_id, 400, "failed", t1),
            ("r3", "sandbox-init", unhealed_id, 400, "error", t2),
            ("r1", "sandbox-init", flaky_id, 200, "passed", t0),
            ("r2", "sandbox-init", flaky_id, 250, "failed", t1),
            ("r3", "sandbox-init", flaky_id, 200, "passed", t2),
            ("r1", "sandbox-init", high_rpn_id, 300, "passed", t0),
            ("r2", "sandbox-init", high_rpn_id, 300, "passed", t1),
            ("r3", "sandbox-init", high_rpn_id, 300, "passed", t2),
            ("r1", "sandbox-init", low_rpn_id, 300, "passed", t0),
            ("r2", "sandbox-init", low_rpn_id, 300, "passed", t1),
            ("r3", "sandbox-init", low_rpn_id, 300, "passed", t2),
            ("r1", "sandbox-init", skipped_id, 100, "skipped", t0),
            ("r2", "sandbox-init", skipped_id, 100, "skipped", t1),
            ("r3", "sandbox-init", skipped_id, 100, "skipped", t2),
        ],
    )

    candidates = [
        spec_cls(repo="sandbox-init", nodeid=unhealed_id),
        spec_cls(repo="sandbox-init", nodeid=flaky_id),
        spec_cls(repo="sandbox-init", nodeid=high_rpn_id),
        spec_cls(repo="sandbox-init", nodeid=low_rpn_id),
        spec_cls(repo="sandbox-init", nodeid=skipped_id),
    ]

    planner = planner_cls(db_path=db_path)
    plan = planner.plan_dynamic(
        candidates=candidates,
        budget_ms=1000,
        risk_register=risk_reg,
    )

    assert plan.cold_start is False
    assert plan.z3_status == "SAT"
    assert plan.mode == "dynamic"
    assert plan.estimated_total_ms <= 1000
    assert unhealed_id in plan.pinned_failure_nodeids
    assert unhealed_id in plan.selected_nodeids
    assert skipped_id not in plan.pinned_failure_nodeids
    assert high_rpn_id in plan.selected_nodeids
    assert flaky_id in plan.selected_nodeids
    assert low_rpn_id in plan.skipped_nodeids

    rationale_by_id = {item.nodeid: item for item in plan.rationale}
    assert rationale_by_id[unhealed_id].pinned is True
    assert rationale_by_id[unhealed_id].last_outcome == "error"
    assert rationale_by_id[flaky_id].is_flaky is True
    assert rationale_by_id[flaky_id].flaky_bonus == 150
    assert rationale_by_id[flaky_id].rpn_score == 225
    assert rationale_by_id[high_rpn_id].rpn_score == 420
    assert "RSK-001" in rationale_by_id[high_rpn_id].matched_risk_ids

    pinned_flaky_plan = planner.plan_dynamic(
        candidates=candidates,
        budget_ms=1000,
        risk_register=risk_reg,
        pin_flaky=True,
    )
    flaky_rat = {r.nodeid: r for r in pinned_flaky_plan.rationale}[flaky_id]
    assert flaky_rat.pinned is True

    # INVARIANT: Cold-start mode must use 250ms default and never create DB.
    absent_db = tmp_path / "cold_start_dir" / "absent.duckdb"
    assert not absent_db.exists()
    cold_planner = planner_cls(db_path=absent_db)
    cold_plan = cold_planner.plan_dynamic(
        candidates=[
            spec_cls(repo="sandbox-init", nodeid=high_rpn_id),
            spec_cls(repo="sandbox-init", nodeid=low_rpn_id),
        ],
        budget_ms=1000,
        risk_register=risk_reg,
    )
    assert cold_plan.cold_start is True
    assert cold_plan.z3_status == "SAT"
    assert cold_plan.estimated_total_ms == 500
    assert not absent_db.exists()


@pytest.mark.ac("AC-02")
def test_dynamic_planner_cli_json_markdown_and_text_reports(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI plan --mode dynamic emits JSON, Markdown, and text reports."""
    planner_mod = _load_planner_module()
    plan_cls = planner_mod.DynamicCoveragePlan

    repo = tmp_path / "cli-dyn-repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "pkg" / "verifier.py").write_text(
        "def verify_invariant() -> bool:\n    return True\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_verifier.py").write_text(
        "\n".join(
            [
                "from pkg.verifier import verify_invariant",
                "",
                "def test_z3_soundness() -> None:",
                "    assert verify_invariant()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_misc.py").write_text(
        "def test_simple() -> None:\n    assert True\n",
        encoding="utf-8",
    )

    missing_db = tmp_path / "no_telemetry.duckdb"
    base_argv = [
        "plan",
        "--mode",
        "dynamic",
        "--db",
        str(missing_db),
        "--repo",
        "sandbox-init",
        "--repo-root",
        str(repo),
        "--changed",
        "src/pkg/verifier.py",
        "--budget-ms",
        "2000",
    ]

    rc_json = planner_mod.main([*base_argv, "--format", "json"])
    assert rc_json == 0
    json_out = capsys.readouterr().out
    parsed = plan_cls.model_validate_json(json_out)
    assert parsed.mode == "dynamic"
    assert parsed.z3_status == "SAT"
    assert parsed.budget_ms == 2000
    assert parsed.estimated_total_ms <= 2000
    assert "tests/test_verifier.py::test_z3_soundness" in parsed.selected_nodeids
    assert parsed.total_rpn_covered > 0
    assert parsed.matched_ast_edges
    assert not missing_db.exists()

    rc_md = planner_mod.main([*base_argv, "--format", "markdown"])
    assert rc_md == 0
    md_out = capsys.readouterr().out
    assert "|" in md_out
    assert "tests/test_verifier.py::test_z3_soundness" in md_out
    assert "SAT" in md_out

    rc_txt = planner_mod.main([*base_argv, "--format", "text"])
    assert rc_txt == 0
    txt_out = capsys.readouterr().out
    assert "tests/test_verifier.py::test_z3_soundness" in txt_out


@pytest.mark.ac("AC-03")
def test_dynamic_planner_z3_invariants_and_permutation_invariance(
    tmp_path: Path,
) -> None:
    """Prove QF_LIA budget/pin invariants and exact tie-break determinism."""
    planner_mod = _load_planner_module()
    spec_cls = planner_mod.TestCaseSpec
    planner_cls = planner_mod.TestCoveragePlanner
    risk_reg = _sample_risk_register()

    t0 = datetime(2026, 12, 14, 9, 0, 0)
    db_path = tmp_path / "perm_invariance.duckdb"
    pinned_id = "tests/test_pin.py::test_recent_failure"
    _seed_dynamic_telemetry_db(
        db_path,
        runs=[("r1", "sandbox-init", "aaa", "tier-3", 400, 1, 1, t0)],
        timings=[("r1", "sandbox-init", pinned_id, 400, "failed", t0)],
    )

    budget_ms = 1500
    # NOTE: 4 tied tests (300ms, base RPN=10) compete for 600ms remaining budget.
    base_candidates = [
        spec_cls(repo="sandbox-init", nodeid=pinned_id, est_duration_ms=400),
        spec_cls(
            repo="sandbox-init",
            nodeid="tests/test_verifier.py::test_top_rpn",
            est_duration_ms=500,
        ),
        spec_cls(
            repo="sandbox-init",
            nodeid="tests/test_a.py::test_tie_1",
            est_duration_ms=300,
        ),
        spec_cls(
            repo="sandbox-init",
            nodeid="tests/test_b.py::test_tie_2",
            est_duration_ms=300,
        ),
        spec_cls(
            repo="sandbox-init",
            nodeid="tests/test_c.py::test_tie_3",
            est_duration_ms=300,
        ),
        spec_cls(
            repo="sandbox-init",
            nodeid="tests/test_d.py::test_tie_4",
            est_duration_ms=300,
        ),
    ]

    planner = planner_cls(db_path=db_path)
    baseline = planner.plan_dynamic(
        candidates=base_candidates,
        budget_ms=budget_ms,
        risk_register=risk_reg,
    )
    assert baseline.z3_status == "SAT"
    assert pinned_id in baseline.selected_nodeids
    assert "tests/test_verifier.py::test_top_rpn" in baseline.selected_nodeids
    assert "tests/test_a.py::test_tie_1" in baseline.selected_nodeids
    assert "tests/test_b.py::test_tie_2" in baseline.selected_nodeids
    assert "tests/test_c.py::test_tie_3" in baseline.skipped_nodeids
    assert "tests/test_d.py::test_tie_4" in baseline.skipped_nodeids

    permutations = [
        list(reversed(base_candidates)),
        [base_candidates[i] for i in (5, 2, 0, 4, 1, 3)],
        [base_candidates[i] for i in (3, 1, 5, 2, 4, 0)],
        [base_candidates[i] for i in (4, 3, 2, 1, 0, 5)],
    ]
    base_rationale = [item.model_dump() for item in baseline.rationale]
    for perm in permutations:
        other = planner.plan_dynamic(
            candidates=perm,
            budget_ms=budget_ms,
            risk_register=risk_reg,
        )
        assert other.selected_nodeids == baseline.selected_nodeids
        assert other.skipped_nodeids == baseline.skipped_nodeids
        assert other.estimated_total_ms == baseline.estimated_total_ms
        assert other.total_priority_score == baseline.total_priority_score
        assert [item.model_dump() for item in other.rationale] == base_rationale

    # Independent Z3 QF_LIA proof of budget and pinned failure constraints.
    selected_set = set(baseline.selected_nodeids)
    solver = z3.Solver()
    dur_terms: list[z3.ArithRef] = []
    for idx, spec in enumerate(base_candidates):
        xv = z3.Int(f"dyn_x_{idx}")
        solver.add(xv == (1 if spec.nodeid in selected_set else 0))
        if spec.nodeid == pinned_id:
            solver.add(xv == 1)
        dur_terms.append(z3.IntVal(int(spec.est_duration_ms or 250)) * xv)
    solver.add(z3.Sum(dur_terms) <= z3.IntVal(budget_ms))
    assert solver.check() == z3.sat


@pytest.mark.ac("AC-03")
def test_dynamic_planner_pinned_overflow_fails_closed_esc03(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify pinned failure overflow returns UNSAT, ESC-03, and exit code 1."""
    planner_mod = _load_planner_module()
    spec_cls = planner_mod.TestCaseSpec
    planner_cls = planner_mod.TestCoveragePlanner
    risk_reg = _sample_risk_register()

    repo = tmp_path / "overflow-repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_fail_a.py").write_text(
        "def test_alpha() -> None:\n    assert False\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_fail_b.py").write_text(
        "def test_beta() -> None:\n    assert False\n",
        encoding="utf-8",
    )

    fail_a = "tests/test_fail_a.py::test_alpha"
    fail_b = "tests/test_fail_b.py::test_beta"
    t0 = datetime(2026, 12, 14, 10, 0, 0)
    db_path = tmp_path / "overflow.duckdb"
    _seed_dynamic_telemetry_db(
        db_path,
        runs=[("r1", "sandbox-init", "aaa", "tier-3", 1300, 2, 2, t0)],
        timings=[
            ("r1", "sandbox-init", fail_a, 700, "failed", t0),
            ("r1", "sandbox-init", fail_b, 600, "error", t0),
        ],
    )

    planner = planner_cls(db_path=db_path)
    candidates = [
        spec_cls(repo="sandbox-init", nodeid=fail_a),
        spec_cls(repo="sandbox-init", nodeid=fail_b),
    ]
    plan = planner.plan_dynamic(
        candidates=candidates,
        budget_ms=1000,
        risk_register=risk_reg,
    )

    assert plan.z3_status == "UNSAT"
    assert "inv_budget_within_limit" in plan.unsat_core
    assert "inv_pinned_failures_included" in plan.unsat_core
    assert plan.escalation_code == "ESC-03"
    assert plan.overflow_ms == 300
    assert plan.selected_nodeids == ()
    assert set(plan.pinned_overflow_nodeids) == {fail_a, fail_b}

    rc_json = planner_mod.main(
        [
            "plan",
            "--mode",
            "dynamic",
            "--db",
            str(db_path),
            "--repo",
            "sandbox-init",
            "--repo-root",
            str(repo),
            "--budget-ms",
            "1000",
            "--format",
            "json",
        ]
    )
    assert rc_json == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["z3_status"] == "UNSAT"
    assert payload["escalation_code"] == "ESC-03"
    assert payload["overflow_ms"] == 300
    assert set(payload["pinned_overflow_nodeids"]) == {fail_a, fail_b}

    rc_md = planner_mod.main(
        [
            "plan",
            "--mode",
            "dynamic",
            "--db",
            str(db_path),
            "--repo",
            "sandbox-init",
            "--repo-root",
            str(repo),
            "--budget-ms",
            "1000",
            "--format",
            "markdown",
        ]
    )
    assert rc_md == 1
    md_out = capsys.readouterr().out
    assert "ESC-03" in md_out
    assert "300" in md_out
