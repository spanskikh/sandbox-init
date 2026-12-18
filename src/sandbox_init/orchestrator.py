from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import textwrap
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, cast

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, ConfigDict, Field

from sandbox_init.manifest import load_cluster_manifest
from sandbox_init.store import AuditStore
from sandbox_init.topology import build_topology_env
from sandbox_init.trace import (
    build_child_hop_context,
    build_root_trace_context,
    format_traceparent,
)

HopRepo = Literal[
    "sandbox-init",
    "abstract-ops",
    "interview-ops",
    "hostel-ops",
    "logistics-ops",
    "telemetry-ops",
    "fin-ops",
]
ScenarioName = Literal[
    "sat",
    "unsat-sandbox",
    "unsat-abstract",
    "unsat-interview",
    "unsat-hostel",
    "unsat-logistics",
    "unsat-telemetry",
    "unsat-fin",
]
_CLUSTER_MANIFEST = load_cluster_manifest()
ALL_SCENARIOS: tuple[ScenarioName, ...] = cast(
    tuple[ScenarioName, ...],
    _CLUSTER_MANIFEST.golden_scenarios,
)

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]
HOP_ORDER: tuple[tuple[HopRepo, str], ...] = (
    ("sandbox-init", "check_cluster_plan"),
    ("abstract-ops", "audit_policy_ruleset"),
    ("interview-ops", "audit_cv_proposal"),
    ("hostel-ops", "audit_hostel_checkin"),
    ("logistics-ops", "verify_slotting"),
    ("telemetry-ops", "telemetry_verify_cell_state"),
    ("fin-ops", "fin_verify_lob_invariants"),
)


class WorkerHopResult(BaseModel):
    """Execution record and Z3 verdict for a single FastMCP stdio worker hop."""

    hop_index: int = Field(ge=1)
    repo: HopRepo
    tool_name: str = Field(min_length=1)
    status: Literal["SAT", "UNSAT"]
    trace_id: str = Field(min_length=32, max_length=32)
    span_id: str = Field(min_length=16, max_length=16)
    parent_span_id: str = Field(min_length=16, max_length=16)
    openinference_span_kind: Literal["AGENT", "TOOL"] = "TOOL"
    discovered_tools: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)
    payload: dict[str, Any] = Field(default_factory=dict)


class OrchestrationReport(BaseModel):
    """End-to-end multi-agent FastMCP stdio Supervisor/Worker chain verdict."""

    scenario: str = Field(min_length=1)
    trace_id: str = Field(min_length=32, max_length=32)
    root_span_id: str = Field(min_length=16, max_length=16)
    overall_status: Literal["SAT", "UNSAT"]
    short_circuited: bool
    completed_hops: int = Field(ge=0)
    total_tools_discovered: int = Field(ge=0)
    disjoint_tool_namespace: bool
    hops: list[WorkerHopResult] = Field(default_factory=list)


class GoldenHopExpectation(BaseModel):
    """Deterministic Golden Trace expectation for a single worker hop."""

    model_config = ConfigDict(frozen=True)

    hop_index: int = Field(ge=1)
    repo: HopRepo
    tool_name: str
    status: Literal["SAT", "UNSAT"]
    trace_id: str = Field(min_length=32, max_length=32)
    span_id: str = Field(min_length=16, max_length=16)
    parent_span_id: str = Field(min_length=16, max_length=16)
    openinference_span_kind: Literal["AGENT", "TOOL"] = "TOOL"
    discovered_tools: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


class GoldenScenarioFixture(BaseModel):
    """Recorded Golden Trace fixture for a complete multi-agent scenario."""

    model_config = ConfigDict(frozen=True)

    scenario: str
    trace_id: str = Field(min_length=32, max_length=32)
    root_span_id: str = Field(min_length=16, max_length=16)
    overall_status: Literal["SAT", "UNSAT"]
    short_circuited: bool
    completed_hops: int = Field(ge=0)
    total_tools_discovered: int = Field(ge=0)
    disjoint_tool_namespace: bool
    hops: list[GoldenHopExpectation] = Field(default_factory=list)


class GoldenTraceBundle(BaseModel):
    """Collection of Golden Trace scenario fixtures for offline replay checks."""

    model_config = ConfigDict(frozen=True)

    schema_version: str = "1.0"
    scenarios: list[GoldenScenarioFixture] = Field(default_factory=list)


class GoldenReplayMismatch(BaseModel):
    """Single deterministic mismatch detected during Golden Trace replay."""

    model_config = ConfigDict(frozen=True)

    scenario: str
    field: str
    expected: Any
    actual: Any


class GoldenReplayReport(BaseModel):
    """Offline Golden Trace replay verification verdict across scenarios."""

    model_config = ConfigDict(frozen=True)

    passed: bool
    scenarios_verified: int = Field(ge=0)
    mismatches: list[GoldenReplayMismatch] = Field(default_factory=list)


_HOSTEL_OFFLINE_HARNESS = textwrap.dedent(
    """
    from hostel_ops import server
    from hostel_ops.contracts import (
        CheckInEventProposal,
        ExistingBooking,
        RoomCleanState,
    )

    class _OfflineHostelStore:
        def init_schemas(self) -> None:
            return None

        def fetch_bed_state_and_bookings(
            self,
            bed_id: str,
        ) -> tuple[RoomCleanState, list[ExistingBooking]]:
            existing = [
                ExistingBooking(
                    booking_id="bk_existing_101",
                    bed_id=bed_id,
                    check_in_day=10,
                    check_out_day=15,
                )
            ]
            return ("CLEAN", existing)

        def log_audit(
            self,
            event_id: str,
            bed_id: str,
            status: str,
            total_volume_cents: int,
            violation_count: int,
        ) -> None:
            return None

        def commit_verified_checkin(self, event: CheckInEventProposal) -> None:
            return None

        def complete_housekeeping_cleaning(self, bed_id: str) -> str:
            return "CLEAN"

    server.HostelClusterStore = _OfflineHostelStore  # type: ignore[misc]
    server.mcp.run(transport="stdio", show_banner=False)
    """
).strip()

_STDIO_RUNNER_SNIPPET = (
    "import importlib, sys; "
    "mod = importlib.import_module(sys.argv[1]); "
    "mod.mcp.run(transport='stdio', show_banner=False)"
)

