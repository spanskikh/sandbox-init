"""Declarative State-Chart + RBAC engine with Z3 verification and Mermaid."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import z3
from pydantic import BaseModel, ConfigDict, Field, model_validator

try:
    import yaml as _yaml_mod
except ImportError:  # pragma: no cover - optional in minimal CI envs
    _yaml_mod = None

_SHA256_HEADER_RE = re.compile(r"^%%\s+sha256:\s+([0-9a-f]{64})$")
_MAX_MERMAID_LINE = 85


class WorkflowState(BaseModel):
    """Single declared state inside a declarative workflow state-chart."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=128)
    description: str = ""


class RoleDefinition(BaseModel):
    """RBAC role declaration and its granted action permissions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=128)
    permissions: list[str] = Field(default_factory=list)


class WorkflowTransition(BaseModel):
    """Directed state transition guarded by RBAC allowed_roles."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64)
    source: str = Field(min_length=1, max_length=64)
    target: str = Field(min_length=1, max_length=64)
    action: str = Field(min_length=1, max_length=64)
    allowed_roles: list[str] = Field(min_length=1)
    guard: str = ""


class MasterDataEntry(BaseModel):
    """Immutable master-data catalog item exposed to the thin workflow UI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64)
    category: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=256)
    active: bool = True


class WorkflowRbacSpec(BaseModel):
    """Strict declarative State-Chart + RBAC specification contract."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow_id: str = Field(min_length=1, max_length=64)
    version: str = Field(default="1.0.0", min_length=1, max_length=32)
    states: list[WorkflowState] = Field(min_length=1)
    initial_state: str = Field(min_length=1, max_length=64)
    terminal_states: list[str] = Field(min_length=1)
    roles: list[RoleDefinition] = Field(min_length=1)
    transitions: list[WorkflowTransition] = Field(min_length=1)
    master_data: list[MasterDataEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_structural_invariants(self) -> WorkflowRbacSpec:
        """Validate unique IDs and initial/terminal state references."""
        sections: tuple[tuple[str, list[str]], ...] = (
            ("states", [item.id for item in self.states]),
            ("roles", [item.id for item in self.roles]),
            ("transitions", [item.id for item in self.transitions]),
            ("master_data", [item.id for item in self.master_data]),
        )
        for section_name, ids in sections:
            seen: set[str] = set()
            for item_id in ids:
                if item_id in seen:
                    msg = f"Duplicate id {item_id!r} in {section_name}"
                    raise ValueError(msg)
                seen.add(item_id)

        state_ids = {item.id for item in self.states}
        if self.initial_state not in state_ids:
            msg = f"Unknown initial_state {self.initial_state!r}"
            raise ValueError(msg)
        for term in self.terminal_states:
            if term not in state_ids:
                msg = f"Unknown terminal_state {term!r}"
                raise ValueError(msg)
        return self


class WorkflowVerificationResult(BaseModel):
    """Z3 SMT verification verdict with peeled unsat_cores and violations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sat: bool
    unsat_cores: list[list[str]] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


class MermaidDriftResult(BaseModel):
    """Comparison result between compiled and existing Mermaid diagrams."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    drifted: bool
    expected_sha256: str
    actual_sha256: str | None
    diff_summary: str


def _parse_scalar(raw: str) -> Any:
    """Parse a simple YAML scalar value without external dependencies."""
    val = raw.strip()
    if val in {"true", "True"}:
        return True
    if val in {"false", "False"}:
        return False
    if val in {"null", "None", "~", ""}:
        return None
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(",")]
    if (val.startswith('"') and val.endswith('"')) or (
        val.startswith("'") and val.endswith("'")
    ):
        return val[1:-1]
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    if re.fullmatch(r"-?\d+\.\d+", val):
        return float(val)
    return val


