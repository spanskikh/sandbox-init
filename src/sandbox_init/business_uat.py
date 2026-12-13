from __future__ import annotations

import argparse
import asyncio
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from mcp.client.session import ClientSession
from mcp.client.stdio import stdio_client
from pydantic import BaseModel, ConfigDict, Field

from sandbox_init.contracts import (
    ClusterPlanProposal,
    NodeAllocation,
    NodeMemorySnapshot,
)
from sandbox_init.orchestrator import (
    DEFAULT_REPO_ROOT,
    HopRepo,
    _build_worker_params,
    _extract_payload,
    replay_and_verify_golden_trace,
    run_supervisor_chain,
)
from sandbox_init.sbom import sanitize_cyclonedx_bom, verify_sanitized_bom
from sandbox_init.store import AuditStore
from sandbox_init.telemetry import parse_proc_meminfo
from sandbox_init.topology import build_topology_env
from sandbox_init.trace import build_root_trace_context
from sandbox_init.verifier import verify_cluster_plan

UatScenarioId = Literal[
    "UAT-1", "UAT-2", "UAT-3", "UAT-4", "UAT-5", "UAT-6", "UAT-7", "UAT-8"
]
ProductGuideStatus = Literal["verified", "skipped_missing", "failed"]

ALL_UAT_SCENARIOS: tuple[UatScenarioId, ...] = (
    "UAT-1",
    "UAT-2",
    "UAT-3",
    "UAT-4",
    "UAT-5",
    "UAT-6",
    "UAT-7",
    "UAT-8",
)

REQUIRED_GUIDE_SECTIONS: tuple[str, ...] = (
    "### 3.1 `sandbox-init`",
    "### 3.2 `abstract-ops`",
    "### 3.3 `interview-ops`",
    "### 3.4 `hostel-ops`",
    "### 3.5 `logistics-ops`",
    "### 3.6 `telemetry-ops`",
    "## 4. Unified Multi-Agent Supervisor Workflow",
)

REQUIRED_GUIDE_TOOLS: tuple[str, ...] = (
    "check_cluster_allocation",
    "check_cluster_plan",
    "synthesize_valid_allocation",
    "record_node_memory_telemetry",
    "audit_policy_ruleset",
    "synthesize_verified_policy",
    "abstract_verify_cbom_pqc_readiness",
    "hybrid_search_ssot",
    "generate_verified_cv_claims",
    "audit_cv_proposal",
    "audit_hostel_checkin",
    "ingest_operator_checkin_note",
    "mark_bed_cleaned",
    "reconcile_inbound",
    "verify_slotting",
    "classify_customs",
    "plan_delivery_route",
    "apply_order_webhook",
    "query_audit_trail",
    "run_order_pipeline",
    "logistics_verify_warehouse_flow",
    "logistics_verify_expedition_manifest",
    "logistics_verify_scm_plan",
    "telemetry_get_cell_topology",
    "telemetry_verify_cell_state",
    "telemetry_verify_gate_occupancy",
    "telemetry_query_bitemporal_state",
    "telemetry_run_chaos_simulation",
)


class UatScenarioResult(BaseModel):
    """Execution verdict and business telemetry for one PRODUCT_GUIDE UAT workflow."""

    model_config = ConfigDict(frozen=True)

    uat_id: UatScenarioId
    title: str = Field(min_length=1)
    product_guide_section: str = Field(min_length=1)
    stakeholder_role: str = Field(min_length=1)
    target_repos: list[str]
    trace_id: str = Field(min_length=32, max_length=32)
    passed: bool
    invariants_verified: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)


class BusinessUatReport(BaseModel):
    """Aggregated End-to-End Business UAT report across UAT-1..UAT-7 workflows."""

    model_config = ConfigDict(frozen=True)

    suite_id: str = Field(min_length=1)
    passed: bool
    total_scenarios: int = Field(ge=0)
    passed_scenarios: int = Field(ge=0)
    failed_scenarios: int = Field(ge=0)
    product_guide_path: str
    product_guide_verified: bool
    product_guide_status: ProductGuideStatus = "verified"
    scenarios: list[UatScenarioResult] = Field(default_factory=list)


async def _call_worker_tool(
    repo: HopRepo,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    projects_root: Path,
    scratch_dir: Path,
    trace_id: str,
    span_id: str,
) -> dict[str, Any]:
    params = _build_worker_params(
        repo,
        projects_root,
        scratch_dir,
        live=False,
        trace_id=trace_id,
        span_id=span_id,
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool_name, arguments)
            return _extract_payload(result)


async def _run_uat_1_capacity_and_sbom(
    *,
    suite_id: str,
    projects_root: Path,
    scratch_dir: Path,
    store: AuditStore,
    deterministic_trace: bool,
) -> UatScenarioResult:
    del projects_root, scratch_dir
    ctx = build_root_trace_context(
        f"uat:{suite_id}:UAT-1",
        deterministic=deterministic_trace,
    )
    sat_plan = ClusterPlanProposal(
        hippo=NodeAllocation(llm_ram_gb=15, db_ram_gb=4, reserve_gb=4),
        rhino=NodeAllocation(llm_ram_gb=0, db_ram_gb=4, reserve_gb=3),
    )
    sat_verdict = verify_cluster_plan(sat_plan)

    unsat_plan = ClusterPlanProposal(
        hippo=NodeAllocation(llm_ram_gb=12, db_ram_gb=4, reserve_gb=4),
        rhino=NodeAllocation(llm_ram_gb=7, db_ram_gb=5, reserve_gb=3),
    )
    unsat_verdict = verify_cluster_plan(unsat_plan)

    meminfo_fixture = (
        "MemTotal:       25165824 kB\n"
        "MemFree:         2097152 kB\n"
        "MemAvailable:    8912896 kB\n"
    )
    total_gb, available_gb = parse_proc_meminfo(meminfo_fixture)
    used_gb = round(max(0.0, total_gb - available_gb), 2)
    snap = NodeMemorySnapshot(
        node="hippo",
        total_gb=total_gb,
        available_gb=available_gb,
        used_gb=used_gb,
        min_headroom_gb=4.0,
        within_budget=available_gb >= 4.0,
    )
    store.record_snapshot(snap)

    topo_env = build_topology_env(
        env={"OLLAMA_URL": "http://ollama:11434"},
        repo_root=DEFAULT_REPO_ROOT,
        in_container=False,
    )
    topo_ok = "127.0.0.1" in topo_env.get("OLLAMA_URL", "")

    pep610_url = "file:///" + "opt/local/editable/sandbox-init"
    raw_bom: dict[str, Any] = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "components": [
            {
                "name": "pydantic",
                "version": "2.9.2",
                "purl": "pkg:pypi/pydantic@2.9.2",
                "externalReferences": [{"type": "vcs", "url": pep610_url}],
            },
            {
                "name": "z3-solver",
                "version": "4.13.0",
                "purl": "pkg:pypi/z3-solver@4.13.0",
            },
        ],
    }
    sanitized_bom, removed_refs, remaining_refs = sanitize_cyclonedx_bom(raw_bom)
    fingerprints = verify_sanitized_bom(sanitized_bom)

    invariants: list[str] = []
    if (
        sat_verdict.status == "SAT"
        and sat_verdict.hippo_slack_gb == 1
        and sat_verdict.rhino_slack_gb == 9
    ):
        invariants.append("heterogeneous_24g_16g_ram_plan_sat")
    if unsat_verdict.status == "UNSAT" and any(
        "anti-affinity" in v for v in unsat_verdict.violations
    ):
        invariants.append("rhino_workload_antiaffinity_enforced")
    if snap.within_budget and store.count_snapshots() >= 1:
        invariants.append("node_memory_headroom_telemetry_persisted")
    if topo_ok:
        invariants.append("container_to_host_topology_endpoint_rewritten")
    if removed_refs == 1 and remaining_refs == 0 and len(fingerprints) == 2:
        invariants.append("cyclonedx_pep610_file_refs_sanitized")

    passed = len(invariants) == 5
    return UatScenarioResult(
        uat_id="UAT-1",
        title="Capacity Planning, Topology Resolution & SBOM Governance",
        product_guide_section="Section 3.1 (sandbox-init)",
        stakeholder_role="Platform Engineer & CISO Supply-Chain Auditor",
        target_repos=["sandbox-init"],
        trace_id=ctx.trace_id,
        passed=passed,
        invariants_verified=invariants,
        metrics={
            "hippo_slack_gb": sat_verdict.hippo_slack_gb,
            "rhino_slack_gb": sat_verdict.rhino_slack_gb,
            "antiaffinity_status": unsat_verdict.status,
            "parsed_total_gb": snap.total_gb,
            "parsed_available_gb": snap.available_gb,
            "removed_file_refs": removed_refs,
            "sbom_components": len(fingerprints),
        },
    )