_FALLBACK_WORKER_SHIM = textwrap.dedent(
    """
    import sys
    from typing import Any
    from fastmcp import FastMCP

    repo = sys.argv[1]
    mcp = FastMCP(f"{repo}-fallback")

    if repo == "abstract-ops":
        import z3 as _z3

        def _compile_rule(rule: dict[str, Any], env: dict[str, Any]) -> Any:
            clauses = []
            for cond in rule.get("conditions", []):
                var = env[cond["field"]]
                op = cond["op"]
                val = cond["value"]
                if op == "==":
                    clauses.append(var == val)
                elif op == "!=":
                    clauses.append(var != val)
                elif op == "<":
                    clauses.append(var < val)
                elif op == "<=":
                    clauses.append(var <= val)
                elif op == ">":
                    clauses.append(var > val)
                elif op == ">=":
                    clauses.append(var >= val)
            return _z3.And(*clauses) if clauses else _z3.BoolVal(True)

        @mcp.tool()
        def audit_policy_ruleset(ruleset_json: dict[str, Any]) -> dict[str, Any]:
            rules = ruleset_json.get("rules", [])
            env: dict[str, Any] = {
                "clearance_level": _z3.Int("clearance_level"),
                "is_external": _z3.Bool("is_external"),
                "amount": _z3.Int("amount"),
                "mfa_verified": _z3.Bool("mfa_verified"),
            }
            dom = [
                env["clearance_level"] >= 1,
                env["clearance_level"] <= 5,
                env["amount"] >= 0,
                env["amount"] <= 1_000_000,
            ]
            compiled = [(r, _compile_rule(r, env)) for r in rules]
            violations: list[str] = []
            for r, expr in compiled:
                if r.get("effect") == "ALLOW":
                    s_mfa = _z3.Solver()
                    s_mfa.add(
                        *dom,
                        expr,
                        env["is_external"] == _z3.BoolVal(True),
                        env["mfa_verified"] == _z3.BoolVal(False),
                    )
                    if s_mfa.check() == _z3.sat:
                        violations.append("External ALLOW without MFA")
            for i, (r1, e1) in enumerate(compiled):
                for j, (r2, e2) in enumerate(compiled):
                    if i == j:
                        continue
                    p1 = int(r1.get("priority", 0))
                    p2 = int(r2.get("priority", 0))
                    if i < j and p1 == p2 and r1.get("effect") != r2.get("effect"):
                        s_conf = _z3.Solver()
                        s_conf.add(*dom, e1, e2)
                        if s_conf.check() == _z3.sat:
                            violations.append("Ambiguous same-priority conflict")
                    if r1.get("effect") == r2.get("effect") and p1 >= p2:
                        s_sub = _z3.Solver()
                        s_sub.add(*dom, e2, _z3.Not(e1))
                        if s_sub.check() == _z3.unsat:
                            if p1 == p2 and i > j:
                                continue
                            violations.append("Shadowed redundant rule")
            status = "UNSAT" if violations else "SAT"
            return {
                "status": status,
                "policy_name": ruleset_json.get("policy_name", "unknown"),
                "rule_count": len(rules),
                "violations": violations,
                "counterexample": {"is_external": True} if violations else None,
            }

        @mcp.tool()
        def synthesize_verified_policy(
            specification: str, max_iters: int = 5
        ) -> dict[str, Any]:
            return {"converged": True, "iterations": 1}

        @mcp.tool()
        def abstract_verify_cbom_pqc_readiness(
            cbom_json: dict[str, Any],
        ) -> dict[str, Any]:
            comps = cbom_json.get("components", [])
            eval_s = str(cbom_json.get("evaluation_date", "2026-12-13"))
            seen: set[str] = set()
            violations: list[str] = []
            for comp in comps:
                ref = str(comp.get("bom_ref") or comp.get("bom-ref") or "")
                if not ref or ref in seen:
                    violations.append(f"Duplicate or empty bom_ref: {ref}")
                seen.add(ref)
                name = str(comp.get("name", "")).upper()
                cprops = comp.get("crypto_properties") or comp.get(
                    "cryptoProperties", {}
                )
                aprops = cprops.get("algorithm_properties") or cprops.get(
                    "algorithmProperties", {}
                )
                hyb = [str(x).upper() for x in cprops.get("hybrid_components", [])]
                toks = [name, *hyb]
                if any(b in t for t in toks for b in ("SHA-1", "SHA1", "MD5", "3DES")):
                    violations.append(f"PQC-INV-01 broken primitive in {ref}")
                lvl = aprops.get("nist_quantum_security_level")
                dep = cprops.get("deprecation_date")
                if "RSA-2048" in name or "RSA2048" in name:
                    violations.append(f"PQC-INV-02 RSA-2048 rejected on {ref}")
                elif "RSA-3072" in name or "ECDSA" in name:
                    if not dep or eval_s > str(dep):
                        violations.append(f"PQC-INV-02/03 expired cutover on {ref}")
                    if isinstance(lvl, int) and lvl > 0:
                        violations.append(f"Spoofed NIST level on {ref}")
                elif isinstance(lvl, int) and lvl < 3:
                    violations.append(f"PQC-INV-04 understrength PQC on {ref}")
            total = len(comps)
            ok = total if not violations else 0
            pct = round(100.0 * ok / total, 2) if total else 0.0
            return {
                "status": "UNSAT" if violations else "SAT",
                "total_components": total,
                "compliant_components": ok,
                "readiness_pct": pct,
                "violations": violations,
            }

    elif repo == "interview-ops":
        @mcp.tool()
        def hybrid_search_ssot(query: str, top_k: int = 3) -> list[dict[str, Any]]:
            return []

        @mcp.tool()
        def generate_verified_cv_claims(
            job_description: str, top_k: int = 3, max_iters: int = 4
        ) -> dict[str, Any]:
            return {"converged": True, "iterations": 1}

        @mcp.tool()
        def audit_cv_proposal(
            proposal_json: dict[str, Any], ssot_json: list[dict[str, Any]]
        ) -> dict[str, Any]:
            by_id = {r["record_id"]: r for r in ssot_json}
            violations: list[str] = []
            for c in proposal_json.get("claims", []):
                rec = by_id.get(c["source_record_id"])
                if not rec:
                    violations.append("Unknown source_record_id")
                    continue
                if (c["start_year"], c["end_year"]) != (
                    rec["start_year"],
                    rec["end_year"],
                ):
                    violations.append("Year mismatch against SSOT")
                allowed = {s.lower() for s in rec.get("skills", [])}
                for sk in c.get("claimed_skills", []):
                    if sk.lower() not in allowed:
                        violations.append(f"Hallucinated skill: {sk}")
                if c.get("company", "").lower() != rec.get("company", "").lower():
                    violations.append("Company mismatch against SSOT")
                btxt = c.get("bullet_text", "").lower()
                vocab = {
                    s.lower() for r in ssot_json for s in r.get("skills", [])
                } | {
                    s.lower()
                    for s in proposal_json.get("missing_required_skills", [])
                }
                for vsk in vocab:
                    if vsk and vsk in btxt and vsk not in allowed:
                        violations.append(f"Sneaked skill in bullet: {vsk}")
                for tok in btxt.replace(".", " ").replace("-", " ").split():
                    if tok.isdigit() and len(tok) == 4:
                        yr = int(tok)
                        if yr < rec["start_year"] or yr > rec["end_year"]:
                            violations.append(f"Out-of-range year: {yr}")
            return {
                "status": "UNSAT" if violations else "SAT",
                "verified_claims": len(proposal_json.get("claims", [])),
                "violations": violations,
            }

    elif repo == "hostel-ops":
        @mcp.tool()
        def audit_hostel_checkin(event_json: dict[str, Any]) -> dict[str, Any]:
            legs = event_json.get("ledger_legs", [])
            balance = sum(int(x["amount_cents"]) for x in legs)
            pos_vol = sum(max(0, int(x["amount_cents"])) for x in legs)
            violations: list[str] = []
            if balance != 0:
                violations.append(f"Triple-entry imbalance: {balance}")
            if pos_vol <= 0:
                violations.append("Zero-volume ledger entry is forbidden")
            if event_json.get("room_status") != "CLEAN":
                violations.append("Room is not CLEAN")
            ci = int(event_json.get("check_in_day", 0))
            co = int(event_json.get("check_out_day", 0))
            if not (co <= 10 or ci >= 15):
                violations.append("Overbooking conflict with [10, 15)")
            return {
                "status": "UNSAT" if violations else "SAT",
                "event_id": event_json.get("event_id", "evt"),
                "total_volume_cents": pos_vol,
                "violations": violations,
            }

        @mcp.tool()
        def ingest_operator_checkin_note(note: str, bed_id: str) -> dict[str, Any]:
            return {"converged": True, "iterations": 1}

        @mcp.tool()
        def mark_bed_cleaned(bed_id: str) -> dict[str, str]:
            return {"bed_id": bed_id, "clean_state": "CLEAN"}

    elif repo == "logistics-ops":
        @mcp.tool()
        def reconcile_inbound(
            order_id: str,
            asn_lines: list[dict[str, Any]],
            receiving_lines: list[dict[str, Any]],
            sku_catalog: list[dict[str, Any]],
        ) -> dict[str, Any]:
            return {"order_id": order_id, "verdict": "SAT", "unsat_core": []}

        @mcp.tool()
        def verify_slotting(
            order_id: str,
            skus: list[dict[str, Any]],
            bins: list[dict[str, Any]],
            proposal: dict[str, Any] | None = None,
            quantities: dict[str, int] | None = None,
        ) -> dict[str, Any]:
            sku_map = {s["sku_id"]: s for s in skus}
            bin_map = {b["bin_id"]: b for b in bins}
            core: list[str] = []
            by_bin: dict[str, list[tuple[dict[str, Any], int]]] = {}
            assigns = (proposal or {}).get("assignments", [])
            for a in assigns:
                s = sku_map.get(a["sku_id"])
                b = bin_map.get(a["bin_id"])
                if not s or not b:
                    core.append("UNKNOWN_ENTITY")
                    continue
                qty = int(a.get("quantity", 1))
                by_bin.setdefault(b["bin_id"], []).append((s, qty))
                if s.get("temp_zone", "dry") != b.get("temp_zone", "dry"):
                    core.append(f"TEMP_ZONE_MISMATCH:{s['sku_id']}")
                is_frag = bool(s.get("fragile")) or s.get("cargo_class") == "fragile"
                if is_frag and not b.get("allow_fragile", True):
                    core.append(f"FRAGILE_DISALLOWED:{s['sku_id']}")
            for bid, items in by_bin.items():
                b = bin_map[bid]
                w = float(b.get("current_weight_kg", 0.0)) + sum(
                    float(s["unit_weight_kg"]) * q for s, q in items
                )
                v = float(b.get("current_volume_cm3", 0.0)) + sum(
                    float(s["unit_volume_cm3"]) * q for s, q in items
                )
                if w > float(b["max_weight_kg"]):
                    core.append(f"WEIGHT_CAP_EXCEEDED:{bid}")
                if v > float(b["max_volume_cm3"]):
                    core.append(f"VOLUME_CAP_EXCEEDED:{bid}")
                has_food = any(s.get("cargo_class") == "food" for s, _ in items)
                has_chem = any(
                    s.get("cargo_class") in {"chemical", "hazmat"} for s, _ in items
                )
                if has_food and has_chem:
                    core.append(f"SEGREGATION_CHEM_FOOD:{bid}")
                has_heavy = any(
                    float(s["unit_weight_kg"]) > 10.0
                    or s.get("cargo_class") == "heavy"
                    for s, _ in items
                )
                has_frag = any(
                    bool(s.get("fragile")) or s.get("cargo_class") == "fragile"
                    for s, _ in items
                )
                if has_heavy and has_frag:
                    core.append(f"SEGREGATION_HEAVY_FRAGILE:{bid}")
            return {
                "order_id": order_id,
                "verdict": "UNSAT" if core else "SAT",
                "unsat_core": sorted(set(core)),
            }

        @mcp.tool()
        def classify_customs(
            order_id: str,
            products: list[dict[str, Any]],
        ) -> dict[str, Any]:
            core: list[str] = []
            for prod in products:
                attrs = prod.get("attributes") or {}
                comp = str(attrs.get("fiber_composition", ""))
                if comp:
                    total = sum(
                        int(part.split(":")[1])
                        for part in comp.split(",")
                        if ":" in part
                    )
                    if total != 100:
                        core.append(
                            f"TEXTILE_COMPOSITION_NOT_100:{prod['line_id']}"
                        )
            return {
                "order_id": order_id,
                "verdict": "UNSAT" if core else "SAT",
                "unsat_core": core,
                "violations": core,
            }

        @mcp.tool()
        def plan_delivery_route(request: dict[str, Any]) -> dict[str, Any]:
            budget = float(request.get("max_budget_eur", 0))
            sla = int(request.get("max_sla_hours", 0))
            ok = budget >= 7.60 and sla >= 12
            return {
                "order_id": request.get("order_id", "ORD"),
                "verdict": "SAT" if ok else "UNSAT",
                "unsat_core": [] if ok else ["ROUTE_INFEASIBLE"],
                "selected_pudo_id": "PUDO-BER-001" if ok else None,
                "total_cost_eur": "7.60" if ok else "0.00",
            }

        @mcp.tool()
        def apply_order_webhook(
            order_id: str, events: list[dict[str, Any]]
        ) -> dict[str, Any]:
            return {"order_id": order_id, "applied_count": len(events)}

        @mcp.tool()
        def query_audit_trail(
            order_id: str | None = None, trace_id: str | None = None
        ) -> dict[str, Any]:
            return {"count": 0, "records": []}

        @mcp.tool()
        def run_order_pipeline(pipeline_input: dict[str, Any]) -> dict[str, Any]:
            return {
                "order_id": pipeline_input.get("order_id", "ORD"),
                "completed": True,
                "final_state": "LINEHAUL_IN_TRANSIT",
            }

        @mcp.tool()
        def logistics_verify_warehouse_flow(
            flow: dict[str, Any],
        ) -> dict[str, Any]:
            return {
                "domain": "warehouse",
                "verdict": "SAT",
                "passed": True,
                "unsat_core": [],
            }

        @mcp.tool()
        def logistics_verify_expedition_manifest(
            manifest: dict[str, Any],
        ) -> dict[str, Any]:
            return {
                "domain": "expedition",
                "verdict": "SAT",
                "passed": True,
                "unsat_core": [],
            }

        @mcp.tool()
        def logistics_verify_scm_plan(
            plan: dict[str, Any],
        ) -> dict[str, Any]:
            return {
                "domain": "scm",
                "verdict": "SAT",
                "passed": True,
                "unsat_core": [],
            }

    elif repo == "telemetry-ops":
        import random as _rand

        _TOPO: dict[str, Any] = {
            "cell_id": "cell-munich-cold-01",
            "min_belt_speed_mps": 0.4,
            "max_belt_speed_mps": 1.8,
            "interlock_deadtime_ms": 150,
            "heartbeat_timeout_ms": 400,
            "max_clock_skew_ms": 500,
            "zones": {
                "CHILLED": {
                    "zone": "CHILLED",
                    "min_temp_c": 0.0,
                    "max_temp_c": 4.0,
                    "max_excursion_s": 120.0,
                },
                "FROZEN": {
                    "zone": "FROZEN",
                    "min_temp_c": -25.0,
                    "max_temp_c": -18.0,
                    "max_excursion_s": 90.0,
                },
            },
            "gates": [
                {
                    "gate_id": 1,
                    "distance_m": 2.0,
                    "zone": "CHILLED",
                    "is_quarantine_gate": False,
                },
                {
                    "gate_id": 2,
                    "distance_m": 4.5,
                    "zone": "FROZEN",
                    "is_quarantine_gate": False,
                },
                {
                    "gate_id": 3,
                    "distance_m": 7.0,
                    "zone": "CHILLED",
                    "is_quarantine_gate": True,
                },
            ],
        }
        _PRIO = {
            "EMERGENCY_HALT": 4,
            "QUARANTINE_DIVERT": 3,
            "BYPASS_HOLDING_LOOP": 2,
            "ROUTE_NORMAL": 1,
            "HEARTBEAT_OK": 0,
        }

        @mcp.tool()
        def telemetry_get_cell_topology() -> dict[str, Any]:
            return _TOPO

        @mcp.tool()
        def telemetry_verify_cell_state(
            zone: str,
            temperature_c: float,
            belt_speed_mps: float,
            sensor_healthy: bool = True,
            excursion_duration_s: float = 0.0,
            elapsed_since_last_gate_ms: int = 250,
            heartbeat_age_ms: int = 50,
            clock_skew_ms: int = 0,
            diverter_jammed: bool = False,
        ) -> dict[str, Any]:
            zkey = zone.upper()
            zspec = _TOPO["zones"].get(zkey)
            if zspec is None:
                raise ValueError(f"Unsupported zone: {zone}")
            checks: list[tuple[str, bool, str]] = [
                ("inv_sensor_healthy", bool(sensor_healthy), "EMERGENCY_HALT"),
                (
                    "inv_heartbeat_fresh",
                    0 <= int(heartbeat_age_ms) <= 400,
                    "EMERGENCY_HALT",
                ),
                (
                    "inv_clock_skew_bound",
                    abs(int(clock_skew_ms)) <= 500,
                    "EMERGENCY_HALT",
                ),
                (
                    "inv_belt_speed_envelope",
                    0.4 <= float(belt_speed_mps) <= 1.8,
                    "EMERGENCY_HALT",
                ),
                (
                    "inv_gate_interlock_deadtime",
                    int(elapsed_since_last_gate_ms) >= 150,
                    "EMERGENCY_HALT",
                ),
            ]
            in_band = zspec["min_temp_c"] <= float(temperature_c) <= zspec["max_temp_c"]
            within_exc = 0.0 <= float(excursion_duration_s) <= zspec["max_excursion_s"]
            checks.append(
                (
                    "inv_thermal_excursion_budget",
                    in_band or within_exc,
                    "QUARANTINE_DIVERT",
                )
            )
            checks.append(
                (
                    "inv_diverter_operational",
                    not bool(diverter_jammed),
                    "BYPASS_HOLDING_LOOP",
                )
            )
            violated: list[str] = []
            winning_action = "ROUTE_NORMAL"
            winning_core: list[str] = []
            best_prio = 0
            for name, ok, severity in checks:
                if not ok:
                    violated.append(name)
                    if _PRIO[severity] > best_prio:
                        best_prio = _PRIO[severity]
                        winning_action = severity
                        winning_core = [name]
            return {
                "sat": not violated,
                "recommended_action": winning_action,
                "violated_invariants": violated,
                "unsat_core": winning_core,
                "solver_ms": 0.1,
            }

        @mcp.tool()
        def telemetry_query_bitemporal_state(
            entity_id: str,
            attribute: str,
            valid_ts_ms: int,
            tx_ts_ms: int,
        ) -> dict[str, Any]:
            seeded = {
                ("tote-001", "zone"): [(1000, 5000, '"CHILLED"')],
                ("tote-001", "stage"): [(1000, 3000, '"DIVERT_APPROACH"')],
            }
            rows = seeded.get((entity_id, attribute), []) if tx_ts_ms >= 100 else []
            val_json: str | None = None
            for vf, vt, val in rows:
                if vf <= valid_ts_ms < vt:
                    val_json = val
                    break
            return {
                "entity_id": entity_id,
                "attribute": attribute,
                "valid_ts_ms": valid_ts_ms,
                "tx_ts_ms": tx_ts_ms,
                "found": val_json is not None,
                "value_json": val_json,
                "intervals": [
                    {"valid_from_ms": vf, "valid_to_ms": vt, "value_json": val}
                    for vf, vt, val in rows
                ],
            }

        @mcp.tool()
        def telemetry_run_chaos_simulation(
            seed: int = 42,
            steps: int = 10,
            fault_rate: float = 0.5,
        ) -> dict[str, Any]:
            rng = _rand.Random(seed ^ 0x5A5A_5A5A)
            modes = (
                "THERMAL_EXCURSION",
                "SENSOR_FAILURE",
                "CLOCK_SKEW",
                "BELT_OVERSPEED",
                "INTERLOCK_VIOLATION",
                "DIVERTER_JAM",
            )
            action_counts: dict[str, int] = {}
            fault_counts: dict[str, int] = {}
            trace: list[dict[str, Any]] = []
            for idx in range(steps):
                fault = rng.choice(modes) if rng.random() < fault_rate else "NONE"
                kwargs: dict[str, Any] = {
                    "zone": "CHILLED",
                    "temperature_c": 2.0,
                    "belt_speed_mps": 1.0,
                }
                if fault == "THERMAL_EXCURSION":
                    kwargs["temperature_c"] = 8.0
                    kwargs["excursion_duration_s"] = 150.0
                elif fault == "SENSOR_FAILURE":
                    kwargs["sensor_healthy"] = False
                elif fault == "CLOCK_SKEW":
                    kwargs["clock_skew_ms"] = 800
                elif fault == "BELT_OVERSPEED":
                    kwargs["belt_speed_mps"] = 2.4
                elif fault == "INTERLOCK_VIOLATION":
                    kwargs["elapsed_since_last_gate_ms"] = 50
                elif fault == "DIVERTER_JAM":
                    kwargs["diverter_jammed"] = True
                v = telemetry_verify_cell_state(**kwargs)
                act = str(v["recommended_action"])
                action_counts[act] = action_counts.get(act, 0) + 1
                fault_counts[fault] = fault_counts.get(fault, 0) + 1
                target_gate = 3 if act == "QUARANTINE_DIVERT" else (1 if v["sat"] else 0)
                trace.append(
                    {
                        "step_index": idx,
                        "injected_fault": fault,
                        "sat": bool(v["sat"]),
                        "recommended_action": act,
                        "violated_invariants": list(v["violated_invariants"]),
                        "unsat_core": list(v["unsat_core"]),
                        "target_gate_id": target_gate,
                    }
                )
            return {
                "seed": seed,
                "steps": steps,
                "fault_rate": fault_rate,
                "action_counts": dict(sorted(action_counts.items())),
                "fault_counts": dict(sorted(fault_counts.items())),
                "trace": trace,
            }

        @mcp.tool()
        def telemetry_verify_gate_occupancy(
            gate_occupancies: list[dict[str, Any]],
            command_dispatches: list[dict[str, Any]] | None = None,
            actuator_acks: list[dict[str, Any]] | None = None,
            traceparent: str | None = None,
            deadtime_ms: int = 150,
            ack_timeout_ms: int = 400,
        ) -> dict[str, Any]:
            valid_gates = {1, 2, 3}
            violated: list[str] = []
            occ_bad = False
            for idx, item in enumerate(gate_occupancies):
                gid = int(item["gate_id"])
                vf = int(item["valid_from_ms"])
                vt = int(item["valid_to_ms"])
                if gid not in valid_gates or vt <= vf:
                    occ_bad = True
                for other in gate_occupancies[idx + 1 :]:
                    if str(item["tote_id"]) == str(other["tote_id"]):
                        continue
                    if gid == int(other["gate_id"]):
                        o_vf = int(other["valid_from_ms"])
                        o_vt = int(other["valid_to_ms"])
                        if not (vt <= o_vf or o_vt <= vf):
                            occ_bad = True
            if occ_bad:
                violated.append("inv_gate_occupancy_exclusivity")

            fsm_state = "IDLE"
            fsm_reason = ""
            pending_cmd: str | None = None
            pending_gate = 0
            issued_ts: int | None = None
            last_ack_ts: int | None = None
            evts: list[tuple[int, int, int, str, dict[str, Any]]] = []
            for idx, d in enumerate(command_dispatches or []):
                evts.append((int(d["issued_ts_ms"]), 0, idx, "dispatch", d))
            for idx, a in enumerate(actuator_acks or []):
                evts.append((int(a["ack_ts_ms"]), 1, idx, "ack", a))
            evts.sort(key=lambda x: (x[0], x[1], x[2]))
            for _ts, _p, _i, kind, pay in evts:
                if fsm_state == "TIMEOUT_HALT":
                    continue
                if kind == "dispatch":
                    ts = int(pay["issued_ts_ms"])
                    if fsm_state == "PENDING":
                        fsm_state = "TIMEOUT_HALT"
                        fsm_reason = "command_already_pending"
                    elif last_ack_ts is not None and (
                        ts < last_ack_ts or ts - last_ack_ts < deadtime_ms
                    ):
                        fsm_state = "TIMEOUT_HALT"
                        fsm_reason = "interlock_deadtime_breach"
                    else:
                        fsm_state = "PENDING"
                        pending_cmd = str(pay["command_id"])
                        pending_gate = int(pay["gate_id"])
                        issued_ts = ts
                else:
                    ats = int(pay["ack_ts_ms"])
                    if fsm_state != "PENDING":
                        fsm_state = "TIMEOUT_HALT"
                        fsm_reason = "unsolicited_ack"
                    elif str(pay["command_id"]) != pending_cmd:
                        fsm_state = "TIMEOUT_HALT"
                        fsm_reason = "mismatched_command_id"
                    elif pending_gate > 0 and int(pay["gate_id"]) != pending_gate:
                        fsm_state = "TIMEOUT_HALT"
                        fsm_reason = "mismatched_gate_id"
                    elif issued_ts is None or ats < issued_ts:
                        fsm_state = "TIMEOUT_HALT"
                        fsm_reason = "causal_inversion_ack"
                    elif ats - issued_ts > ack_timeout_ms:
                        fsm_state = "TIMEOUT_HALT"
                        fsm_reason = "ack_timeout_exceeded"
                    elif not bool(pay.get("accepted", False)):
                        fsm_state = "TIMEOUT_HALT"
                        fsm_reason = str(pay.get("reason") or "actuator_nack")
                    else:
                        fsm_state = "ACKED"
                        pending_cmd = None
                        pending_gate = 0
                        issued_ts = None
                        last_ack_ts = ats

            if fsm_state == "TIMEOUT_HALT":
                lbl = f"inv_actuator_fsm_{fsm_reason or 'timeout_halt'}"
                violated.append(lbl)
            tp = (
                traceparent.strip()
                if isinstance(traceparent, str) and traceparent.strip()
                else "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
            )
            parts = tp.split("-")
            tid = parts[1] if len(parts) == 4 else "1" * 32
            sid = parts[2] if len(parts) == 4 else "1" * 16
            sat = not violated
            return {
                "sat": sat,
                "recommended_action": "ROUTE_NORMAL" if sat else "EMERGENCY_HALT",
                "violated_invariants": violated,
                "unsat_core": list(violated),
                "fsm_state": fsm_state,
                "fsm_reason": fsm_reason,
                "solver_ms": 0.1,
                "traceparent": tp,
                "trace_id": tid,
                "span_id": sid,
                "openinference_span_kind": "TOOL",
            }

    elif repo == "fin-ops":
        @mcp.tool()
        def fin_verify_lob_invariants(
            portfolio: dict[str, Any],
            limits: dict[str, Any] | None = None,
            book: dict[str, Any] | None = None,
            timeout_ms: int = 250,
        ) -> dict[str, Any]:
            lim = limits or {}
            min_cash = int(lim.get("min_cash_minor", 0))
            max_dd = int(lim.get("max_drawdown_bps", 1000))
            max_pos = int(lim.get("max_position_abs", 100))
            max_gross = int(lim.get("max_gross_position", 200))
            cash = int(portfolio.get("cash_minor", 0))
            peak = int(portfolio.get("peak_equity_minor", 1))
            eq = int(portfolio.get("equity_minor", 0))
            positions = dict(portfolio.get("positions") or {})
            violated: list[str] = []
            if cash < min_cash:
                violated.append("FIN-INV-01:non_negative_cash")
            if peak <= 0 or (peak - eq) * 10_000 > max_dd * peak:
                violated.append("FIN-INV-02:max_drawdown_bps")
            gross = 0
            for sym in sorted(positions):
                qty = abs(int(positions[sym]))
                gross += qty
                if qty > max_pos:
                    violated.append(f"FIN-INV-03:position_limit:{sym}")
            if gross > max_gross:
                violated.append("FIN-INV-03:gross_position_limit")
            best_bid = None
            best_ask = None
            if isinstance(book, dict):
                bids = book.get("bids") or []
                asks = book.get("asks") or []
                if bids:
                    best_bid = max(int(lvl["price_ticks"]) for lvl in bids)
                if asks:
                    best_ask = min(int(lvl["price_ticks"]) for lvl in asks)
                if (
                    best_bid is not None
                    and best_ask is not None
                    and best_bid > best_ask
                ):
                    violated.append("FIN-INV-04:no_crossed_book")
            sat = not violated
            return {
                "sat": sat,
                "violated_invariants": violated,
                "unsat_core": list(violated),
                "counterexample": (
                    {}
                    if sat
                    else {
                        "cash_minor": cash,
                        "equity_minor": eq,
                        "peak_equity_minor": peak,
                        "best_bid_ticks": best_bid,
                        "best_ask_ticks": best_ask,
                    }
                ),
                "solver_ms": 0.1,
                "timeout_ms": int(timeout_ms),
            }

        @mcp.tool()
        def fin_get_capital_efficiency_report(
            db_path: str | None = None,
            use_sample_replay: bool = False,
        ) -> dict[str, Any]:
            return {
                "schema_version": "1.0.0",
                "repo": "fin-ops",
                "domain": "fin_lob_threshold_trading",
                "generated_at_utc": "2026-12-18T00:00:00Z",
                "status": "OK",
                "metrics": {
                    "total_pnl_minor": 2000 if use_sample_replay else 0,
                    "max_drawdown_bps": 0,
                    "fill_ratio": 1.0 if use_sample_replay else 0.0,
                    "threshold_trigger_count": 2 if use_sample_replay else 0,
                },
                "alerts": [],
            }

        @mcp.tool()
        def fin_verify_workflow_rbac(
            role: str | None = None,
            transition_id: str | None = None,
            check_mermaid_sync: bool = True,
        ) -> dict[str, Any]:
            sat = role != "auditor"
            res: dict[str, Any] = {
                "workflow_id": "fin_ops_lob_order_lifecycle",
                "version": "0.1.0",
                "sat": sat,
                "unsat_cores": [] if sat else ["WF-INV-02:rbac_denied"],
                "violations": [] if sat else ["Unauthorized transition"],
            }
            if check_mermaid_sync:
                res["mermaid_drifted"] = False
            return res

        @mcp.tool()
        def fin_replay_threshold_session(
            ticks: list[dict[str, Any]],
            rules: list[dict[str, Any]],
            initial_cash_minor: int = 100_000,
            limits: dict[str, Any] | None = None,
            max_jump_bps: int = 500,
        ) -> dict[str, Any]:
            return {
                "ticks_processed": len(ticks),
                "rules_evaluated": len(rules),
                "initial_cash_minor": int(initial_cash_minor),
                "total_pnl_minor": 0,
                "stream_rejected_count": 0,
                "rejected_ticks": [],
                "verdict": {
                    "sat": True,
                    "violated_invariants": [],
                    "unsat_core": [],
                    "counterexample": {},
                    "solver_ms": 0.1,
                    "timeout_ms": 250,
                },
            }

    mcp.run(transport="stdio", show_banner=False)
    """
).strip()


