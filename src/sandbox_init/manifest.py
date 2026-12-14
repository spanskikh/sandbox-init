"""Canonical cluster_manifest.json Pydantic v2 schema and Z3 verifier (CR-046)."""

from __future__ import annotations

import json
import os
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any, Literal

import z3
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

RepoRole = Literal["governance_hub", "orchestrator_mcp", "product_mcp"]
TierMode = Literal["ast_risk_budget", "full_cluster"]

_FALLBACK_MANIFEST_PATH = Path(__file__).resolve().parent / "_fallback_manifest.json"
_SEMVER_PATTERN = r"^\d+\.\d+\.\d+$"


class ExecutionTierSpec(BaseModel):
    """Deterministic test execution tier budget and selection contract."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str = Field(min_length=1)
    max_budget_ms: int | None = Field(default=None, ge=1)
    selection_mode: TierMode
    require_full_suite: bool = False


class RepoManifestEntry(BaseModel):
    """Strict metadata entry for one repository in cluster_manifest.json."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = Field(pattern=_SEMVER_PATTERN)
    role: RepoRole
    mcp_tools: tuple[str, ...] = Field(default_factory=tuple)
    offline_test_count: int = Field(ge=0)

    @field_validator("mcp_tools")
    @classmethod
    def _validate_mcp_tools(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in values):
            raise ValueError("mcp_tools entries must be non-empty strings")
        if len(values) != len(set(values)):
            raise ValueError("mcp_tools must not contain duplicates within a repo")
        if list(values) != sorted(values):
            raise ValueError("mcp_tools must be lexicographically sorted")
        return values


class RiskRegisterEntry(BaseModel):
    """FMEA-style Risk Register entry governing dynamic RPN prioritization."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    risk_id: str = Field(pattern=r"^RSK-\d{3}$")
    repo: str = Field(min_length=1)
    module_patterns: tuple[str, ...] = Field(min_length=1)
    tags: tuple[str, ...] = Field(default_factory=tuple)
    severity: int = Field(ge=1, le=10)
    occurrence: int = Field(ge=1, le=10)
    detection: int = Field(ge=1, le=10)
    rpn: int = Field(ge=1, le=1000)
    description: str = Field(min_length=1, max_length=160)

    @field_validator("module_patterns", "tags")
    @classmethod
    def _validate_nonempty_unique(
        cls, values: tuple[str, ...]
    ) -> tuple[str, ...]:
        """Ensure pattern and tag tuples are non-empty and duplicate-free."""
        if any(not item.strip() for item in values):
            raise ValueError("Pattern/tag entries must be non-empty strings")
        if len(values) != len(set(values)):
            raise ValueError("Pattern/tag entries must be unique")
        return values


class ClusterManifest(BaseModel):
    """Canonical machine-readable cluster SSoT manifest (CR-046 / CAPA-020)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = Field(pattern=_SEMVER_PATTERN)
    cluster_release: str = Field(min_length=1)
    repos: dict[str, RepoManifestEntry] = Field(min_length=1)
    redteam_families: tuple[str, ...] = Field(min_length=1)
    redteam_cases: int = Field(ge=1)
    uat_scenarios: tuple[str, ...] = Field(min_length=1)
    golden_scenarios: tuple[str, ...] = Field(min_length=1)
    total_disjoint_tools: int = Field(ge=0)
    total_offline_tests: int = Field(ge=0)
    execution_tiers: dict[str, ExecutionTierSpec] | None = None
    risk_register: tuple[RiskRegisterEntry, ...] = Field(default_factory=tuple)

    @field_validator("redteam_families", "uat_scenarios", "golden_scenarios")
    @classmethod
    def _validate_unique_nonempty(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in values):
            raise ValueError("Sequence entries must be non-empty strings")
        if len(values) != len(set(values)):
            raise ValueError("Sequence entries must be unique")
        return values

    def all_mcp_tools(self) -> tuple[str, ...]:
        """Return sorted tuple of all FastMCP tools across all repos."""
        collected = [
            tool
            for repo_name in sorted(self.repos)
            for tool in self.repos[repo_name].mcp_tools
        ]
        return tuple(sorted(collected))

    def product_repos(self) -> tuple[str, ...]:
        """Return sorted tuple of non-governance product/orchestrator repos."""
        return tuple(
            repo_name
            for repo_name in sorted(self.repos)
            if self.repos[repo_name].role != "governance_hub"
        )

    def version_overrides(self, base_version: str = "1.0.0") -> dict[str, str]:
        """Return sorted mapping of repos whose version differs from base_version."""
        return {
            repo_name: self.repos[repo_name].version
            for repo_name in sorted(self.repos)
            if self.repos[repo_name].version != base_version
        }


