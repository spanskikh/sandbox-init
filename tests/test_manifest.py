"""SDET tests for cluster_manifest.json Pydantic v2 + Z3 verification (CR-046)."""

from __future__ import annotations

import importlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from sandbox_init.manifest import (
    ClusterManifest,
    get_fallback_manifest_path,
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
    fb_cr = re.fullmatch(r"CR-(\d{3})", fallback.cluster_release)
    assert fb_cr is not None and int(fb_cr.group(1)) >= 46
    assert fallback.total_disjoint_tools == 32
    assert fallback.total_offline_tests >= 863
    assert fallback.total_offline_tests == sum(
        entry.offline_test_count for entry in fallback.repos.values()
    )
    assert len(fallback.repos) == 8
    assert len(fallback.redteam_families) == 10
    assert fallback.redteam_cases == 50
    assert list(fallback.uat_scenarios) == [f"UAT-{i}" for i in range(1, 9)]
    assert len(fallback.golden_scenarios) == 8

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
    assert ok.total_disjoint_tools == 32
    assert ok.total_offline_tests == manifest.total_offline_tests
    assert ok.repo_count == 8

    raw: dict[str, Any] = manifest.model_dump(mode="json")
    with_extra = {**raw, "unexpected_field": 123}
    with pytest.raises(ValidationError):
        ClusterManifest.model_validate(with_extra)

    bad_tool_sum = ClusterManifest.model_validate(
        {**raw, "total_disjoint_tools": 31}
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
        {**raw, "repos": dup_repos, "total_disjoint_tools": 33}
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


def _load_manifest_module() -> Any:
    """Load sandbox_init.manifest dynamically for CR-049 contract checks."""
    return importlib.import_module("sandbox_init.manifest")


@pytest.mark.ac("AC-01")
def test_risk_register_entry_pydantic_validation() -> None:
    """Verify RiskRegisterEntry enforces extra=forbid, bounds, and uniqueness."""
    manifest_mod = _load_manifest_module()
    risk_entry_cls = manifest_mod.RiskRegisterEntry

    valid = risk_entry_cls(
        risk_id="RSK-001",
        repo="*",
        module_patterns=("verifier", "z3"),
        tags=("smt", "formal"),
        severity=10,
        occurrence=6,
        detection=7,
        rpn=420,
        description="Formal Z3 SMT invariant soundness",
    )
    assert valid.risk_id == "RSK-001"
    assert valid.rpn == valid.severity * valid.occurrence * valid.detection

    with pytest.raises(ValidationError):
        risk_entry_cls.model_validate(
            {**valid.model_dump(mode="json"), "unknown_extra": True}
        )

    for field_name, bad_val in (
        ("severity", 0),
        ("severity", 11),
        ("occurrence", 0),
        ("occurrence", 11),
        ("detection", 0),
        ("detection", 11),
        ("risk_id", "RISK-01"),
        ("module_patterns", ()),
        ("module_patterns", ("dup", "dup")),
        ("module_patterns", ("  ",)),
        ("tags", ("same", "same")),
    ):
        payload = {**valid.model_dump(mode="json"), field_name: bad_val}
        with pytest.raises(ValidationError):
            risk_entry_cls.model_validate(payload)


@pytest.mark.ac("AC-01")
def test_risk_register_z3_counterexample_proofs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove verify_manifest_z3 catches bad RPN, unknown repo, and dup IDs."""
    monkeypatch.setenv("CLUSTER_MANIFEST_PATH", "")
    manifest_mod = _load_manifest_module()
    # INVARIANT: RiskRegisterEntry must exist before ClusterManifest parses it.
    _ = manifest_mod.RiskRegisterEntry

    base_manifest = load_cluster_manifest(prefer_sibling=False)
    base_raw: dict[str, Any] = base_manifest.model_dump(mode="json")

    valid_entry = {
        "risk_id": "RSK-001",
        "repo": "sandbox-init",
        "module_patterns": ["verifier", "z3"],
        "tags": ["smt"],
        "severity": 10,
        "occurrence": 6,
        "detection": 7,
        "rpn": 420,
        "description": "Formal Z3 SMT soundness",
    }
    valid_manifest = ClusterManifest.model_validate(
        {**base_raw, "risk_register": [valid_entry]}
    )
    ok_verdict = verify_manifest_z3(valid_manifest)
    assert ok_verdict.passed is True
    assert ok_verdict.z3_status == "SAT"
    assert ok_verdict.unsat_core == []

    # 1. Tampered RPN != severity * occurrence * detection
    bad_rpn_manifest = ClusterManifest.model_validate(
        {**base_raw, "risk_register": [{**valid_entry, "rpn": 419}]}
    )
    rpn_verdict = verify_manifest_z3(bad_rpn_manifest)
    assert rpn_verdict.passed is False
    assert rpn_verdict.z3_status == "UNSAT"
    assert "inv_risk_rpn_exact_RSK-001" in rpn_verdict.unsat_core

    # 2. Unknown repo reference
    bad_repo_manifest = ClusterManifest.model_validate(
        {
            **base_raw,
            "risk_register": [{**valid_entry, "repo": "nonexistent-repo"}],
        }
    )
    repo_verdict = verify_manifest_z3(bad_repo_manifest)
    assert repo_verdict.passed is False
    assert repo_verdict.z3_status == "UNSAT"
    assert "inv_risk_repo_known_RSK-001" in repo_verdict.unsat_core

    # 3. Duplicate risk_id entries
    dup_manifest = ClusterManifest.model_validate(
        {**base_raw, "risk_register": [valid_entry, valid_entry]}
    )
    dup_verdict = verify_manifest_z3(dup_manifest)
    assert dup_verdict.passed is False
    assert dup_verdict.z3_status == "UNSAT"
    assert "inv_risk_ids_unique" in dup_verdict.unsat_core


@pytest.mark.ac("AC-01")
def test_canonical_manifest_has_cr049_risk_register_and_fallback_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify RSK-001..RSK-010 and exact sibling/fallback parity for CR-049."""
    monkeypatch.setenv("CLUSTER_MANIFEST_PATH", "")
    fallback_path = get_fallback_manifest_path()
    fallback_raw: dict[str, Any] = json.loads(
        fallback_path.read_text(encoding="utf-8")
    )
    sibling_path = PROJECTS_ROOT / "spanskikh" / "cluster_manifest.json"
    if sibling_path.is_file():
        sibling_raw: dict[str, Any] = json.loads(
            sibling_path.read_text(encoding="utf-8")
        )
        assert sibling_raw == fallback_raw, "Sibling/fallback manifest drift"

    manifest: Any = load_cluster_manifest(prefer_sibling=False, verify=True)
    assert manifest.schema_version == "1.0.0"
    cr_match = re.fullmatch(r"CR-(\d{3})", str(manifest.cluster_release))
    assert cr_match is not None and int(cr_match.group(1)) >= 49
    assert manifest.total_disjoint_tools == 32

    risk_entries = list(manifest.risk_register)
    expected_ids = [f"RSK-{idx:03d}" for idx in range(1, 11)]
    assert [entry.risk_id for entry in risk_entries] == expected_ids
    for entry in risk_entries:
        assert entry.rpn == entry.severity * entry.occurrence * entry.detection
        assert entry.repo == "*" or entry.repo in manifest.repos