def build_default_sat_payloads() -> dict[HopRepo, dict[str, Any]]:
    """Construct verified SAT inputs for all 7 neuro-symbolic FastMCP worker hops."""
    return {
        "sandbox-init": {
            "hippo_llm_gb": 15,
            "hippo_db_gb": 4,
            "rhino_llm_gb": 0,
            "rhino_db_gb": 5,
            "hippo_reserve_gb": 4,
            "rhino_reserve_gb": 3,
        },
        "abstract-ops": {
            "ruleset_json": {
                "policy_name": "strict_internal_access",
                "rules": [
                    {
                        "rule_id": "allow_internal_mfa",
                        "priority": 10,
                        "effect": "ALLOW",
                        "conditions": [
                            {"field": "is_external", "op": "==", "value": False},
                            {"field": "mfa_verified", "op": "==", "value": True},
                            {"field": "clearance_level", "op": ">=", "value": 3},
                        ],
                    }
                ],
            }
        },
        "interview-ops": {
            "proposal_json": {
                "target_role": "AI QA Architect",
                "claims": [
                    {
                        "source_record_id": "exp_infineon_2023",
                        "company": "Infineon Technologies",
                        "start_year": 2023,
                        "end_year": 2024,
                        "claimed_skills": ["Python", "PyTest"],
                        "bullet_text": (
                            "Built Python and PyTest automation harnesses "
                            "at Infineon Technologies (2023-2024)."
                        ),
                    }
                ],
                "missing_required_skills": [],
            },
            "ssot_json": [
                {
                    "record_id": "exp_infineon_2023",
                    "company": "Infineon Technologies",
                    "role": "Systems & Automation QA Engineer",
                    "start_year": 2023,
                    "end_year": 2024,
                    "skills": ["Python", "Docker", "PyTest", "Z3"],
                    "summary": (
                        "Engineered post-merger test harnesses and schema validation pipelines."
                    ),
                }
            ],
        },
        "hostel-ops": {
            "event_json": {
                "event_id": "evt_sat_101",
                "guest_name": "Anna Schmidt",
                "bed_id": "BED-A1",
                "check_in_day": 15,
                "check_out_day": 18,
                "room_status": "CLEAN",
                "ledger_legs": [
                    {
                        "account": "CASH_REGISTER",
                        "amount_cents": 12000,
                        "memo": "Cash check-in payment",
                    },
                    {
                        "account": "ACCOMMODATION_REVENUE",
                        "amount_cents": -12000,
                        "memo": "3 nights bed revenue",
                    },
                ],
            }
        },
        "logistics-ops": {
            "order_id": "ORD-CHAIN-SAT-01",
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
            "bins": [
                {
                    "bin_id": "BIN-DRY-A1",
                    "aisle": 1,
                    "bay": 1,
                    "temp_zone": "dry",
                    "max_weight_kg": 100.0,
                    "max_volume_cm3": 500000.0,
                    "allow_fragile": True,
                }
            ],
            "proposal": {
                "assignments": [
                    {
                        "sku_id": "SKU-TSHIRT-01",
                        "bin_id": "BIN-DRY-A1",
                        "quantity": 2,
                    }
                ],
                "rationale": "Standard dry apparel slotting",
            },
            "quantities": {"SKU-TSHIRT-01": 2},
        },
        "telemetry-ops": {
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
        "fin-ops": {
            "portfolio": {
                "cash_minor": 50_000,
                "peak_equity_minor": 100_000,
                "equity_minor": 98_000,
                "positions": {"ACME": 5},
            },
            "book": {
                "symbol": "ACME",
                "as_of_ts_ms": 1000,
                "bids": [{"price_ticks": 99, "total_qty": 5}],
                "asks": [{"price_ticks": 101, "total_qty": 5}],
            },
        },
    }


def build_unsat_payloads(failing_hop: HopRepo) -> dict[HopRepo, dict[str, Any]]:
    """Inject a deterministic Z3 invariant violation at the specified worker hop."""
    payloads = build_default_sat_payloads()
    if failing_hop == "sandbox-init":
        payloads["sandbox-init"] = {
            "hippo_llm_gb": 18,
            "hippo_db_gb": 6,
            "rhino_llm_gb": 12,
            "rhino_db_gb": 4,
            "hippo_reserve_gb": 4,
            "rhino_reserve_gb": 3,
        }
    elif failing_hop == "abstract-ops":
        payloads["abstract-ops"] = {
            "ruleset_json": {
                "policy_name": "unsafe_external_allow",
                "rules": [
                    {
                        "rule_id": "allow_external_no_mfa",
                        "priority": 10,
                        "effect": "ALLOW",
                        "conditions": [
                            {"field": "is_external", "op": "==", "value": True},
                            {"field": "clearance_level", "op": ">=", "value": 2},
                        ],
                    }
                ],
            }
        }
    elif failing_hop == "interview-ops":
        payloads["interview-ops"]["proposal_json"] = {
            "target_role": "AI QA Architect",
            "claims": [
                {
                    "source_record_id": "exp_infineon_2023",
                    "company": "Infineon Technologies",
                    "start_year": 2020,
                    "end_year": 2024,
                    "claimed_skills": ["Rust", "Kubernetes"],
                    "bullet_text": (
                        "Led Rust and Kubernetes migration at Infineon Technologies "
                        "from 2020 to 2024."
                    ),
                }
            ],
            "missing_required_skills": [],
        }
    elif failing_hop == "hostel-ops":
        payloads["hostel-ops"] = {
            "event_json": {
                "event_id": "evt_unsat_102",
                "guest_name": "Klaus Weber",
                "bed_id": "BED-A1",
                "check_in_day": 12,
                "check_out_day": 16,
                "room_status": "DIRTY",
                "ledger_legs": [
                    {
                        "account": "CASH_REGISTER",
                        "amount_cents": 12000,
                        "memo": "Cash payment",
                    },
                    {
                        "account": "ACCOMMODATION_REVENUE",
                        "amount_cents": -9000,
                        "memo": "Unbalanced revenue leg",
                    },
                ],
            }
        }
    elif failing_hop == "logistics-ops":
        payloads["logistics-ops"] = {
            "order_id": "ORD-CHAIN-UNSAT-05",
            "skus": [
                {
                    "sku_id": "SKU-DAIRY-01",
                    "name": "Fresh Chilled Yogurt",
                    "temp_zone": "chilled",
                    "cargo_class": "food",
                    "unit_weight_kg": 1.0,
                    "unit_volume_cm3": 1500.0,
                    "fragile": False,
                }
            ],
            "bins": [
                {
                    "bin_id": "BIN-DRY-A1",
                    "aisle": 1,
                    "bay": 1,
                    "temp_zone": "dry",
                    "max_weight_kg": 100.0,
                    "max_volume_cm3": 500000.0,
                    "allow_fragile": True,
                }
            ],
            "proposal": {
                "assignments": [
                    {
                        "sku_id": "SKU-DAIRY-01",
                        "bin_id": "BIN-DRY-A1",
                        "quantity": 4,
                    }
                ],
                "rationale": "Unsafe cold-chain placement in dry bin",
            },
            "quantities": {"SKU-DAIRY-01": 4},
        }
    elif failing_hop == "telemetry-ops":
        payloads["telemetry-ops"] = {
            "zone": "CHILLED",
            "temperature_c": 7.5,
            "belt_speed_mps": 1.0,
            "sensor_healthy": True,
            "excursion_duration_s": 150.0,
            "elapsed_since_last_gate_ms": 250,
            "heartbeat_age_ms": 50,
            "clock_skew_ms": 0,
            "diverter_jammed": False,
        }
    elif failing_hop == "fin-ops":
        payloads["fin-ops"] = {
            "portfolio": {
                "cash_minor": -10,
                "peak_equity_minor": 100_000,
                "equity_minor": 80_000,
                "positions": {"ACME": 5},
            },
            "book": {
                "symbol": "ACME",
                "as_of_ts_ms": 1000,
                "bids": [{"price_ticks": 102, "total_qty": 5}],
                "asks": [{"price_ticks": 100, "total_qty": 5}],
            },
        }
    return payloads


def _extract_payload(result: CallToolResult) -> dict[str, Any]:
    if result.is_error:
        msg = f"FastMCP worker returned tool error: {result.content}"
        raise RuntimeError(msg)
    if isinstance(result.structured_content, dict):
        return result.structured_content
    first = result.content[0]
    if not isinstance(first, TextContent):
        msg = f"Expected TextContent from FastMCP tool, got {type(first).__name__}"
        raise RuntimeError(msg)
    parsed = json.loads(first.text)
    if not isinstance(parsed, dict):
        msg = f"Expected JSON object payload from tool, got {type(parsed).__name__}"
        raise RuntimeError(msg)
    return parsed


def _extract_status(payload: dict[str, Any]) -> str:
    raw = payload.get("status")
    if raw is None:
        raw = payload.get("verdict")
    if raw is None and isinstance(payload.get("sat"), bool):
        return "SAT" if payload["sat"] else "UNSAT"
    return str(raw or "")


def _extract_violations(repo: HopRepo, payload: dict[str, Any]) -> list[str]:
    raw = payload.get("violations")
    if isinstance(raw, list) and raw:
        return [str(item) for item in raw]
    inv = payload.get("violated_invariants")
    if isinstance(inv, list) and inv:
        return [str(item) for item in inv]
    core = payload.get("unsat_core")
    if isinstance(core, list) and core:
        return [str(item) for item in core]
    ce = payload.get("counterexample")
    if ce:
        return [f"{repo} counterexample: {ce}"]
    return []


def _build_worker_params(
    repo: HopRepo,
    projects_root: Path,
    scratch_dir: Path,
    *,
    live: bool,
    base_env: Mapping[str, str] | None = None,
    trace_id: str | None = None,
    span_id: str | None = None,
    parent_span_id: str | None = None,
) -> StdioServerParameters:
    repo_dir = projects_root / repo
    if repo == "sandbox-init" and not repo_dir.is_dir():
        repo_dir = DEFAULT_REPO_ROOT
    pkg_name = repo.replace("-", "_")
    server_file = repo_dir / "src" / pkg_name / "server.py"
    mcp_server_file = repo_dir / "src" / pkg_name / "mcp_server.py"
    venv_py = repo_dir / ".venv" / "bin" / "python"
    python_cmd = str(venv_py) if venv_py.is_file() else sys.executable

    topo_root = repo_dir if repo_dir.is_dir() else DEFAULT_REPO_ROOT
    resolved_env = build_topology_env(env=base_env, repo_root=topo_root)
    env = dict(os.environ if base_env is None else base_env)
    env.update(resolved_env)
    env["AUDIT_DB_PATH"] = str(scratch_dir / f"{pkg_name}_audit.duckdb")
    env["FASTMCP_SHOW_CLI_BANNER"] = "false"
    env["FASTMCP_LOG_LEVEL"] = "ERROR"
    if trace_id is not None:
        env["MCP_TRACE_ID"] = trace_id
    if span_id is not None:
        env["MCP_SPAN_ID"] = span_id
    if parent_span_id is not None:
        env["MCP_PARENT_SPAN_ID"] = parent_span_id
    if trace_id is not None and span_id is not None:
        env["TRACEPARENT"] = format_traceparent(trace_id, span_id)

    if server_file.is_file():
        env["PYTHONPATH"] = str(repo_dir / "src")
        if repo == "hostel-ops" and not live:
            return StdioServerParameters(
                command=python_cmd,
                args=["-c", _HOSTEL_OFFLINE_HARNESS],
                env=env,
            )
        return StdioServerParameters(
            command=python_cmd,
            args=["-c", _STDIO_RUNNER_SNIPPET, f"{pkg_name}.server"],
            env=env,
        )

    if repo == "logistics-ops" and mcp_server_file.is_file():
        env["PYTHONPATH"] = str(repo_dir / "src")
        env["LOGISTICS_OPS_AUDIT_DB"] = ":memory:"
        run_cmd = (
            "from logistics_ops.mcp_server import main; "
            "main(['--db-path', ':memory:'])"
        )
        return StdioServerParameters(
            command=python_cmd,
            args=["-c", run_cmd],
            env=env,
        )

    if repo == "telemetry-ops" and mcp_server_file.is_file():
        env["PYTHONPATH"] = str(repo_dir / "src")
        return StdioServerParameters(
            command=python_cmd,
            args=["-c", _STDIO_RUNNER_SNIPPET, "telemetry_ops.mcp_server"],
            env=env,
        )

    if repo == "fin-ops" and mcp_server_file.is_file():
        env["PYTHONPATH"] = str(repo_dir / "src")
        return StdioServerParameters(
            command=python_cmd,
            args=["-c", _STDIO_RUNNER_SNIPPET, "fin_ops.mcp_server"],
            env=env,
        )

    env["PYTHONPATH"] = str(DEFAULT_REPO_ROOT / "src")
    return StdioServerParameters(
        command=sys.executable,
        args=["-c", _FALLBACK_WORKER_SHIM, repo],
        env=env,
    )


async def run_supervisor_chain(
    scenario: str = "sat",
    payloads: Mapping[HopRepo, dict[str, Any]] | None = None,
    *,
    projects_root: Path | None = None,
    scratch_dir: Path | None = None,
    short_circuit: bool = True,
    live: bool = False,
    env: Mapping[str, str] | None = None,
    trace_id: str | None = None,
    deterministic_trace: bool = False,
    audit_db_path: Path | str | None = None,
    timeout_s: float = 30.0,
) -> OrchestrationReport:
    """Execute the multi-repo FastMCP stdio Supervisor/Worker chain with Z3."""
    resolved_projects = (
        DEFAULT_REPO_ROOT.parent if projects_root is None else projects_root
    ).resolve()
    hop_payloads = dict(build_default_sat_payloads()) if payloads is None else dict(payloads)
    root_ctx = build_root_trace_context(
        scenario,
        deterministic=deterministic_trace,
        trace_id=trace_id,
    )

    with tempfile.TemporaryDirectory(prefix="cr025_stdio_") as temp_dir:
        work_dir = Path(temp_dir) if scratch_dir is None else scratch_dir
        work_dir.mkdir(parents=True, exist_ok=True)
        trace_db = (
            work_dir / "supervisor_traces.duckdb" if audit_db_path is None else Path(audit_db_path)
        )

        hops: list[WorkerHopResult] = []
        all_tools: list[str] = []
        overall_status: Literal["SAT", "UNSAT"] = "SAT"
        short_circuited = False

        store = AuditStore(trace_db)
        try:
            for idx, (repo, tool_name) in enumerate(HOP_ORDER, start=1):
                hop_ctx = build_child_hop_context(
                    root_ctx,
                    idx,
                    repo,
                    tool_name,
                    deterministic=deterministic_trace,
                )
                params = _build_worker_params(
                    repo,
                    resolved_projects,
                    work_dir,
                    live=live,
                    base_env=env,
                    trace_id=hop_ctx.trace_id,
                    span_id=hop_ctx.span_id,
                    parent_span_id=root_ctx.span_id,
                )
                async with stdio_client(params) as (read, write):
                    async with ClientSession(
                        read,
                        write,
                        read_timeout_seconds=timeout_s,
                    ) as session:
                        await asyncio.wait_for(
                            session.initialize(),
                            timeout=timeout_s,
                        )
                        listed = await asyncio.wait_for(
                            session.list_tools(),
                            timeout=timeout_s,
                        )
                        discovered = sorted(t.name for t in listed.tools)
                        if tool_name not in discovered:
                            msg = (
                                f"Tool {tool_name!r} missing from "
                                f"{repo}: {discovered}"
                            )
                            raise RuntimeError(msg)
                        call_res = await asyncio.wait_for(
                            session.call_tool(tool_name, hop_payloads[repo]),
                            timeout=timeout_s,
                        )
                        data = _extract_payload(call_res)

                raw_status = _extract_status(data)
                if raw_status not in {"SAT", "UNSAT"}:
                    msg = f"Invalid Z3 status from {repo}.{tool_name}: {raw_status!r}"
                    raise RuntimeError(msg)
                status: Literal["SAT", "UNSAT"] = "SAT" if raw_status == "SAT" else "UNSAT"
                violations = _extract_violations(repo, data)
                all_tools.extend(discovered)
                hop_record = WorkerHopResult(
                    hop_index=idx,
                    repo=repo,
                    tool_name=tool_name,
                    status=status,
                    trace_id=hop_ctx.trace_id,
                    span_id=hop_ctx.span_id,
                    parent_span_id=root_ctx.span_id,
                    openinference_span_kind="TOOL",
                    discovered_tools=discovered,
                    violations=violations,
                    payload=data,
                )
                hops.append(hop_record)
                store.record_orchestration_hop(
                    trace_id=hop_record.trace_id,
                    span_id=hop_record.span_id,
                    parent_span_id=hop_record.parent_span_id,
                    openinference_span_kind=hop_record.openinference_span_kind,
                    scenario=scenario,
                    hop_index=hop_record.hop_index,
                    repo=hop_record.repo,
                    tool_name=hop_record.tool_name,
                    status=hop_record.status,
                    violation_count=len(hop_record.violations),
                )
                if status == "UNSAT":
                    overall_status = "UNSAT"
                    if short_circuit:
                        short_circuited = True
                        break
        finally:
            store.close()

        disjoint = len(all_tools) == len(set(all_tools))
        return OrchestrationReport(
            scenario=scenario,
            trace_id=root_ctx.trace_id,
            root_span_id=root_ctx.span_id,
            overall_status=overall_status,
            short_circuited=short_circuited,
            completed_hops=len(hops),
            total_tools_discovered=len(all_tools),
            disjoint_tool_namespace=disjoint,
            hops=hops,
        )


def _report_to_golden_fixture(
    report: OrchestrationReport,
) -> GoldenScenarioFixture:
    return GoldenScenarioFixture(
        scenario=report.scenario,
        trace_id=report.trace_id,
        root_span_id=report.root_span_id,
        overall_status=report.overall_status,
        short_circuited=report.short_circuited,
        completed_hops=report.completed_hops,
        total_tools_discovered=report.total_tools_discovered,
        disjoint_tool_namespace=report.disjoint_tool_namespace,
        hops=[
            GoldenHopExpectation(
                hop_index=h.hop_index,
                repo=h.repo,
                tool_name=h.tool_name,
                status=h.status,
                trace_id=h.trace_id,
                span_id=h.span_id,
                parent_span_id=h.parent_span_id,
                openinference_span_kind=h.openinference_span_kind,
                discovered_tools=list(h.discovered_tools),
                violations=list(h.violations),
            )
            for h in report.hops
        ],
    )


async def export_golden_trace(
    output_path: Path | None = None,
    *,
    scenarios: Sequence[ScenarioName] = ALL_SCENARIOS,
    projects_root: Path | None = None,
    scratch_dir: Path | None = None,
) -> GoldenTraceBundle:
    """Record deterministic Golden Trace fixtures across canonical scenarios."""
    fixtures: list[GoldenScenarioFixture] = []
    for sc in scenarios:
        rep = await run_supervisor_chain(
            scenario=sc,
            payloads=_payloads_for_scenario(sc),
            projects_root=projects_root,
            scratch_dir=scratch_dir,
            short_circuit=True,
            live=False,
            deterministic_trace=True,
        )
        fixtures.append(_report_to_golden_fixture(rep))

    bundle = GoldenTraceBundle(scenarios=fixtures)
    if output_path is not None:
        resolved_out = output_path.resolve()
        resolved_out.parent.mkdir(parents=True, exist_ok=True)
        resolved_out.write_text(
            bundle.model_dump_json(indent=2) + "\n",
            encoding="utf-8",
        )
    return bundle


def _compare_golden_fixture(
    expected: GoldenScenarioFixture,
    actual: GoldenScenarioFixture,
) -> list[GoldenReplayMismatch]:
    mismatches: list[GoldenReplayMismatch] = []
    sc = expected.scenario
    top_fields = (
        "trace_id",
        "root_span_id",
        "overall_status",
        "short_circuited",
        "completed_hops",
        "total_tools_discovered",
        "disjoint_tool_namespace",
    )
    for fname in top_fields:
        exp_val = getattr(expected, fname)
        act_val = getattr(actual, fname)
        if exp_val != act_val:
            mismatches.append(
                GoldenReplayMismatch(
                    scenario=sc,
                    field=fname,
                    expected=exp_val,
                    actual=act_val,
                )
            )
    if len(expected.hops) != len(actual.hops):
        mismatches.append(
            GoldenReplayMismatch(
                scenario=sc,
                field="hops.length",
                expected=len(expected.hops),
                actual=len(actual.hops),
            )
        )
        return mismatches

    hop_fields = (
        "hop_index",
        "repo",
        "tool_name",
        "status",
        "trace_id",
        "span_id",
        "parent_span_id",
        "openinference_span_kind",
        "discovered_tools",
        "violations",
    )
    for idx, (e_hop, a_hop) in enumerate(zip(expected.hops, actual.hops, strict=True), start=1):
        for hfield in hop_fields:
            e_val = getattr(e_hop, hfield)
            a_val = getattr(a_hop, hfield)
            if e_val != a_val:
                mismatches.append(
                    GoldenReplayMismatch(
                        scenario=sc,
                        field=f"hops[{idx}].{hfield}",
                        expected=e_val,
                        actual=a_val,
                    )
                )
    return mismatches


def _build_canonical_expected_bundle() -> GoldenTraceBundle:
    """Build deterministic expected Golden Trace baselines from cluster manifest."""
    manifest = load_cluster_manifest()
    repo_tools: dict[HopRepo, list[str]] = {
        repo: list(manifest.repos[repo].mcp_tools)
        for repo, _ in HOP_ORDER
    }
    cumulative_tools: dict[int, int] = {}
    running = 0
    for idx, (repo, _) in enumerate(HOP_ORDER, start=1):
        running += len(repo_tools[repo])
        cumulative_tools[idx] = running

    expected_specs: list[
        tuple[ScenarioName, Literal["SAT", "UNSAT"], bool, int, int]
    ] = [("sat", "SAT", False, len(HOP_ORDER), manifest.total_disjoint_tools)]
    for idx, (repo, _) in enumerate(HOP_ORDER, start=1):
        sc_key = cast(ScenarioName, f"unsat-{repo.split('-')[0]}")
        expected_specs.append(
            (sc_key, "UNSAT", True, idx, cumulative_tools[idx])
        )

    fixtures: list[GoldenScenarioFixture] = []
    for sc, overall, short_circ, hop_cnt, tool_cnt in expected_specs:
        root_ctx = build_root_trace_context(sc, deterministic=True)
        hops: list[GoldenHopExpectation] = []
        for idx, (repo, tool_name) in enumerate(HOP_ORDER[:hop_cnt], start=1):
            hop_ctx = build_child_hop_context(root_ctx, idx, repo, tool_name, deterministic=True)
            h_status: Literal["SAT", "UNSAT"] = (
                "UNSAT" if (overall == "UNSAT" and idx == hop_cnt) else "SAT"
            )
            hops.append(
                GoldenHopExpectation(
                    hop_index=idx,
                    repo=repo,
                    tool_name=tool_name,
                    status=h_status,
                    trace_id=hop_ctx.trace_id,
                    span_id=hop_ctx.span_id,
                    parent_span_id=root_ctx.span_id,
                    openinference_span_kind="TOOL",
                    discovered_tools=repo_tools[repo],
                    violations=[],
                )
            )
        fixtures.append(
            GoldenScenarioFixture(
                scenario=sc,
                trace_id=root_ctx.trace_id,
                root_span_id=root_ctx.span_id,
                overall_status=overall,
                short_circuited=short_circ,
                completed_hops=hop_cnt,
                total_tools_discovered=tool_cnt,
                disjoint_tool_namespace=True,
                hops=hops,
            )
        )
    return GoldenTraceBundle(scenarios=fixtures)


async def replay_and_verify_golden_trace(
    golden: GoldenTraceBundle | Path | None = None,
    *,
    projects_root: Path | None = None,
    scratch_dir: Path | None = None,
) -> GoldenReplayReport:
    """Replay scenarios offline and verify byte-deterministic Golden Trace match."""
    check_exact_violations = True
    if isinstance(golden, GoldenTraceBundle):
        expected_bundle = golden
    elif isinstance(golden, Path):
        expected_bundle = GoldenTraceBundle.model_validate_json(golden.read_text(encoding="utf-8"))
    else:
        expected_bundle = _build_canonical_expected_bundle()
        check_exact_violations = False

    mismatches: list[GoldenReplayMismatch] = []
    for exp_fix in expected_bundle.scenarios:
        sc_name: ScenarioName = exp_fix.scenario if exp_fix.scenario in ALL_SCENARIOS else "sat"
        rep = await run_supervisor_chain(
            scenario=exp_fix.scenario,
            payloads=_payloads_for_scenario(sc_name),
            projects_root=projects_root,
            scratch_dir=scratch_dir,
            short_circuit=True,
            live=False,
            deterministic_trace=True,
        )
        act_fix = _report_to_golden_fixture(rep)
        if not check_exact_violations:
            for a_hop in act_fix.hops:
                if a_hop.status == "UNSAT" and not a_hop.violations:
                    mismatches.append(
                        GoldenReplayMismatch(
                            scenario=exp_fix.scenario,
                            field=f"hops[{a_hop.hop_index}].violations",
                            expected="non-empty violations",
                            actual=[],
                        )
                    )
                if a_hop.status == "SAT" and a_hop.violations:
                    mismatches.append(
                        GoldenReplayMismatch(
                            scenario=exp_fix.scenario,
                            field=f"hops[{a_hop.hop_index}].violations",
                            expected=[],
                            actual=a_hop.violations,
                        )
                    )
            normalized_hops = [
                GoldenHopExpectation(
                    hop_index=h.hop_index,
                    repo=h.repo,
                    tool_name=h.tool_name,
                    status=h.status,
                    trace_id=h.trace_id,
                    span_id=h.span_id,
                    parent_span_id=h.parent_span_id,
                    openinference_span_kind=h.openinference_span_kind,
                    discovered_tools=h.discovered_tools,
                    violations=[],
                )
                for h in act_fix.hops
            ]
            act_fix = GoldenScenarioFixture(
                scenario=act_fix.scenario,
                trace_id=act_fix.trace_id,
                root_span_id=act_fix.root_span_id,
                overall_status=act_fix.overall_status,
                short_circuited=act_fix.short_circuited,
                completed_hops=act_fix.completed_hops,
                total_tools_discovered=act_fix.total_tools_discovered,
                disjoint_tool_namespace=act_fix.disjoint_tool_namespace,
                hops=normalized_hops,
            )
        mismatches.extend(_compare_golden_fixture(exp_fix, act_fix))

    return GoldenReplayReport(
        passed=not mismatches,
        scenarios_verified=len(expected_bundle.scenarios),
        mismatches=mismatches,
    )


def _payloads_for_scenario(name: ScenarioName) -> dict[HopRepo, dict[str, Any]]:
    if name == "sat":
        return build_default_sat_payloads()
    mapping: dict[ScenarioName, HopRepo] = {
        "sat": "sandbox-init",
        "unsat-sandbox": "sandbox-init",
        "unsat-abstract": "abstract-ops",
        "unsat-interview": "interview-ops",
        "unsat-hostel": "hostel-ops",
        "unsat-logistics": "logistics-ops",
        "unsat-telemetry": "telemetry-ops",
        "unsat-fin": "fin-ops",
    }
    return build_unsat_payloads(mapping[name])


def _format_summary_line(report: OrchestrationReport) -> str:
    hop_tokens = [f"{h.repo}:{h.tool_name}={h.status}" for h in report.hops]
    chain_str = " -> ".join(hop_tokens)
    total_hops = len(HOP_ORDER)
    return (
        f"[{report.scenario}] overall={report.overall_status} "
        f"hops={report.completed_hops}/{total_hops} "
        f"tools={report.total_tools_discovered} "
        f"disjoint={report.disjoint_tool_namespace} "
        f"trace_id={report.trace_id} | {chain_str}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint running one or all FastMCP stdio Supervisor/Worker scenarios."""
    parser = argparse.ArgumentParser(
        description="Run cross-repo FastMCP stdio Supervisor/Worker Z3 chain."
    )
    parser.add_argument(
        "--scenario",
        choices=(
            "sat",
            "unsat-sandbox",
            "unsat-abstract",
            "unsat-interview",
            "unsat-hostel",
            "unsat-logistics",
            "unsat-telemetry",
            "unsat-fin",
            "all",
        ),
        default="sat",
        help="Verification scenario to execute across the 7-repo stdio chain.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "summary"),
        default="json",
        help="Output format: full 'json' or compact 'summary'.",
    )
    parser.add_argument(
        "--no-short-circuit",
        action="store_true",
        help="Continue executing downstream hops after an UNSAT verdict.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Use live PostgreSQL storage in hostel-ops instead of offline stub.",
    )
    parser.add_argument(
        "--projects-root",
        type=Path,
        default=None,
        help="Optional workspace parent directory containing the 7 repositories.",
    )
    parser.add_argument(
        "--record-golden",
        nargs="?",
        const="",
        default=None,
        help="Record deterministic Golden Trace bundle (optional output path).",
    )
    parser.add_argument(
        "--verify-golden",
        nargs="?",
        const="",
        default=None,
        help="Replay and verify Golden Trace bundle (optional fixture path).",
    )
    parser.add_argument(
        "--strict-exit",
        action="store_true",
        help="Return exit code 1 whenever any executed scenario is UNSAT.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    short_circuit = not bool(args.no_short_circuit)

    if args.record_golden is not None:
        out_path = Path(args.record_golden) if args.record_golden else None
        recorded = asyncio.run(
            export_golden_trace(
                output_path=out_path,
                projects_root=args.projects_root,
            )
        )
        if args.format == "summary":
            print(
                f"[golden-record] scenarios={len(recorded.scenarios)} "
                f"schema={recorded.schema_version}"
            )
        else:
            print(recorded.model_dump_json(indent=2))
        return 0

    if args.verify_golden is not None:
        golden_in: Path | None = Path(args.verify_golden) if args.verify_golden else None
        replay_rep = asyncio.run(
            replay_and_verify_golden_trace(
                golden=golden_in,
                projects_root=args.projects_root,
            )
        )
        if args.format == "summary":
            print(
                f"[golden-replay] passed={replay_rep.passed} "
                f"scenarios={replay_rep.scenarios_verified} "
                f"mismatches={len(replay_rep.mismatches)}"
            )
        else:
            print(replay_rep.model_dump_json(indent=2))
        return 0 if replay_rep.passed else 1

    scenarios: tuple[ScenarioName, ...]
    if args.scenario == "all":
        scenarios = ALL_SCENARIOS
    else:
        scenarios = (args.scenario,)

    reports: list[OrchestrationReport] = []
    for sc in scenarios:
        rep = asyncio.run(
            run_supervisor_chain(
                scenario=sc,
                payloads=_payloads_for_scenario(sc),
                projects_root=args.projects_root,
                short_circuit=short_circuit,
                live=bool(args.live),
            )
        )
        reports.append(rep)

    if args.format == "summary":
        for rep in reports:
            print(_format_summary_line(rep))
    elif len(reports) == 1:
        print(reports[0].model_dump_json(indent=2))
    else:
        bundle = [r.model_dump() for r in reports]
        print(json.dumps(bundle, indent=2))

    if args.strict_exit:
        return 0 if all(r.overall_status == "SAT" for r in reports) else 1

    for rep in reports:
        expected_status = "SAT" if rep.scenario == "sat" else "UNSAT"
        if rep.overall_status != expected_status:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