class ManifestVerificationResult(BaseModel):
    """Deterministic Z3 verification verdict for a ClusterManifest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    z3_status: Literal["SAT", "UNSAT"]
    unsat_core: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)
    total_disjoint_tools: int = Field(ge=0)
    total_offline_tests: int = Field(ge=0)
    execution_tiers: dict[str, ExecutionTierSpec] | None = None
    repo_count: int = Field(ge=0)


def verify_manifest_z3(manifest: ClusterManifest) -> ManifestVerificationResult:
    """Prove tool sum, pairwise tool disjointness, and test sum via Z3 SMT."""
    sorted_names = sorted(manifest.repos)
    tool_counts = [len(manifest.repos[name].mcp_tools) for name in sorted_names]
    test_counts = [manifest.repos[name].offline_test_count for name in sorted_names]
    all_tools = [
        tool for name in sorted_names for tool in manifest.repos[name].mcp_tools
    ]
    tool_freq = Counter(all_tools)

    invariants: list[tuple[str, Any, str]] = [
        (
            "inv_tool_sum_exact",
            z3.Sum([z3.IntVal(c) for c in tool_counts])
            == z3.IntVal(manifest.total_disjoint_tools),
            (
                f"Sum of repo mcp_tools ({sum(tool_counts)}) != "
                f"total_disjoint_tools ({manifest.total_disjoint_tools})"
            ),
        ),
        (
            "inv_unique_tool_count",
            z3.IntVal(len(tool_freq)) == z3.IntVal(manifest.total_disjoint_tools),
            (
                f"Unique tool count ({len(tool_freq)}) != "
                f"total_disjoint_tools ({manifest.total_disjoint_tools})"
            ),
        ),
        (
            "inv_test_sum_exact",
            z3.Sum([z3.IntVal(c) for c in test_counts])
            == z3.IntVal(manifest.total_offline_tests),
            (
                f"Sum of offline_test_count ({sum(test_counts)}) != "
                f"total_offline_tests ({manifest.total_offline_tests})"
            ),
        ),
        (
            "inv_redteam_case_floor",
            z3.IntVal(manifest.redteam_cases)
            >= z3.IntVal(len(manifest.redteam_families)),
            (
                f"redteam_cases ({manifest.redteam_cases}) < "
                f"redteam_families ({len(manifest.redteam_families)})"
            ),
        ),
    ]

    for tool_name in sorted(tool_freq):
        freq = tool_freq[tool_name]
        invariants.append(
            (
                f"inv_tool_disjoint_{tool_name}",
                z3.IntVal(freq) == z3.IntVal(1),
                f"Duplicate MCP tool '{tool_name}' appears in {freq} repos",
            )
        )

    if manifest.execution_tiers is not None:
        tiers = manifest.execution_tiers
        required_tiers = ("tier-1", "tier-2", "tier-3")
        has_all = all(k in tiers for k in required_tiers)
        invariants.append(
            (
                "inv_tier_keys_present",
                z3.BoolVal(has_all),
                "execution_tiers must declare tier-1, tier-2, and tier-3",
            )
        )
        if has_all:
            t1 = tiers["tier-1"]
            t2 = tiers["tier-2"]
            t3 = tiers["tier-3"]
            b1 = t1.max_budget_ms
            b2 = t2.max_budget_ms
            order_expr = (
                z3.And(
                    z3.IntVal(0) < z3.IntVal(b1),
                    z3.IntVal(b1) < z3.IntVal(b2),
                )
                if b1 is not None and b2 is not None
                else z3.BoolVal(False)
            )
            invariants.append(
                (
                    "inv_tier_budget_order",
                    order_expr,
                    f"Invalid tier budgets: tier-1={b1}, tier-2={b2}",
                )
            )
            t3_ok = (
                t3.require_full_suite is True
                and t3.selection_mode == "full_cluster"
                and t3.max_budget_ms is None
            )
            invariants.append(
                (
                    "inv_tier3_full_suite",
                    z3.BoolVal(t3_ok),
                    "tier-3 must require_full_suite with full_cluster and null budget",
                )
            )

    if manifest.risk_register:
        # INVARIANT: Risk IDs must be unique, RPN = S*O*D, and repo known.
        risk_ids = [entry.risk_id for entry in manifest.risk_register]
        invariants.append(
            (
                "inv_risk_ids_unique",
                z3.BoolVal(len(risk_ids) == len(set(risk_ids))),
                f"Duplicate risk_id detected in risk_register: {risk_ids}",
            )
        )
        for entry in sorted(manifest.risk_register, key=lambda e: e.risk_id):
            expected_rpn = entry.severity * entry.occurrence * entry.detection
            invariants.append(
                (
                    f"inv_risk_rpn_exact_{entry.risk_id}",
                    (
                        z3.IntVal(entry.severity)
                        * z3.IntVal(entry.occurrence)
                        * z3.IntVal(entry.detection)
                        == z3.IntVal(entry.rpn)
                    ),
                    (
                        f"Risk {entry.risk_id} rpn={entry.rpn} != "
                        f"S*O*D={expected_rpn}"
                    ),
                )
            )
            repo_known = entry.repo == "*" or entry.repo in manifest.repos
            invariants.append(
                (
                    f"inv_risk_repo_known_{entry.risk_id}",
                    z3.BoolVal(repo_known),
                    (
                        f"Risk {entry.risk_id} references unknown repo "
                        f"{entry.repo!r}"
                    ),
                )
            )

    solver = z3.Solver()
    solver.set(unsat_core=True)
    atom_map: dict[str, z3.BoolRef] = {}
    reason_map: dict[str, str] = {}
    for label, expr, reason in invariants:
        atom = z3.Bool(label)
        atom_map[label] = atom
        reason_map[label] = reason
        solver.add(z3.Implies(atom, expr))

    active = set(atom_map)
    cores: list[str] = []
    while active:
        assumptions = [atom_map[lbl] for lbl in sorted(active)]
        if solver.check(*assumptions) == z3.sat:
            break
        raw_core = sorted(str(c) for c in solver.unsat_core())
        if not raw_core:
            break
        for lbl in raw_core:
            if lbl not in cores:
                cores.append(lbl)
            active.discard(lbl)

    sorted_cores = sorted(cores)
    violations = sorted(reason_map[lbl] for lbl in sorted_cores if lbl in reason_map)
    passed = not sorted_cores
    return ManifestVerificationResult(
        passed=passed,
        z3_status="SAT" if passed else "UNSAT",
        unsat_core=sorted_cores,
        violations=violations,
        total_disjoint_tools=manifest.total_disjoint_tools,
        total_offline_tests=manifest.total_offline_tests,
        repo_count=len(manifest.repos),
    )


def resolve_manifest_path(
    manifest_path: Path | str | None = None,
    *,
    prefer_sibling: bool = True,
) -> Path:
    """Resolve canonical cluster_manifest.json with standalone fallback."""
    if manifest_path is not None and str(manifest_path).strip():
        return Path(manifest_path).expanduser().resolve()

    env_path = os.environ.get("CLUSTER_MANIFEST_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()

    if prefer_sibling:
        sibling = (
            Path(__file__).resolve().parents[2].parent
            / "spanskikh"
            / "cluster_manifest.json"
        )
        if sibling.is_file():
            return sibling

    return _FALLBACK_MANIFEST_PATH


def load_cluster_manifest(
    manifest_path: Path | str | None = None,
    *,
    prefer_sibling: bool = True,
    verify: bool = True,
) -> ClusterManifest:
    """Load, schema-validate, and optionally Z3-verify cluster_manifest.json."""
    resolved = resolve_manifest_path(manifest_path, prefer_sibling=prefer_sibling)
    raw_text = resolved.read_text(encoding="utf-8")
    payload = json.loads(raw_text)
    manifest = ClusterManifest.model_validate(payload)
    if verify:
        verdict = verify_manifest_z3(manifest)
        if not verdict.passed:
            joined = "; ".join(verdict.violations)
            raise ValueError(f"Z3 manifest verification failed: {joined}")
    return manifest


def get_fallback_manifest_path() -> Path:
    """Return path to the packaged standalone fallback manifest JSON."""
    return _FALLBACK_MANIFEST_PATH


def verify_cluster_manifest_file(
    manifest_path: Path | str | None = None,
    *,
    projects_root: Path | None = None,
    check_siblings: bool = True,
) -> dict[str, Any]:
    """Validate manifest schema, Z3 invariants, and optional sibling versions."""
    resolved = resolve_manifest_path(manifest_path, prefer_sibling=True)
    manifest_name = resolved.name

    if not resolved.is_file():
        return {
            "cluster_release": None,
            "manifest_name": manifest_name,
            "passed": False,
            "repo_count": 0,
            "schema_valid": False,
            "sibling_repos_checked": [],
            "total_disjoint_tools": None,
            "total_offline_tests": None,
            "unsat_core": [],
            "violations": [f"Manifest file not found: {manifest_name}"],
            "z3_status": "ERROR",
        }

    try:
        raw_payload = json.loads(resolved.read_text(encoding="utf-8"))
        manifest = ClusterManifest.model_validate(raw_payload)
    except (json.JSONDecodeError, ValidationError, ValueError) as exc:
        return {
            "cluster_release": None,
            "manifest_name": manifest_name,
            "passed": False,
            "repo_count": 0,
            "schema_valid": False,
            "sibling_repos_checked": [],
            "total_disjoint_tools": None,
            "total_offline_tests": None,
            "unsat_core": [],
            "violations": [f"Schema validation error: {type(exc).__name__}"],
            "z3_status": "ERROR",
        }

    verdict = verify_manifest_z3(manifest)
    violations = list(verdict.violations)
    siblings_checked: list[str] = []

    if check_siblings:
        root_dir = (
            projects_root.resolve()
            if projects_root is not None
            else Path(__file__).resolve().parents[2].parent
        )
        for repo_name in sorted(manifest.repos):
            pyproj = root_dir / repo_name / "pyproject.toml"
            if not pyproj.is_file():
                continue
            siblings_checked.append(repo_name)
            meta = tomllib.loads(pyproj.read_text(encoding="utf-8"))
            actual_ver = str(meta.get("project", {}).get("version", ""))
            expected_ver = manifest.repos[repo_name].version
            if actual_ver != expected_ver:
                violations.append(
                    f"Sibling version drift in {repo_name}: "
                    f"pyproject={actual_ver} != manifest={expected_ver}"
                )

    sorted_violations = sorted(violations)
    passed = verdict.passed and not sorted_violations
    return {
        "cluster_release": manifest.cluster_release,
        "manifest_name": manifest_name,
        "passed": passed,
        "repo_count": verdict.repo_count,
        "schema_valid": True,
        "sibling_repos_checked": sorted(siblings_checked),
        "total_disjoint_tools": verdict.total_disjoint_tools,
        "total_offline_tests": verdict.total_offline_tests,
        "unsat_core": verdict.unsat_core,
        "violations": sorted_violations,
        "z3_status": verdict.z3_status,
    }