async def _run_uat_2_compliance_and_underwriting(
    *,
    suite_id: str,
    projects_root: Path,
    scratch_dir: Path,
    deterministic_trace: bool,
) -> UatScenarioResult:
    ctx = build_root_trace_context(
        f"uat:{suite_id}:UAT-2",
        deterministic=deterministic_trace,
    )
    mfa_breach_payload: dict[str, Any] = {
        "ruleset_json": {
            "policy_name": "uat2_unverified_external_contractor",
            "rules": [
                {
                    "rule_id": "allow_contractor_without_mfa",
                    "priority": 10,
                    "effect": "ALLOW",
                    "conditions": [
                        {"field": "is_external", "op": "==", "value": True},
                        {"field": "mfa_verified", "op": "==", "value": False},
                        {"field": "amount", "op": "<=", "value": 10000},
                    ],
                }
            ],
        }
    }
    shadowed_payload: dict[str, Any] = {
        "ruleset_json": {
            "policy_name": "uat2_shadowed_underwriting_policy",
            "rules": [
                {
                    "rule_id": "allow_broad_internal",
                    "priority": 30,
                    "effect": "ALLOW",
                    "conditions": [
                        {"field": "is_external", "op": "==", "value": False},
                        {"field": "clearance_level", "op": ">=", "value": 2},
                    ],
                },
                {
                    "rule_id": "allow_narrow_shadowed",
                    "priority": 10,
                    "effect": "ALLOW",
                    "conditions": [
                        {"field": "is_external", "op": "==", "value": False},
                        {"field": "clearance_level", "op": ">=", "value": 4},
                        {"field": "amount", "op": "<=", "value": 5000},
                    ],
                },
            ],
        }
    }
    shadow_res = await _call_worker_tool(
        "abstract-ops",
        "audit_policy_ruleset",
        shadowed_payload,
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    repaired_payload: dict[str, Any] = {
        "ruleset_json": {
            "policy_name": "uat2_repaired_compliant_underwriting",
            "rules": [
                {
                    "rule_id": "allow_internal_mfa_tier",
                    "priority": 20,
                    "effect": "ALLOW",
                    "conditions": [
                        {"field": "is_external", "op": "==", "value": False},
                        {"field": "mfa_verified", "op": "==", "value": True},
                        {"field": "clearance_level", "op": ">=", "value": 3},
                        {"field": "amount", "op": "<=", "value": 50000},
                    ],
                },
                {
                    "rule_id": "allow_external_mfa_capped",
                    "priority": 15,
                    "effect": "ALLOW",
                    "conditions": [
                        {"field": "is_external", "op": "==", "value": True},
                        {"field": "mfa_verified", "op": "==", "value": True},
                        {"field": "clearance_level", "op": ">=", "value": 4},
                        {"field": "amount", "op": "<=", "value": 10000},
                    ],
                },
                {
                    "rule_id": "deny_above_50000_cap",
                    "priority": 30,
                    "effect": "DENY",
                    "conditions": [
                        {"field": "amount", "op": ">", "value": 50000},
                    ],
                },
            ],
        }
    }
    fixture_steps = 0
    mfa_res: dict[str, Any] = {}
    repaired_res: dict[str, Any] = {}
    for step, candidate in enumerate((mfa_breach_payload, repaired_payload), start=1):
        fixture_steps = step
        verdict = await _call_worker_tool(
            "abstract-ops",
            "audit_policy_ruleset",
            candidate,
            projects_root=projects_root,
            scratch_dir=scratch_dir,
            trace_id=ctx.trace_id,
            span_id=ctx.span_id,
        )
        if step == 1:
            mfa_res = verdict
        else:
            repaired_res = verdict
        if verdict.get("status") == "SAT":
            break

    cbom_sat_payload: dict[str, Any] = {
        "cbom_json": {
            "bomFormat": "CycloneDX",
            "specVersion": "1.6",
            "evaluation_date": "2026-12-13",
            "components": [
                {
                    "bom_ref": "uat2-hybrid-kem",
                    "name": "X25519MLKEM768",
                    "type": "cryptographic-asset",
                    "crypto_properties": {
                        "asset_type": "algorithm",
                        "algorithm_properties": {
                            "primitive": "kem",
                            "classical_security_level": 128,
                            "nist_quantum_security_level": 3,
                        },
                        "is_hybrid": True,
                        "hybrid_components": ["X25519", "ML-KEM-768"],
                    },
                },
                {
                    "bom_ref": "uat2-pqc-sig",
                    "name": "ML-DSA-65",
                    "type": "cryptographic-asset",
                    "crypto_properties": {
                        "asset_type": "algorithm",
                        "algorithm_properties": {
                            "primitive": "signature",
                            "nist_quantum_security_level": 3,
                        },
                    },
                },
            ],
        }
    }
    cbom_unsat_payload: dict[str, Any] = {
        "cbom_json": {
            "bomFormat": "CycloneDX",
            "specVersion": "1.6",
            "evaluation_date": "2026-12-13",
            "components": [
                {
                    "bom_ref": "uat2-rsa2048-spoof",
                    "name": "RSA-2048",
                    "type": "cryptographic-asset",
                    "crypto_properties": {
                        "asset_type": "algorithm",
                        "algorithm_properties": {
                            "primitive": "pke",
                            "classical_security_level": 112,
                            "nist_quantum_security_level": 5,
                        },
                        "deprecation_date": "2030-12-31",
                    },
                }
            ],
        }
    }
    cbom_sat_res = await _call_worker_tool(
        "abstract-ops",
        "abstract_verify_cbom_pqc_readiness",
        cbom_sat_payload,
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    cbom_unsat_res = await _call_worker_tool(
        "abstract-ops",
        "abstract_verify_cbom_pqc_readiness",
        cbom_unsat_payload,
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    invariants: list[str] = []
    if mfa_res.get("status") == "UNSAT" and len(mfa_res.get("violations", [])) >= 1:
        invariants.append("external_allow_without_mfa_blocked_unsat")
    if shadow_res.get("status") == "UNSAT" and len(shadow_res.get("violations", [])) >= 1:
        invariants.append("shadowed_redundant_rule_detected_cr002")
    if repaired_res.get("status") == "SAT" and fixture_steps == 2:
        invariants.append("static_two_step_policy_audit_fixture_sat")
    if (
        cbom_sat_res.get("status") == "SAT"
        and cbom_sat_res.get("readiness_pct") == 100.0
        and cbom_unsat_res.get("status") == "UNSAT"
        and len(cbom_unsat_res.get("violations", [])) >= 1
    ):
        invariants.append("pqc_cbom_readiness_v2_verified")

    passed = len(invariants) == 4
    return UatScenarioResult(
        uat_id="UAT-2",
        title="RBAC MFA, Subsumption, Policy Fixture & PQC CBOM Readiness",
        product_guide_section="Section 3.2 (abstract-ops)",
        stakeholder_role="Compliance Officer & FinTech Underwriting Manager",
        target_repos=["abstract-ops"],
        trace_id=ctx.trace_id,
        passed=passed,
        invariants_verified=invariants,
        metrics={
            "mfa_breach_status": mfa_res.get("status"),
            "shadowed_rule_status": shadow_res.get("status"),
            "repaired_policy_status": repaired_res.get("status"),
            "policy_audit_fixture_steps": fixture_steps,
            "repaired_rule_count": repaired_res.get("rule_count"),
            "cbom_pqc_sat_status": cbom_sat_res.get("status"),
            "cbom_pqc_unsat_status": cbom_unsat_res.get("status"),
            "cbom_pqc_readiness_pct": cbom_sat_res.get("readiness_pct"),
        },
    )


async def _run_uat_3_recruiting_and_rag(
    *,
    suite_id: str,
    projects_root: Path,
    scratch_dir: Path,
    deterministic_trace: bool,
) -> UatScenarioResult:
    ctx = build_root_trace_context(
        f"uat:{suite_id}:UAT-3",
        deterministic=deterministic_trace,
    )

    ssot_records: list[dict[str, Any]] = [
        {
            "record_id": "exp_infineon_2023",
            "company": "Infineon Technologies",
            "role": "Systems & Automation QA Engineer",
            "start_year": 2023,
            "end_year": 2024,
            "skills": ["Python", "Docker", "PyTest", "Z3"],
            "summary": ("Engineered post-merger test harnesses and schema validation pipelines."),
        }
    ]
    sneak_in_payload: dict[str, Any] = {
        "proposal_json": {
            "target_role": "Principal AI QA Architect",
            "claims": [
                {
                    "source_record_id": "exp_infineon_2023",
                    "company": "Infineon Technologies",
                    "start_year": 2023,
                    "end_year": 2024,
                    "claimed_skills": ["Python", "PyTest"],
                    "bullet_text": (
                        "Built Python, PyTest, and Kubernetes test harnesses "
                        "at Infineon Technologies from 2019 to 2024."
                    ),
                }
            ],
            "missing_required_skills": ["Kubernetes"],
        },
        "ssot_json": ssot_records,
    }
    sneak_res = await _call_worker_tool(
        "interview-ops",
        "audit_cv_proposal",
        sneak_in_payload,
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    forged_ssot_payload: dict[str, Any] = {
        "proposal_json": {
            "target_role": "Principal AI QA Architect",
            "claims": [
                {
                    "source_record_id": "exp_unknown_9999",
                    "company": "Infineon Technologies",
                    "start_year": 2023,
                    "end_year": 2024,
                    "claimed_skills": ["Python"],
                    "bullet_text": "Built Python harnesses at Infineon (2023-2024).",
                }
            ],
            "missing_required_skills": [],
        },
        "ssot_json": ssot_records,
    }
    forged_ssot_res = await _call_worker_tool(
        "interview-ops",
        "audit_cv_proposal",
        forged_ssot_payload,
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    grounded_payload: dict[str, Any] = {
        "proposal_json": {
            "target_role": "Principal AI QA Architect",
            "claims": [
                {
                    "source_record_id": "exp_infineon_2023",
                    "company": "Infineon Technologies",
                    "start_year": 2023,
                    "end_year": 2024,
                    "claimed_skills": ["Python", "PyTest", "Z3"],
                    "bullet_text": (
                        "Built Python, PyTest, and Z3 verification harnesses "
                        "at Infineon Technologies (2023-2024)."
                    ),
                }
            ],
            "missing_required_skills": ["Kubernetes"],
        },
        "ssot_json": ssot_records,
    }
    grounded_res = await _call_worker_tool(
        "interview-ops",
        "audit_cv_proposal",
        grounded_payload,
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    invariants: list[str] = []
    if sneak_res.get("status") == "UNSAT" and len(sneak_res.get("violations", [])) >= 2:
        invariants.append("freetext_skill_and_year_sneak_in_blocked_cr003")
    if forged_ssot_res.get("status") == "UNSAT" and len(forged_ssot_res.get("violations", [])) >= 1:
        invariants.append("forged_ssot_record_id_blocked_unsat")
    if grounded_res.get("status") == "SAT":
        invariants.append("grounded_cv_claims_and_skill_gap_quarantine_sat")

    passed = len(invariants) == 3
    return UatScenarioResult(
        uat_id="UAT-3",
        title="SSOT Referential Grounding & Zero-Hallucination Proposal Audit",
        product_guide_section="Section 3.3 (interview-ops)",
        stakeholder_role="Technical Recruiter & Consulting Proposal Lead",
        target_repos=["interview-ops"],
        trace_id=ctx.trace_id,
        passed=passed,
        invariants_verified=invariants,
        metrics={
            "sneak_in_status": sneak_res.get("status"),
            "sneak_in_violation_count": len(sneak_res.get("violations", [])),
            "forged_ssot_status": forged_ssot_res.get("status"),
            "grounded_status": grounded_res.get("status"),
            "missing_required_skills": ["Kubernetes"],
        },
    )


async def _run_uat_4_hospitality_and_ledger(
    *,
    suite_id: str,
    projects_root: Path,
    scratch_dir: Path,
    deterministic_trace: bool,
) -> UatScenarioResult:
    ctx = build_root_trace_context(
        f"uat:{suite_id}:UAT-4",
        deterministic=deterministic_trace,
    )
    unsat_checkin_payload: dict[str, Any] = {
        "event_json": {
            "event_id": "evt_uat4_unsat_dirty_overlap",
            "guest_name": "Klaus Weber",
            "bed_id": "BED-A1",
            "check_in_day": 12,
            "check_out_day": 16,
            "room_status": "DIRTY",
            "ledger_legs": [
                {
                    "account": "CASH_REGISTER",
                    "amount_cents": 6000,
                    "memo": "Cash split leg",
                },
                {
                    "account": "BANK_TRANSFER",
                    "amount_cents": 6000,
                    "memo": "Transfer split leg",
                },
                {
                    "account": "ACCOMMODATION_REVENUE",
                    "amount_cents": -9000,
                    "memo": "Unbalanced revenue leg",
                },
            ],
        }
    }
    unsat_res = await _call_worker_tool(
        "hostel-ops",
        "audit_hostel_checkin",
        unsat_checkin_payload,
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    clean_res = await _call_worker_tool(
        "hostel-ops",
        "mark_bed_cleaned",
        {"bed_id": "BED-A1"},
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    sat_checkin_payload: dict[str, Any] = {
        "event_json": {
            "event_id": "evt_uat4_sat_balanced",
            "guest_name": "Anna Schmidt",
            "bed_id": "BED-A1",
            "check_in_day": 15,
            "check_out_day": 18,
            "room_status": "CLEAN",
            "ledger_legs": [
                {
                    "account": "CASH_REGISTER",
                    "amount_cents": 6000,
                    "memo": "Cash split payment",
                },
                {
                    "account": "BANK_TRANSFER",
                    "amount_cents": 6000,
                    "memo": "Card/bank split payment",
                },
                {
                    "account": "ACCOMMODATION_REVENUE",
                    "amount_cents": -12000,
                    "memo": "3 nights balanced accommodation revenue",
                },
            ],
        }
    }
    sat_res = await _call_worker_tool(
        "hostel-ops",
        "audit_hostel_checkin",
        sat_checkin_payload,
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    invariants: list[str] = []
    if unsat_res.get("status") == "UNSAT" and len(unsat_res.get("violations", [])) >= 3:
        invariants.append("dirty_overlapping_unbalanced_checkin_rejected")
    if clean_res.get("clean_state") == "CLEAN":
        invariants.append("housekeeping_dirty_to_clean_turnaround_verified")
    if sat_res.get("status") == "SAT" and sat_res.get("total_volume_cents") == 12000:
        invariants.append("triple_entry_zero_sum_disjoint_stay_approved")

    passed = len(invariants) == 3
    return UatScenarioResult(
        uat_id="UAT-4",
        title="Hospitality Anti-Overbooking, Housekeeping & Triple-Entry Ledger",
        product_guide_section="Section 3.4 (hostel-ops)",
        stakeholder_role="Hospitality Operations Manager & Financial Controller",
        target_repos=["hostel-ops"],
        trace_id=ctx.trace_id,
        passed=passed,
        invariants_verified=invariants,
        metrics={
            "unsat_violation_count": len(unsat_res.get("violations", [])),
            "clean_state": clean_res.get("clean_state"),
            "sat_status": sat_res.get("status"),
            "total_volume_cents": sat_res.get("total_volume_cents"),
        },
    )


async def _run_uat_5_unified_enterprise_workflow(
    *,
    suite_id: str,
    projects_root: Path,
    scratch_dir: Path,
    audit_db_path: Path,
    deterministic_trace: bool,
) -> UatScenarioResult:
    ctx = build_root_trace_context(
        f"uat:{suite_id}:UAT-5",
        deterministic=deterministic_trace,
    )
    chain_report = await run_supervisor_chain(
        scenario="sat",
        projects_root=projects_root,
        scratch_dir=scratch_dir / "uat5_chain",
        short_circuit=True,
        live=False,
        trace_id=ctx.trace_id,
        deterministic_trace=deterministic_trace,
        audit_db_path=audit_db_path,
    )
    golden_report = await replay_and_verify_golden_trace(
        projects_root=projects_root,
        scratch_dir=scratch_dir / "uat5_golden",
    )

    invariants: list[str] = []
    if (
        chain_report.overall_status == "SAT"
        and chain_report.completed_hops == 6
        and not chain_report.short_circuited
    ):
        invariants.append("six_hop_fastmcp_stdio_supervisor_chain_sat")
    if chain_report.total_tools_discovered == 28 and chain_report.disjoint_tool_namespace:
        invariants.append("twenty_eight_tool_fastmcp_namespace_disjoint")
    if all(
        h.trace_id == chain_report.trace_id and h.parent_span_id == chain_report.root_span_id
        for h in chain_report.hops
    ):
        invariants.append("w3c_openinference_trace_id_correlated_6_hops")
    if golden_report.passed and golden_report.scenarios_verified == 7:
        invariants.append("seven_scenario_golden_trace_replay_verified")

    passed = len(invariants) == 4
    return UatScenarioResult(
        uat_id="UAT-5",
        title="Unified 6-Hop Enterprise Supervisor & Golden Trace Replay",
        product_guide_section="Section 4 (Unified Multi-Agent Supervisor)",
        stakeholder_role="Enterprise Multi-Agent Operator & QA Architect",
        target_repos=[
            "sandbox-init",
            "abstract-ops",
            "interview-ops",
            "hostel-ops",
            "logistics-ops",
            "telemetry-ops",
        ],
        trace_id=chain_report.trace_id,
        passed=passed,
        invariants_verified=invariants,
        metrics={
            "overall_status": chain_report.overall_status,
            "completed_hops": chain_report.completed_hops,
            "total_tools_discovered": chain_report.total_tools_discovered,
            "disjoint_tool_namespace": chain_report.disjoint_tool_namespace,
            "golden_scenarios_verified": golden_report.scenarios_verified,
            "golden_mismatches": len(golden_report.mismatches),
        },
    )


async def _run_uat_6_logistics_and_sbom(
    *,
    suite_id: str,
    projects_root: Path,
    scratch_dir: Path,
    deterministic_trace: bool,
) -> UatScenarioResult:
    ctx = build_root_trace_context(
        f"uat:{suite_id}:UAT-6",
        deterministic=deterministic_trace,
    )
    dry_bin = {
        "bin_id": "BIN-DRY-A1",
        "aisle": 1,
        "bay": 1,
        "temp_zone": "dry",
        "max_weight_kg": 100.0,
        "max_volume_cm3": 500000.0,
        "allow_fragile": True,
    }
    unsat_slot_res = await _call_worker_tool(
        "logistics-ops",
        "verify_slotting",
        {
            "order_id": "ORD-UAT6-UNSAT",
            "skus": [
                {
                    "sku_id": "SKU-DAIRY-01",
                    "name": "Chilled Dairy Pack",
                    "temp_zone": "chilled",
                    "cargo_class": "food",
                    "unit_weight_kg": 1.0,
                    "unit_volume_cm3": 1500.0,
                    "fragile": False,
                }
            ],
            "bins": [dry_bin],
            "proposal": {
                "assignments": [
                    {
                        "sku_id": "SKU-DAIRY-01",
                        "bin_id": "BIN-DRY-A1",
                        "quantity": 2,
                    }
                ],
                "rationale": "Unsafe chilled placement in dry bin",
            },
            "quantities": {"SKU-DAIRY-01": 2},
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    unsat_customs_res = await _call_worker_tool(
        "logistics-ops",
        "classify_customs",
        {
            "order_id": "ORD-UAT6-CUS",
            "products": [
                {
                    "line_id": "CUS-BAD-01",
                    "sku_id": "SKU-TSHIRT-01",
                    "raw_description": (
                        "Knitted cotton jersey T-shirt 60% cotton 20% wool"
                    ),
                    "origin_country": "CZ",
                    "destination_country": "DE",
                    "quantity": 2,
                    "unit_value": {"amount": "25.00", "currency": "EUR"},
                    "net_weight_kg": "0.40",
                    "attributes": {"fiber_composition": "cotton:60,wool:20"},
                }
            ],
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    sat_slot_res = await _call_worker_tool(
        "logistics-ops",
        "verify_slotting",
        {
            "order_id": "ORD-UAT6-SAT",
            "skus": [
                {
                    "sku_id": "SKU-TSHIRT-01",
                    "name": "Knitted Cotton T-Shirt",
                    "temp_zone": "dry",
                    "cargo_class": "general",
                    "unit_weight_kg": 0.4,
                    "unit_volume_cm3": 1200.0,
                    "fragile": False,
                }
            ],
            "bins": [dry_bin],
            "proposal": {
                "assignments": [
                    {
                        "sku_id": "SKU-TSHIRT-01",
                        "bin_id": "BIN-DRY-A1",
                        "quantity": 2,
                    }
                ],
                "rationale": "Compliant dry apparel bin assignment",
            },
            "quantities": {"SKU-TSHIRT-01": 2},
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    route_res = await _call_worker_tool(
        "logistics-ops",
        "plan_delivery_route",
        {
            "request": {
                "order_id": "ORD-UAT6-ROUTE",
                "origin_hub": "HUB-PRG",
                "destination_country": "DE",
                "parcel_weight_kg": 0.8,
                "requires_cod": True,
                "is_return": False,
                "max_budget_eur": "25.00",
                "max_sla_hours": 24,
            }
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    rhino_plan = ClusterPlanProposal(
        hippo=NodeAllocation(llm_ram_gb=15, db_ram_gb=4, reserve_gb=4),
        rhino=NodeAllocation(llm_ram_gb=0, db_ram_gb=5, reserve_gb=3),
    )
    rhino_verdict = verify_cluster_plan(rhino_plan)

    pep610_url = "file:///" + "opt/local/editable/logistics-ops"
    raw_bom: dict[str, Any] = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "components": [
            {
                "name": "logistics-ops",
                "version": "1.0.0",
                "purl": "pkg:pypi/logistics-ops@2.0.0",
                "externalReferences": [{"type": "vcs", "url": pep610_url}],
            },
            {
                "name": "pydantic",
                "version": "2.9.2",
                "purl": "pkg:pypi/pydantic@2.9.2",
            },
            {
                "name": "z3-solver",
                "version": "4.13.0",
                "purl": "pkg:pypi/z3-solver@4.13.0",
            },
        ],
    }
    sanitized_bom, removed_refs, remaining_refs = sanitize_cyclonedx_bom(raw_bom)
    fingerprints = verify_sanitized_bom(sanitized_bom)

    invariants: list[str] = []
    if (
        unsat_slot_res.get("verdict") == "UNSAT"
        and len(unsat_slot_res.get("unsat_core", [])) >= 1
    ):
        invariants.append("unsafe_warehouse_slotting_blocked_unsat")
    if (
        unsat_customs_res.get("verdict") == "UNSAT"
        and any(
            "TEXTILE_COMPOSITION_NOT_100" in str(lbl)
            for lbl in unsat_customs_res.get("unsat_core", [])
        )
    ):
        invariants.append("noncompliant_customs_declaration_blocked_unsat")
    if sat_slot_res.get("verdict") == "SAT":
        invariants.append("valid_warehouse_slotting_approved_sat")
    if (
        route_res.get("verdict") == "SAT"
        and isinstance(route_res.get("selected_pudo_id"), str)
        and bool(route_res.get("selected_pudo_id"))
    ):
        invariants.append("compliant_multicarrier_pudo_route_sat")
    if (
        rhino_verdict.status == "SAT"
        and rhino_verdict.rhino_slack_gb == 8
        and removed_refs == 1
        and remaining_refs == 0
        and len(fingerprints) == 3
    ):
        invariants.append("logistics_rhino_capacity_and_sbom_verified")

    passed = len(invariants) == 5
    return UatScenarioResult(
        uat_id="UAT-6",
        title="Logistics Slotting, Customs, PUDO Routing & SBOM Verification",
        product_guide_section="Section 3.5 (logistics-ops)",
        stakeholder_role="Supply-Chain Operations Director & Customs Compliance Lead",
        target_repos=["logistics-ops"],
        trace_id=ctx.trace_id,
        passed=passed,
        invariants_verified=invariants,
        metrics={
            "unsat_slotting_verdict": unsat_slot_res.get("verdict"),
            "unsat_customs_verdict": unsat_customs_res.get("verdict"),
            "sat_slotting_verdict": sat_slot_res.get("verdict"),
            "route_verdict": route_res.get("verdict"),
            "selected_pudo_id": route_res.get("selected_pudo_id"),
            "rhino_slack_gb": rhino_verdict.rhino_slack_gb,
            "removed_file_refs": removed_refs,
        },
    )


async def _run_uat_7_telemetry_cold_chain(
    *,
    suite_id: str,
    projects_root: Path,
    scratch_dir: Path,
    deterministic_trace: bool,
) -> UatScenarioResult:
    ctx = build_root_trace_context(
        f"uat:{suite_id}:UAT-7",
        deterministic=deterministic_trace,
    )
    topo_res = await _call_worker_tool(
        "telemetry-ops",
        "telemetry_get_cell_topology",
        {},
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    sat_res = await _call_worker_tool(
        "telemetry-ops",
        "telemetry_verify_cell_state",
        {
            "zone": "CHILLED",
            "temperature_c": 2.0,
            "belt_speed_mps": 1.0,
            "sensor_healthy": True,
            "excursion_duration_s": 0.0,
            "elapsed_since_last_gate_ms": 250,
            "heartbeat_age_ms": 50,
            "clock_skew_ms": 0,
            "diverter_jammed": False,
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    thermal_res = await _call_worker_tool(
        "telemetry-ops",
        "telemetry_verify_cell_state",
        {
            "zone": "CHILLED",
            "temperature_c": 7.5,
            "belt_speed_mps": 1.0,
            "sensor_healthy": True,
            "excursion_duration_s": 150.0,
            "elapsed_since_last_gate_ms": 250,
            "heartbeat_age_ms": 50,
            "clock_skew_ms": 0,
            "diverter_jammed": False,
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    interlock_res = await _call_worker_tool(
        "telemetry-ops",
        "telemetry_verify_cell_state",
        {
            "zone": "FROZEN",
            "temperature_c": -20.0,
            "belt_speed_mps": 1.0,
            "sensor_healthy": True,
            "excursion_duration_s": 0.0,
            "elapsed_since_last_gate_ms": 80,
            "heartbeat_age_ms": 50,
            "clock_skew_ms": 0,
            "diverter_jammed": True,
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    bitemp_res = await _call_worker_tool(
        "telemetry-ops",
        "telemetry_query_bitemporal_state",
        {
            "entity_id": "tote-001",
            "attribute": "zone",
            "valid_ts_ms": 2000,
            "tx_ts_ms": 150,
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    chaos_a = await _call_worker_tool(
        "telemetry-ops",
        "telemetry_run_chaos_simulation",
        {"seed": 42, "steps": 10, "fault_rate": 0.5},
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    chaos_b = await _call_worker_tool(
        "telemetry-ops",
        "telemetry_run_chaos_simulation",
        {"seed": 42, "steps": 10, "fault_rate": 0.5},
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    gate_occ_sat = await _call_worker_tool(
        "telemetry-ops",
        "telemetry_verify_gate_occupancy",
        {
            "gate_occupancies": [
                {
                    "gate_id": 1,
                    "tote_id": "tote-uat7-a",
                    "valid_from_ms": 1_000,
                    "valid_to_ms": 1_200,
                },
                {
                    "gate_id": 1,
                    "tote_id": "tote-uat7-b",
                    "valid_from_ms": 1_200,
                    "valid_to_ms": 1_400,
                },
            ],
            "command_dispatches": [
                {"command_id": "cmd-uat7-1", "gate_id": 1, "issued_ts_ms": 1_000},
            ],
            "actuator_acks": [
                {
                    "command_id": "cmd-uat7-1",
                    "gate_id": 1,
                    "accepted": True,
                    "ack_ts_ms": 1_100,
                },
            ],
            "traceparent": ctx.traceparent,
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    gate_occ_unsat = await _call_worker_tool(
        "telemetry-ops",
        "telemetry_verify_gate_occupancy",
        {
            "gate_occupancies": [
                {
                    "gate_id": 1,
                    "tote_id": "tote-uat7-a",
                    "valid_from_ms": 1_000,
                    "valid_to_ms": 1_500,
                },
                {
                    "gate_id": 1,
                    "tote_id": "tote-uat7-b",
                    "valid_from_ms": 1_400,
                    "valid_to_ms": 1_800,
                },
            ],
            "traceparent": ctx.traceparent,
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    late_ack_res = await _call_worker_tool(
        "telemetry-ops",
        "telemetry_verify_gate_occupancy",
        {
            "gate_occupancies": [
                {
                    "gate_id": 1,
                    "tote_id": "tote-uat7-c",
                    "valid_from_ms": 1_000,
                    "valid_to_ms": 1_200,
                },
            ],
            "command_dispatches": [
                {"command_id": "cmd-uat7-late", "gate_id": 1, "issued_ts_ms": 1_000},
            ],
            "actuator_acks": [
                {
                    "command_id": "cmd-uat7-late",
                    "gate_id": 1,
                    "accepted": True,
                    "ack_ts_ms": 1_500,
                },
            ],
            "traceparent": ctx.traceparent,
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    gates = topo_res.get("gates", [])
    has_q_gate = isinstance(gates, list) and any(
        isinstance(g, dict) and g.get("gate_id") == 3 and g.get("is_quarantine_gate")
        for g in gates
    )
    trace_a = chaos_a.get("trace", [])
    zero_false_sat = isinstance(trace_a, list) and len(trace_a) == 10 and all(
        (step.get("sat") is False)
        for step in trace_a
        if isinstance(step, dict) and step.get("injected_fault") != "NONE"
    )

    invariants: list[str] = []
    if (
        topo_res.get("cell_id") == "cell-munich-cold-01"
        and topo_res.get("interlock_deadtime_ms") == 150
        and topo_res.get("max_clock_skew_ms") == 500
        and isinstance(gates, list)
        and len(gates) == 3
        and has_q_gate
    ):
        invariants.append("cell_topology_envelope_verified")
    if (
        sat_res.get("sat") is True
        and sat_res.get("recommended_action") == "ROUTE_NORMAL"
        and sat_res.get("unsat_core") == []
    ):
        invariants.append("nominal_chilled_tote_routed_sat")
    if (
        thermal_res.get("sat") is False
        and thermal_res.get("recommended_action") == "QUARANTINE_DIVERT"
        and "inv_thermal_excursion_budget" in thermal_res.get("unsat_core", [])
    ):
        invariants.append("thermal_excursion_quarantine_divert_unsat")
    if (
        interlock_res.get("sat") is False
        and interlock_res.get("recommended_action") == "EMERGENCY_HALT"
        and "inv_gate_interlock_deadtime" in interlock_res.get("unsat_core", [])
    ):
        invariants.append("interlock_fail_closed_emergency_halt_unsat")
    if (
        bitemp_res.get("found") is True
        and bitemp_res.get("value_json") == '"CHILLED"'
        and len(bitemp_res.get("intervals", [])) >= 1
    ):
        invariants.append("bitemporal_as_of_ledger_query_verified")
    if zero_false_sat and chaos_a == chaos_b:
        invariants.append("seeded_chaos_determinism_and_zero_false_sat")
    if (
        gate_occ_sat.get("sat") is True
        and gate_occ_sat.get("recommended_action") == "ROUTE_NORMAL"
        and gate_occ_unsat.get("sat") is False
        and gate_occ_unsat.get("recommended_action") == "EMERGENCY_HALT"
        and "inv_gate_occupancy_exclusivity" in gate_occ_unsat.get("unsat_core", [])
        and late_ack_res.get("sat") is False
        and late_ack_res.get("fsm_state") == "TIMEOUT_HALT"
        and late_ack_res.get("recommended_action") == "EMERGENCY_HALT"
    ):
        invariants.append("gate_occupancy_inv05_and_fsm_verified")

    passed = len(invariants) == 7
    return UatScenarioResult(
        uat_id="UAT-7",
        title="AIoT Cold-Chain Sorter Cell Z3 Safety, Bitemporal & Chaos Verification",
        product_guide_section="Section 3.6 (telemetry-ops)",
        stakeholder_role="Industrial AIoT Engineer & Warehouse Automation Lead",
        target_repos=["telemetry-ops"],
        trace_id=ctx.trace_id,
        passed=passed,
        invariants_verified=invariants,
        metrics={
            "cell_id": topo_res.get("cell_id"),
            "sat_action": sat_res.get("recommended_action"),
            "thermal_action": thermal_res.get("recommended_action"),
            "interlock_action": interlock_res.get("recommended_action"),
            "bitemporal_value_json": bitemp_res.get("value_json"),
            "chaos_steps": len(trace_a) if isinstance(trace_a, list) else 0,
            "chaos_deterministic": chaos_a == chaos_b,
            "gate_occupancy_sat_action": gate_occ_sat.get("recommended_action"),
            "gate_occupancy_unsat_action": gate_occ_unsat.get("recommended_action"),
            "gate_occupancy_unsat_core": list(gate_occ_unsat.get("unsat_core", [])),
            "late_ack_fsm_state": late_ack_res.get("fsm_state"),
            "late_ack_action": late_ack_res.get("recommended_action"),
        },
    )




async def _run_uat_8_logistics_multidomain_v2(
    *,
    suite_id: str,
    projects_root: Path,
    scratch_dir: Path,
    deterministic_trace: bool,
) -> UatScenarioResult:
    ctx = build_root_trace_context(
        f"uat:{suite_id}:UAT-8",
        deterministic=deterministic_trace,
    )
    wh_sat = await _call_worker_tool(
        "logistics-ops",
        "logistics_verify_warehouse_flow",
        {
            "flow": {
                "facility_id": "FAC-UAT-01",
                "bins": [
                    {
                        "bin_id": "BIN-C1",
                        "zone_temp_mc": 4000,
                        "bounds": {"max_mass_mg": 500000000, "max_vol_ml": 1000000},
                    }
                ],
                "lots": [
                    {
                        "lot_id": "LOT-1",
                        "sku_id": "SKU-1",
                        "bin_id": "BIN-C1",
                        "available_qty": 10,
                        "unit_mass_mg": 1000000,
                        "unit_vol_ml": 1000,
                        "expiry_ts": 1797000000,
                        "dwell_sec": 600,
                        "cold_band": {
                            "zone": "chilled",
                            "min_temp_mc": 2000,
                            "max_temp_mc": 6000,
                            "max_dwell_sec": 7200,
                        },
                    }
                ],
                "picks": [
                    {
                        "pick_id": "PICK-1",
                        "lot_id": "LOT-1",
                        "sku_id": "SKU-1",
                        "pick_qty": 2,
                    }
                ],
            }
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    exp_sat = await _call_worker_tool(
        "logistics-ops",
        "logistics_verify_expedition_manifest",
        {
            "manifest": {
                "route_id": "RTE-UAT-01",
                "depart_ts": 1797100000,
                "cutoff_ts": 1797103600,
                "vehicle": {
                    "vehicle_id": "VAN-UAT-01",
                    "max_payload_mg": 1200000000,
                    "max_front_axle_mg": 600000000,
                    "max_rear_axle_mg": 800000000,
                    "compartment_count": 2,
                },
                "stops": [
                    {
                        "stop_id": "S-1",
                        "sequence": 1,
                        "eta_ts": 1797105000,
                        "window_start_ts": 1797104000,
                        "window_end_ts": 1797108000,
                        "delivered_units": 1,
                        "pickup_units": 0,
                    }
                ],
                "units": [
                    {
                        "sscc": "340123450000000017",
                        "compartment_index": 0,
                        "axle_position": "front",
                        "gross_mass_mg": 200000000,
                        "temp_zone": "chilled",
                        "adr_class": "NONE",
                        "is_food_grade": True,
                    }
                ],
                "terminal_units": 0,
            }
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    scm_sat = await _call_worker_tool(
        "logistics-ops",
        "logistics_verify_scm_plan",
        {
            "plan": {
                "plan_id": "PLAN-UAT-01",
                "echelons": [
                    {
                        "echelon_id": "HUB-1",
                        "sku_id": "SKU-1",
                        "on_hand_units": 80,
                        "in_transit_units": 40,
                        "backorder_units": 10,
                        "safety_stock_units": 120,
                        "reorder_point_units": 130,
                        "max_stock_units": 300,
                        "forecast_demand_units": 90,
                        "bullwhip_damping_cap_units": 30,
                        "min_supplier_otif_bps": 9500,
                    }
                ],
                "suppliers": [
                    {
                        "supplier_id": "SUP-1",
                        "otif_bps": 9850,
                        "lead_time_hours": 12,
                        "max_sla_lead_time_hours": 24,
                    }
                ],
                "orders": [
                    {
                        "order_id": "PO-UAT-1",
                        "echelon_id": "HUB-1",
                        "sku_id": "SKU-1",
                        "supplier_id": "SUP-1",
                        "order_qty_units": 100,
                    }
                ],
            }
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )
    scm_unsat = await _call_worker_tool(
        "logistics-ops",
        "logistics_verify_scm_plan",
        {
            "plan": {
                "plan_id": "PLAN-UAT-BAD",
                "echelons": [
                    {
                        "echelon_id": "HUB-1",
                        "sku_id": "SKU-1",
                        "on_hand_units": 80,
                        "in_transit_units": 40,
                        "backorder_units": 10,
                        "safety_stock_units": 120,
                        "reorder_point_units": 130,
                        "max_stock_units": 500,
                        "forecast_demand_units": 90,
                        "bullwhip_damping_cap_units": 10,
                        "min_supplier_otif_bps": 9500,
                    }
                ],
                "suppliers": [
                    {
                        "supplier_id": "SUP-1",
                        "otif_bps": 9850,
                        "lead_time_hours": 12,
                        "max_sla_lead_time_hours": 24,
                    }
                ],
                "orders": [
                    {
                        "order_id": "PO-UAT-BAD",
                        "echelon_id": "HUB-1",
                        "sku_id": "SKU-1",
                        "supplier_id": "SUP-1",
                        "order_qty_units": 200,
                    }
                ],
            }
        },
        projects_root=projects_root,
        scratch_dir=scratch_dir,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
    )

    invariants: list[str] = []
    if wh_sat.get("passed") is True and wh_sat.get("verdict") == "SAT":
        invariants.append("warehouse_domain_fefo_and_cold_band_verified")
    if exp_sat.get("passed") is True and exp_sat.get("verdict") == "SAT":
        invariants.append("expedition_domain_axle_and_sscc_verified")
    if (
        scm_sat.get("passed") is True
        and scm_unsat.get("passed") is False
        and any("LOG-SCM-02:BULLWHIP_CAP" in c for c in scm_unsat.get("unsat_core", []))
    ):
        invariants.append("scm_domain_safety_stock_and_bullwhip_gate_verified")

    passed = len(invariants) == 3
    return UatScenarioResult(
        uat_id="UAT-8",
        title="Multi-Domain Logistics v2.0.0 (Warehouse, Expedition & SCM) Z3 Verification",
        product_guide_section="Section 3.5 (logistics-ops)",
        stakeholder_role="Supply-Chain Architect & Warehouse/Expedition Operations Lead",
        target_repos=["logistics-ops"],
        trace_id=ctx.trace_id,
        passed=passed,
        invariants_verified=invariants,
        metrics={
            "warehouse_verdict": wh_sat.get("verdict"),
            "expedition_verdict": exp_sat.get("verdict"),
            "scm_sat_verdict": scm_sat.get("verdict"),
            "scm_unsat_verdict": scm_unsat.get("verdict"),
        },
    )


def verify_product_guide_traceability(
    product_guide_path: Path,
    results: Sequence[UatScenarioResult],
) -> bool:
    """Verify docs/PRODUCT_GUIDE.md exists and contains all UAT sections/tools."""
    if not results or not product_guide_path.is_file():
        return False
    text = product_guide_path.read_text(encoding="utf-8")
    for heading in REQUIRED_GUIDE_SECTIONS:
        if heading not in text:
            return False
    for tool_name in REQUIRED_GUIDE_TOOLS:
        if tool_name not in text:
            return False
    return True


async def run_business_uat_suite(
    *,
    scenario: UatScenarioId | Literal["all"] = "all",
    suite_id: str = "cr031_business_uat_v1",
    projects_root: Path | None = None,
    scratch_dir: Path | None = None,
    audit_db_path: Path | str | None = None,
    deterministic_trace: bool = True,
    require_product_guide: bool = False,
) -> BusinessUatReport:
    """Execute End-to-End Business UAT workflows UAT-1..UAT-7 and log to DuckDB."""
    resolved_projects = (
        DEFAULT_REPO_ROOT.parent if projects_root is None else projects_root
    ).resolve()
    guide_path = resolved_projects / "spanskikh" / "docs" / "PRODUCT_GUIDE.md"
    rel_guide = "spanskikh/docs/PRODUCT_GUIDE.md"

    selected: tuple[UatScenarioId, ...] = ALL_UAT_SCENARIOS if scenario == "all" else (scenario,)

    with tempfile.TemporaryDirectory(prefix="cr031_uat_") as temp_dir:
        work_dir = Path(temp_dir) if scratch_dir is None else scratch_dir
        work_dir.mkdir(parents=True, exist_ok=True)
        db_target = (
            work_dir / "business_uat.duckdb" if audit_db_path is None else Path(audit_db_path)
        )

        store = AuditStore(db_target)
        results: list[UatScenarioResult] = []
        try:
            for uat_id in selected:
                if uat_id == "UAT-1":
                    res = await _run_uat_1_capacity_and_sbom(
                        suite_id=suite_id,
                        projects_root=resolved_projects,
                        scratch_dir=work_dir,
                        store=store,
                        deterministic_trace=deterministic_trace,
                    )
                elif uat_id == "UAT-2":
                    res = await _run_uat_2_compliance_and_underwriting(
                        suite_id=suite_id,
                        projects_root=resolved_projects,
                        scratch_dir=work_dir,
                        deterministic_trace=deterministic_trace,
                    )
                elif uat_id == "UAT-3":
                    res = await _run_uat_3_recruiting_and_rag(
                        suite_id=suite_id,
                        projects_root=resolved_projects,
                        scratch_dir=work_dir,
                        deterministic_trace=deterministic_trace,
                    )
                elif uat_id == "UAT-4":
                    res = await _run_uat_4_hospitality_and_ledger(
                        suite_id=suite_id,
                        projects_root=resolved_projects,
                        scratch_dir=work_dir,
                        deterministic_trace=deterministic_trace,
                    )
                elif uat_id == "UAT-5":
                    store.close()
                    res = await _run_uat_5_unified_enterprise_workflow(
                        suite_id=suite_id,
                        projects_root=resolved_projects,
                        scratch_dir=work_dir,
                        audit_db_path=db_target,
                        deterministic_trace=deterministic_trace,
                    )
                    store = AuditStore(db_target)
                elif uat_id == "UAT-6":
                    res = await _run_uat_6_logistics_and_sbom(
                        suite_id=suite_id,
                        projects_root=resolved_projects,
                        scratch_dir=work_dir,
                        deterministic_trace=deterministic_trace,
                    )
                elif uat_id == "UAT-7":
                    res = await _run_uat_7_telemetry_cold_chain(
                        suite_id=suite_id,
                        projects_root=resolved_projects,
                        scratch_dir=work_dir,
                        deterministic_trace=deterministic_trace,
                    )
                else:
                    res = await _run_uat_8_logistics_multidomain_v2(
                        suite_id=suite_id,
                        projects_root=resolved_projects,
                        scratch_dir=work_dir,
                        deterministic_trace=deterministic_trace,
                    )

                store.record_business_uat(
                    suite_id=suite_id,
                    uat_id=res.uat_id,
                    product_guide_section=res.product_guide_section,
                    stakeholder_role=res.stakeholder_role,
                    trace_id=res.trace_id,
                    passed=res.passed,
                    invariant_count=len(res.invariants_verified),
                )
                results.append(res)
        finally:
            store.close()

    guide_ok = verify_product_guide_traceability(guide_path, results)
    if not guide_path.is_file():
        guide_status: ProductGuideStatus = "skipped_missing"
        guide_gate_ok = not require_product_guide
    else:
        guide_status = "verified" if guide_ok else "failed"
        guide_gate_ok = guide_ok

    passed_cnt = sum(1 for r in results if r.passed)
    failed_cnt = len(results) - passed_cnt
    overall_passed = len(results) > 0 and failed_cnt == 0 and guide_gate_ok

    return BusinessUatReport(
        suite_id=suite_id,
        passed=overall_passed,
        total_scenarios=len(results),
        passed_scenarios=passed_cnt,
        failed_scenarios=failed_cnt,
        product_guide_path=rel_guide,
        product_guide_verified=guide_ok,
        product_guide_status=guide_status,
        scenarios=results,
    )


def _format_summary_lines(report: BusinessUatReport) -> list[str]:
    header = (
        f"[business-uat] suite={report.suite_id} passed={report.passed} "
        f"scenarios={report.passed_scenarios}/{report.total_scenarios} "
        f"product_guide_verified={report.product_guide_verified} "
        f"product_guide_status={report.product_guide_status}"
    )
    lines = [header]
    for sc in report.scenarios:
        lines.append(
            f"  [{sc.uat_id}] passed={sc.passed} "
            f"section={sc.product_guide_section!r} "
            f"invariants={len(sc.invariants_verified)} "
            f"trace_id={sc.trace_id}"
        )
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the End-to-End Business UAT Suite (CR-031)."""
    parser = argparse.ArgumentParser(
        description="Run End-to-End Business UAT workflows UAT-1..UAT-7."
    )
    parser.add_argument(
        "--scenario",
        choices=("all", *ALL_UAT_SCENARIOS),
        default="all",
        help="UAT scenario to execute (default: all).",
    )
    parser.add_argument(
        "--suite-id",
        type=str,
        default="cr031_business_uat_v1",
        help="Suite identifier persisted in DuckDB business_uat_runs.",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="Optional DuckDB path to persist business_uat_runs.",
    )
    parser.add_argument(
        "--projects-root",
        type=Path,
        default=None,
        help="Optional workspace parent directory containing all 7 repos.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "summary"),
        default="json",
        help="Output format: 'json' report or compact 'summary'.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = asyncio.run(
        run_business_uat_suite(
            scenario=args.scenario,
            suite_id=str(args.suite_id),
            projects_root=args.projects_root,
            audit_db_path=args.db_path,
        )
    )
    if args.format == "summary":
        for line in _format_summary_lines(report):
            print(line)
    else:
        print(report.model_dump_json(indent=2))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