def _parse_yaml_fallback(text: str) -> dict[str, Any]:
    """Minimal stdlib YAML subset parser used when PyYAML is unavailable."""
    lines = [
        line.rstrip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    idx = 0

    def _indent(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    def _parse_block(min_indent: int) -> Any:
        nonlocal idx
        if idx >= len(lines):
            return {}
        if lines[idx].lstrip().startswith("- "):
            return _parse_list(min_indent)
        return _parse_mapping(min_indent)

    def _parse_list(list_indent: int) -> list[Any]:
        nonlocal idx
        items: list[Any] = []
        while idx < len(lines):
            line = lines[idx]
            ind = _indent(line)
            if ind < list_indent or not line.lstrip().startswith("- "):
                break
            rest = line.lstrip()[2:].strip()
            idx += 1
            if not rest:
                items.append(_parse_block(ind + 2))
            elif ":" in rest and not (
                rest.startswith('"') or rest.startswith("'")
            ):
                key, _, val = rest.partition(":")
                entry: dict[str, Any] = {}
                val_s = val.strip()
                if val_s:
                    entry[key.strip()] = _parse_scalar(val_s)
                else:
                    entry[key.strip()] = _parse_block(ind + 4)
                while idx < len(lines) and _indent(lines[idx]) > ind:
                    sub = lines[idx]
                    skey, _, sval = sub.strip().partition(":")
                    sval_s = sval.strip()
                    idx += 1
                    if sval_s:
                        entry[skey.strip()] = _parse_scalar(sval_s)
                    else:
                        entry[skey.strip()] = _parse_block(_indent(sub) + 2)
                items.append(entry)
            else:
                items.append(_parse_scalar(rest))
        return items

    def _parse_mapping(map_indent: int) -> dict[str, Any]:
        nonlocal idx
        out: dict[str, Any] = {}
        while idx < len(lines):
            line = lines[idx]
            ind = _indent(line)
            if ind < map_indent or line.lstrip().startswith("- "):
                break
            key, _, val = line.strip().partition(":")
            val_s = val.strip()
            idx += 1
            if val_s:
                out[key.strip()] = _parse_scalar(val_s)
            elif idx < len(lines) and _indent(lines[idx]) > ind:
                out[key.strip()] = _parse_block(_indent(lines[idx]))
            else:
                out[key.strip()] = None
        return out

    parsed = _parse_block(0)
    if not isinstance(parsed, dict):
        msg = "Workflow specification root must be a mapping"
        raise ValueError(msg)
    return parsed


def _parse_spec_text(text: str) -> dict[str, Any]:
    """Decode JSON or YAML text into a Python dictionary."""
    stripped = text.strip()
    if not stripped:
        msg = "Workflow specification content is empty"
        raise ValueError(msg)
    try:
        loaded_json = json.loads(stripped)
    except json.JSONDecodeError:
        loaded_json = None
    if isinstance(loaded_json, dict):
        return loaded_json

    if _yaml_mod is not None:
        loaded_yaml = _yaml_mod.safe_load(stripped)
        if not isinstance(loaded_yaml, dict):
            msg = "Workflow specification root must be a mapping"
            raise ValueError(msg)
        return dict(loaded_yaml)
    return _parse_yaml_fallback(stripped)


def load_workflow_spec(
    source: Path | str | Mapping[str, Any],
) -> WorkflowRbacSpec:
    """Load and validate a WorkflowRbacSpec from a mapping, YAML, or JSON.

    Args:
        source: Mapping payload, file path, or raw YAML/JSON text.

    Returns:
        Validated immutable WorkflowRbacSpec instance.

    Raises:
        FileNotFoundError: If a Path source does not exist.
        ValueError: If decoded payload is not a valid mapping.
    """
    if isinstance(source, Mapping):
        return WorkflowRbacSpec.model_validate(dict(source))

    if isinstance(source, Path):
        if not source.is_file():
            msg = f"Workflow spec file not found: {source}"
            raise FileNotFoundError(msg)
        raw_text = source.read_text(encoding="utf-8")
        return WorkflowRbacSpec.model_validate(_parse_spec_text(raw_text))

    candidate = Path(source)
    if "\n" not in source and not source.lstrip().startswith("{"):
        if candidate.is_file():
            raw_text = candidate.read_text(encoding="utf-8")
            return WorkflowRbacSpec.model_validate(_parse_spec_text(raw_text))
    return WorkflowRbacSpec.model_validate(_parse_spec_text(source))


def _is_role_permitted(
    role_def: RoleDefinition | None,
    action: str,
) -> bool:
    """Check whether a declared role's permissions cover the given action."""
    if role_def is None:
        return False
    if not role_def.permissions:
        return True
    return action in role_def.permissions or "*" in role_def.permissions


def _build_base_constraints(
    spec: WorkflowRbacSpec,
) -> tuple[list[z3.ExprRef], dict[str, tuple[z3.ExprRef, str]]]:
    """Build Z3 reachability, RBAC, and terminal integrity constraints."""
    base_exprs: list[z3.ExprRef] = []
    tracked: dict[str, tuple[z3.ExprRef, str]] = {}

    state_ids = [st.id for st in spec.states]
    state_set = set(state_ids)
    terminal_set = set(spec.terminal_states)
    role_map = {r.id: r for r in spec.roles}
    max_step = max(len(state_ids) - 1, 0)

    # INVARIANT: WF-INV-01 encodes bounded BFS reachability in Z3 Bool vars.
    reach: list[dict[str, z3.BoolRef]] = [
        {sid: z3.Bool(f"reach_{step}_{sid}") for sid in state_ids}
        for step in range(max_step + 1)
    ]
    for sid in state_ids:
        is_init = z3.BoolVal(sid == spec.initial_state)
        base_exprs.append(reach[0][sid] == is_init)

    predecessors: dict[str, list[str]] = {sid: [] for sid in state_ids}
    for tx in spec.transitions:
        if tx.source in state_set and tx.target in state_set:
            if tx.source not in predecessors[tx.target]:
                predecessors[tx.target].append(tx.source)

    for step in range(1, max_step + 1):
        for sid in state_ids:
            prev_options: list[z3.ExprRef] = [reach[step - 1][sid]]
            for src in predecessors[sid]:
                prev_options.append(reach[step - 1][src])
            base_exprs.append(reach[step][sid] == z3.Or(*prev_options))

    for sid in state_ids:
        label = f"WF-INV-01:reach:{sid}"
        msg = f"WF-INV-01: state {sid!r} is unreachable from initial state"
        tracked[label] = (reach[max_step][sid], msg)

    # INVARIANT: WF-INV-02 verifies declared roles and action permissions.
    for tx in spec.transitions:
        for idx, rid in enumerate(tx.allowed_roles):
            r_def = role_map.get(rid)
            r_decl = z3.Bool(f"rbac_decl_{tx.id}_{idx}_{rid}")
            r_perm = z3.Bool(f"rbac_perm_{tx.id}_{idx}_{rid}")
            base_exprs.append(r_decl == z3.BoolVal(r_def is not None))
            base_exprs.append(
                r_perm == z3.BoolVal(_is_role_permitted(r_def, tx.action))
            )
            decl_lbl = f"WF-INV-02:role_declared:{tx.id}:{rid}"
            tracked[decl_lbl] = (
                r_decl,
                f"WF-INV-02: transition {tx.id!r} references unknown {rid!r}",
            )
            perm_lbl = f"WF-INV-02:role_permission:{tx.id}:{rid}"
            tracked[perm_lbl] = (
                z3.Implies(r_decl, r_perm),
                f"WF-INV-02: role {rid!r} lacks permission {tx.action!r}",
            )

    # INVARIANT: WF-INV-03 enforces declared endpoints and terminal stability.
    for tx in spec.transitions:
        src_ok = z3.Bool(f"tx_src_{tx.id}")
        tgt_ok = z3.Bool(f"tx_tgt_{tx.id}")
        not_term = z3.Bool(f"tx_not_term_{tx.id}")
        base_exprs.append(src_ok == z3.BoolVal(tx.source in state_set))
        base_exprs.append(tgt_ok == z3.BoolVal(tx.target in state_set))
        base_exprs.append(not_term == z3.BoolVal(tx.source not in terminal_set))

        tracked[f"WF-INV-03:source:{tx.id}"] = (
            src_ok,
            f"WF-INV-03: transition {tx.id!r} unknown source {tx.source!r}",
        )
        tracked[f"WF-INV-03:target:{tx.id}"] = (
            tgt_ok,
            f"WF-INV-03: transition {tx.id!r} unknown target {tx.target!r}",
        )
        tracked[f"WF-INV-03:terminal:{tx.id}"] = (
            not_term,
            f"WF-INV-03: transition {tx.id!r} exits terminal {tx.source!r}",
        )

    return base_exprs, tracked


def verify_workflow_z3(
    spec: WorkflowRbacSpec,
    *,
    role: str | None = None,
    transition_id: str | None = None,
) -> WorkflowVerificationResult:
    """Formally verify WF-INV-01..03 via Z3 SMT with unsat_core peeling.

    Args:
        spec: Validated declarative WorkflowRbacSpec.
        role: Optional role ID for dynamic transition authorization query.
        transition_id: Optional transition ID for dynamic RBAC proof.

    Returns:
        WorkflowVerificationResult containing SAT status, peeled unsat_cores,
        and human-readable violation descriptions.
    """
    base_exprs, tracked = _build_base_constraints(spec)

    if role is not None or transition_id is not None:
        role_map = {r.id: r for r in spec.roles}
        tx_map = {t.id: t for t in spec.transitions}
        tx_obj = tx_map.get(transition_id or "")
        tx_exists = z3.Bool("query_tx_exists")
        base_exprs.append(tx_exists == z3.BoolVal(tx_obj is not None))
        tracked[f"WF-INV-02:query_tx:{transition_id}"] = (
            tx_exists,
            f"WF-INV-02: unknown transition {transition_id!r}",
        )
        if tx_obj is not None and role is not None:
            r_def = role_map.get(role)
            allowed = (
                r_def is not None
                and role in tx_obj.allowed_roles
                and _is_role_permitted(r_def, tx_obj.action)
            )
            q_auth = z3.Bool("query_role_authorized")
            base_exprs.append(q_auth == z3.BoolVal(allowed))
            tracked[f"WF-INV-02:query_auth:{role}:{tx_obj.id}"] = (
                q_auth,
                f"WF-INV-02: role {role!r} forbidden for {tx_obj.id!r}",
            )

    remaining_labels = sorted(tracked)
    peeled_cores: list[list[str]] = []
    violations: list[str] = []

    # NOTE: Peel failing tracked assumptions iteratively to surface all cores.
    while remaining_labels:
        solver = z3.Solver()
        solver.set(unsat_core=True)
        for expr in base_exprs:
            solver.add(expr)
        for label in remaining_labels:
            solver.assert_and_track(tracked[label][0], label)
        if solver.check() == z3.sat:
            break
        raw_core = sorted(str(item) for item in solver.unsat_core())
        if not raw_core:
            raw_core = [remaining_labels[0]]
        peeled_cores.append(raw_core)
        for lbl in raw_core:
            if lbl in tracked:
                msg = tracked[lbl][1]
                if msg not in violations:
                    violations.append(msg)
        core_set = set(raw_core)
        remaining_labels = [
            lbl for lbl in remaining_labels if lbl not in core_set
        ]

    return WorkflowVerificationResult(
        sat=len(peeled_cores) == 0,
        unsat_cores=peeled_cores,
        violations=violations,
    )


def _spec_canonical_sha256(spec: WorkflowRbacSpec) -> str:
    """Return deterministic SHA-256 hex digest of canonical JSON spec."""
    canonical = json.dumps(
        spec.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _format_transition_line(tx: WorkflowTransition) -> str:
    """Format a Mermaid transition line capped strictly at 85 characters."""
    roles_tag = ",".join(sorted(tx.allowed_roles))
    full = f"{tx.source} --> {tx.target} : {tx.action} [{roles_tag}]"
    if len(full) <= _MAX_MERMAID_LINE:
        return full
    compact = f"{tx.source} --> {tx.target} : {tx.action}"
    if len(compact) <= _MAX_MERMAID_LINE:
        return compact
    return compact[:_MAX_MERMAID_LINE]


def compile_mermaid(spec: WorkflowRbacSpec) -> str:
    """Compile a WorkflowRbacSpec into deterministic Mermaid stateDiagram-v2.

    Args:
        spec: Validated WorkflowRbacSpec instance.

    Returns:
        Deterministic Mermaid diagram string prefixed with SHA-256 header
        and every line bounded to <= 85 characters.
    """
    digest = _spec_canonical_sha256(spec)
    lines: list[str] = [
        f"%% sha256: {digest}",
        "stateDiagram-v2",
        f"[*] --> {spec.initial_state}"[:_MAX_MERMAID_LINE],
    ]
    ordered_tx = sorted(
        spec.transitions,
        key=lambda t: (t.source, t.target, t.action, t.id),
    )
    for tx in ordered_tx:
        lines.append(_format_transition_line(tx))
    for term in sorted(set(spec.terminal_states)):
        lines.append(f"{term} --> [*]"[:_MAX_MERMAID_LINE])
    return "\n".join(lines)


def check_mermaid_drift(
    spec: WorkflowRbacSpec,
    existing: str | Path,
) -> MermaidDriftResult:
    """Detect SHA-256 or content drift between spec and existing Mermaid text.

    Args:
        spec: Canonical WorkflowRbacSpec instance.
        existing: Existing Mermaid diagram text or Path to a .mmd file.

    Returns:
        MermaidDriftResult reporting drift status, hashes, and diff summary.
    """
    expected_text = compile_mermaid(spec)
    expected_sha = _spec_canonical_sha256(spec)
    existing_text = (
        existing.read_text(encoding="utf-8")
        if isinstance(existing, Path)
        else existing
    )

    first_line = existing_text.splitlines()[0] if existing_text else ""
    header_match = _SHA256_HEADER_RE.match(first_line)
    actual_sha = header_match.group(1) if header_match else None

    if existing_text == expected_text and actual_sha == expected_sha:
        return MermaidDriftResult(
            drifted=False,
            expected_sha256=expected_sha,
            actual_sha256=actual_sha,
            diff_summary="",
        )

    diff_lines = list(
        difflib.unified_diff(
            expected_text.splitlines(),
            existing_text.splitlines(),
            fromfile="expected.mmd",
            tofile="actual.mmd",
            lineterm="",
        )
    )
    summary = "\n".join(diff_lines) if diff_lines else "Whitespace or SHA mismatch"
    return MermaidDriftResult(
        drifted=True,
        expected_sha256=expected_sha,
        actual_sha256=actual_sha,
        diff_summary=summary,
    )
