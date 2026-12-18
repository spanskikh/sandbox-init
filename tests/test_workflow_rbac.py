"""Red-phase tests for sandbox_init.workflow_rbac (CR-052 / FEAT-033)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from sandbox_init.workflow_rbac import (
    MermaidDriftResult,
    WorkflowRbacSpec,
    WorkflowVerificationResult,
    check_mermaid_drift,
    compile_mermaid,
    load_workflow_spec,
    verify_workflow_z3,
)

_SHA256_HEADER_RE = re.compile(r"^%%\s+sha256:\s+[0-9a-f]{64}$")


def _sample_spec_dict() -> dict[str, Any]:
    """Return a valid baseline WorkflowRbacSpec mapping for tests.

    Returns:
        Dictionary satisfying the locked WorkflowRbacSpec contract.
    """
    return {
        "workflow_id": "cr_release_gate",
        "version": "1.0.0",
        "states": [
            {"id": "draft", "label": "Draft"},
            {"id": "in_review", "label": "In Review"},
            {"id": "approved", "label": "Approved"},
        ],
        "initial_state": "draft",
        "terminal_states": ["approved"],
        "roles": [
            {
                "id": "author",
                "label": "Author",
                "permissions": ["submit"],
            },
            {
                "id": "approver",
                "label": "Approver",
                "permissions": ["approve"],
            },
            {
                "id": "viewer",
                "label": "Viewer",
                "permissions": [],
            },
        ],
        "transitions": [
            {
                "id": "t_submit",
                "source": "draft",
                "target": "in_review",
                "action": "submit",
                "allowed_roles": ["author"],
            },
            {
                "id": "t_approve",
                "source": "in_review",
                "target": "approved",
                "action": "approve",
                "allowed_roles": ["approver"],
            },
        ],
        "master_data": [
            {
                "id": "md_env_hippo",
                "category": "node",
                "value": "hippo-24gb",
                "active": True,
            }
        ],
    }


@pytest.mark.ac("AC-01")
def test_valid_spec_and_load_workflow_spec_yaml(tmp_path: Path) -> None:
    """Verify valid spec loads cleanly from mapping and YAML file."""
    raw = _sample_spec_dict()
    spec_from_map = load_workflow_spec(raw)
    assert isinstance(spec_from_map, WorkflowRbacSpec)
    assert spec_from_map.initial_state == "draft"
    assert spec_from_map.terminal_states == ["approved"]
    assert len(spec_from_map.master_data) == 1

    yaml_file = tmp_path / "workflow_rbac.yaml"
    yaml_file.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    spec_from_yaml = load_workflow_spec(yaml_file)
    assert spec_from_yaml == spec_from_map


@pytest.mark.ac("AC-01")
def test_workflow_spec_forbids_extra_fields() -> None:
    """Verify WorkflowRbacSpec and nested models reject unknown fields."""
    raw = _sample_spec_dict()
    raw["unexpected_key"] = "forbidden"
    with pytest.raises(ValidationError):
        WorkflowRbacSpec.model_validate(raw)

    raw_nested = _sample_spec_dict()
    raw_nested["states"][0]["rogue_field"] = 123
    with pytest.raises(ValidationError):
        WorkflowRbacSpec.model_validate(raw_nested)


@pytest.mark.ac("AC-01")
@pytest.mark.parametrize(
    "section",
    ["states", "roles", "transitions", "master_data"],
)
def test_workflow_spec_rejects_duplicate_ids(section: str) -> None:
    """Verify duplicate IDs in states, roles, transitions, or master_data fail."""
    raw = _sample_spec_dict()
    raw[section].append(dict(raw[section][0]))
    with pytest.raises(ValidationError):
        WorkflowRbacSpec.model_validate(raw)


@pytest.mark.ac("AC-01")
def test_workflow_spec_rejects_dangling_initial_or_terminal_state() -> None:
    """Verify initial_state and terminal_states must reference declared states."""
    bad_init = _sample_spec_dict()
    bad_init["initial_state"] = "nonexistent"
    with pytest.raises(ValidationError):
        WorkflowRbacSpec.model_validate(bad_init)

    bad_term = _sample_spec_dict()
    bad_term["terminal_states"] = ["missing_terminal"]
    with pytest.raises(ValidationError):
        WorkflowRbacSpec.model_validate(bad_term)


@pytest.mark.ac("AC-02")
def test_verify_workflow_z3_sat_on_valid_spec() -> None:
    """Verify valid reachable RBAC spec proves SAT via Z3."""
    spec = WorkflowRbacSpec.model_validate(_sample_spec_dict())
    result = verify_workflow_z3(spec)
    assert isinstance(result, WorkflowVerificationResult)
    assert result.sat is True
    assert result.unsat_cores == []
    assert result.violations == []


@pytest.mark.ac("AC-02")
def test_unreachable_state_returns_unsat_and_unsat_core() -> None:
    """Verify unreachable state yields UNSAT with non-empty Z3 unsat_core."""
    raw = _sample_spec_dict()
    raw["states"].append({"id": "orphaned", "label": "Orphaned"})
    spec = WorkflowRbacSpec.model_validate(raw)

    result = verify_workflow_z3(spec)
    assert result.sat is False
    assert len(result.unsat_cores) >= 1
    assert all(len(core) >= 1 for core in result.unsat_cores)
    assert any("orphaned" in msg or "WF-INV-01" in msg for msg in result.violations)


@pytest.mark.ac("AC-02")
def test_unauthorized_role_transition_returns_unsat_and_core() -> None:
    """Verify unauthorized role queries and static RBAC gaps prove UNSAT."""
    spec = WorkflowRbacSpec.model_validate(_sample_spec_dict())

    # INVARIANT: Viewer role is not authorized to execute t_approve.
    denied = verify_workflow_z3(spec, role="viewer", transition_id="t_approve")
    assert denied.sat is False
    assert len(denied.unsat_cores) >= 1
    assert all(len(core) >= 1 for core in denied.unsat_cores)
    assert len(denied.violations) >= 1

    # INVARIANT: Undeclared role referenced in allowed_roles must fail WF-INV-02.
    bad_raw = _sample_spec_dict()
    bad_raw["transitions"][1]["allowed_roles"] = ["ghost_admin"]
    bad_spec = WorkflowRbacSpec.model_validate(bad_raw)
    static_res = verify_workflow_z3(bad_spec)
    assert static_res.sat is False
    assert len(static_res.unsat_cores) >= 1
    assert len(static_res.violations) >= 1


@pytest.mark.ac("AC-02")
def test_terminal_state_outgoing_transition_returns_unsat() -> None:
    """Verify transition exiting a terminal state proves UNSAT with core."""
    raw = _sample_spec_dict()
    raw["transitions"].append(
        {
            "id": "t_reopen",
            "source": "approved",
            "target": "draft",
            "action": "approve",
            "allowed_roles": ["approver"],
        }
    )
    spec = WorkflowRbacSpec.model_validate(raw)
    result = verify_workflow_z3(spec)
    assert result.sat is False
    assert len(result.unsat_cores) >= 1
    assert len(result.violations) >= 1


@pytest.mark.ac("AC-03")
def test_compile_mermaid_deterministic_sha256_and_line_limit() -> None:
    """Verify Mermaid output has SHA-256 header, determinism, and <=85-char lines."""
    spec = WorkflowRbacSpec.model_validate(_sample_spec_dict())
    first = compile_mermaid(spec)
    second = compile_mermaid(spec)
    assert first == second

    lines = first.splitlines()
    assert len(lines) >= 4
    assert _SHA256_HEADER_RE.match(lines[0]) is not None
    assert "stateDiagram-v2" in lines
    assert "[*] --> draft" in lines
    assert "approved --> [*]" in lines
    assert all(len(line) <= 85 for line in lines)


@pytest.mark.ac("AC-03")
def test_check_mermaid_drift_passes_and_detects_tamper(tmp_path: Path) -> None:
    """Verify check_mermaid_drift passes on exact output and fails on tamper."""
    spec = WorkflowRbacSpec.model_validate(_sample_spec_dict())
    compiled = compile_mermaid(spec)

    clean = check_mermaid_drift(spec, compiled)
    assert isinstance(clean, MermaidDriftResult)
    assert clean.drifted is False
    assert clean.actual_sha256 == clean.expected_sha256

    mmd_file = tmp_path / "STATE_CHART.mmd"
    mmd_file.write_text(compiled + "\ndraft --> approved : tamper\n", encoding="utf-8")
    drifted = check_mermaid_drift(spec, mmd_file)
    assert drifted.drifted is True
    assert bool(drifted.diff_summary.strip())


@pytest.mark.ac("AC-02")
@pytest.mark.ac("AC-03")
@settings(max_examples=12, deadline=None)
@given(num_states=st.integers(min_value=2, max_value=6))
def test_hypothesis_chain_workflow_sat_and_orphan_unsat(num_states: int) -> None:
    """Property: linear N-state RBAC chain is SAT; adding orphan flips UNSAT."""
    states = [{"id": f"s{idx}", "label": f"State {idx}"} for idx in range(num_states)]
    actions = [f"step_{idx}" for idx in range(num_states - 1)]
    transitions = [
        {
            "id": f"t_{idx}",
            "source": f"s{idx}",
            "target": f"s{idx + 1}",
            "action": actions[idx],
            "allowed_roles": ["operator"],
        }
        for idx in range(num_states - 1)
    ]
    raw: dict[str, Any] = {
        "workflow_id": f"chain_{num_states}",
        "version": "1.0.0",
        "states": states,
        "initial_state": "s0",
        "terminal_states": [f"s{num_states - 1}"],
        "roles": [
            {"id": "operator", "label": "Operator", "permissions": actions},
        ],
        "transitions": transitions,
        "master_data": [],
    }
    spec = WorkflowRbacSpec.model_validate(raw)
    sat_res = verify_workflow_z3(spec)
    assert sat_res.sat is True

    mmd = compile_mermaid(spec)
    assert mmd == compile_mermaid(spec)
    assert all(len(line) <= 85 for line in mmd.splitlines())

    raw_orphan = dict(raw)
    raw_orphan["states"] = [*states, {"id": "isolated_x", "label": "Isolated"}]
    orphan_spec = WorkflowRbacSpec.model_validate(raw_orphan)
    unsat_res = verify_workflow_z3(orphan_spec)
    assert unsat_res.sat is False
    assert len(unsat_res.unsat_cores) >= 1
