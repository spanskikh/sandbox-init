"""SDET tests for cluster_manifest.json Pydantic v2 + Z3 verification (CR-046)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from sandbox_init.manifest import (
    ClusterManifest,
    load_cluster_manifest,
    verify_manifest_z3,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PROJECTS_ROOT = REPO_ROOT.parent
TMP_SCRATCH = PROJECTS_ROOT / "tmp"


@pytest.mark.ac("AC-01")
def test_manifest_loads_sibling_and_fallback_with_exact_totals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLUSTER_MANIFEST_PATH", "")
    fallback = load_cluster_manifest(prefer_sibling=False)
    assert fallback.schema_version == "1.0.0"
    assert fallback.cluster_release == "CR-046"
    assert fallback.total_disjoint_tools == 28
    assert fallback.total_offline_tests == 863
    assert len(fallback.repos) == 7
    assert len(fallback.redteam_families) == 10
    assert fallback.redteam_cases == 50
    assert list(fallback.uat_scenarios) == [f"UAT-{i}" for i in range(1, 9)]
    assert len(fallback.golden_scenarios) == 7

    sibling_path = PROJECTS_ROOT / "spanskikh" / "cluster_manifest.json"
    if sibling_path.is_file():
        sibling = load_cluster_manifest(prefer_sibling=True)
        assert sibling.model_dump(mode="json") == fallback.model_dump(mode="json")


@pytest.mark.ac("AC-02")
def test_manifest_pydantic_extra_forbid_and_z3_invariants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLUSTER_MANIFEST_PATH", "")
    manifest = load_cluster_manifest(prefer_sibling=False)
    ok = verify_manifest_z3(manifest)
    assert ok.passed is True
    assert ok.z3_status == "SAT"
    assert ok.unsat_core == []
    assert ok.violations == []
    assert ok.total_disjoint_tools == 28
    assert ok.total_offline_tests == 863
    assert ok.repo_count == 7

    raw: dict[str, Any] = manifest.model_dump(mode="json")
    with_extra = {**raw, "unexpected_field": 123}
    with pytest.raises(ValidationError):
        ClusterManifest.model_validate(with_extra)

    bad_tool_sum = ClusterManifest.model_validate(
        {**raw, "total_disjoint_tools": 27}
    )
    res_tool = verify_manifest_z3(bad_tool_sum)
    assert res_tool.passed is False
    assert res_tool.z3_status == "UNSAT"
    assert "inv_tool_sum_exact" in res_tool.unsat_core

    bad_test_sum = ClusterManifest.model_validate(
        {**raw, "total_offline_tests": 999}
    )
    res_test = verify_manifest_z3(bad_test_sum)
    assert res_test.passed is False
    assert res_test.z3_status == "UNSAT"
    assert "inv_test_sum_exact" in res_test.unsat_core

    dup_repos = json.loads(json.dumps(raw["repos"]))
    dup_repos["hostel-ops"]["mcp_tools"] = sorted(
        [*dup_repos["hostel-ops"]["mcp_tools"], "audit_policy_ruleset"]
    )
    bad_dup = ClusterManifest.model_validate(
        {**raw, "repos": dup_repos, "total_disjoint_tools": 29}
    )
    res_dup = verify_manifest_z3(bad_dup)
    assert res_dup.passed is False
    assert res_dup.z3_status == "UNSAT"
    assert any("disjoint" in item for item in res_dup.unsat_core)


@pytest.mark.ac("AC-02")
def test_load_cluster_manifest_env_override_rejects_tampered_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLUSTER_MANIFEST_PATH", "")
    manifest = load_cluster_manifest(prefer_sibling=False)
    TMP_SCRATCH.mkdir(parents=True, exist_ok=True)
    tampered = TMP_SCRATCH / "cr046_test_tampered_manifest.json"
    try:
        payload = manifest.model_dump(mode="json")
        payload["total_offline_tests"] = 1
        tampered.write_text(
            json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
        )
        monkeypatch.setenv("CLUSTER_MANIFEST_PATH", str(tampered))
        with pytest.raises(ValueError, match="Z3 manifest verification failed"):
            load_cluster_manifest()
    finally:
        if tampered.exists():
            tampered.unlink()
