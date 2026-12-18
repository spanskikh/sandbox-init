"""Z3 SMT pre-flight verifier for rootless SandboxPolicy isolation invariants.

Enforces rootless execution, read-only host mounts, zero-network isolation,
QF_LIA resource/ulimit caps, and pinned stdio MCP server supply-chain rules.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import z3
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

__all__ = [
    "MountSpec",
    "UlimitCaps",
    "McpServerPin",
    "SandboxPolicy",
    "SandboxPolicyVerdict",
    "SandboxEscapeCaseResult",
    "SandboxEscapeReport",
    "SandboxPolicyViolationError",
    "load_sandbox_policy",
    "verify_sandbox_policy",
    "enforce_sandbox_preflight",
    "run_sandbox_escape_suite",
    "main",
]

MAX_PIDS_LIMIT = 1024
MAX_NOFILE = 4096
MAX_CPU_SECONDS = 3600
MAX_MEMORY_MB = 8192
MAX_FSIZE_MB = 1024
MAX_TMPFS_MB = 2048
DEFAULT_SOLVER_TIMEOUT_MS = 5000

_LOWER_HEX_40_RE = re.compile(r"^[0-9a-f]{40}$")
_DEFAULT_PIN_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"

_FORBIDDEN_HOST_PREFIXES: tuple[str, ...] = (
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    "/root",
    "/boot",
    "/var/run",
    "/run",
)

_FORBIDDEN_DOTDIRS: frozenset[str] = frozenset(
    {
        ".ssh",
        ".gnupg",
        ".aws",
        ".gemini",
        ".config",
        ".kube",
        ".docker",
    }
)

_FORBIDDEN_SOCKET_NAMES: frozenset[str] = frozenset(
    {
        "docker.sock",
        "podman.sock",
        "containerd.sock",
        "crio.sock",
    }
)


def _require_non_blank(value: str, field_name: str) -> str:
    """Validate that a string contains at least one non-whitespace character.

    Args:
        value: Candidate string value.
        field_name: Name of the field for error diagnostics.

    Returns:
        Original unmodified string value.

    Raises:
        ValueError: If the string is empty or whitespace-only.
    """
    if value.strip() == "":
        raise ValueError(f"{field_name} must not be blank or whitespace-only")
    return value


class MountSpec(BaseModel):
    """Host-to-container bind mount declaration for sandbox pre-flight checks."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    host_path: StrictStr
    container_path: StrictStr
    read_only: StrictBool = True

    @field_validator("host_path")
    @classmethod
    def _validate_host_path(cls, value: str) -> str:
        """Ensure host_path is non-blank while deferring isolation to Z3."""
        return _require_non_blank(value, "host_path")

    @field_validator("container_path")
    @classmethod
    def _validate_container_path(cls, value: str) -> str:
        """Ensure container_path is non-blank while deferring isolation to Z3."""
        return _require_non_blank(value, "container_path")


class UlimitCaps(BaseModel):
    """Kernel resource ulimit ceilings verified via Z3 QF_LIA arithmetic."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    nofile: StrictInt = 256
    nproc: StrictInt = 64
    cpu_seconds: StrictInt = 30
    memory_mb: StrictInt = 512
    fsize_mb: StrictInt = 64


class McpServerPin(BaseModel):
    """Supply-chain pin for an MCP server exposed inside the sandbox."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    server_name: StrictStr
    commit_sha: StrictStr
    transport: StrictStr = "stdio"

    @field_validator("server_name")
    @classmethod
    def _validate_server_name(cls, value: str) -> str:
        """Ensure server_name is non-blank."""
        return _require_non_blank(value, "server_name")

    @field_validator("commit_sha")
    @classmethod
    def _validate_commit_sha(cls, value: str) -> str:
        """Ensure commit_sha is non-blank while deferring pinning check to Z3."""
        return _require_non_blank(value, "commit_sha")

    @field_validator("transport")
    @classmethod
    def _validate_transport(cls, value: str) -> str:
        """Ensure transport is non-blank while deferring stdio check to Z3."""
        return _require_non_blank(value, "transport")


class SandboxPolicy(BaseModel):
    """Frozen rootless sandbox execution policy verified by Z3 before launch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    uid: StrictInt = 1000
    gid: StrictInt = 1000
    privileged: StrictBool = False
    allow_privilege_escalation: StrictBool = False
    drop_all_capabilities: StrictBool = True
    added_capabilities: list[StrictStr] = Field(default_factory=list)
    read_only_rootfs: StrictBool = True
    network_mode: StrictStr = "none"
    pids_limit: StrictInt = 64
    writable_tmpfs_mb: StrictInt = 64
    ulimits: UlimitCaps = Field(default_factory=UlimitCaps)
    mounts: list[MountSpec] = Field(default_factory=list)
    mcp_servers: list[McpServerPin] = Field(default_factory=list)
    solver_timeout_ms: StrictInt = Field(default=DEFAULT_SOLVER_TIMEOUT_MS, gt=0)

    @field_validator("network_mode")
    @classmethod
    def _validate_network_mode(cls, value: str) -> str:
        """Ensure network_mode is non-blank while deferring isolation to Z3."""
        return _require_non_blank(value, "network_mode")

    @field_validator("added_capabilities")
    @classmethod
    def _validate_added_capabilities(cls, value: list[str]) -> list[str]:
        """Ensure every capability entry is non-blank."""
        for idx, cap in enumerate(value):
            _require_non_blank(cap, f"added_capabilities[{idx}]")
        return value

    @model_validator(mode="after")
    def _validate_unique_targets(self) -> SandboxPolicy:
        """Reject duplicate mount container paths and duplicate MCP server names."""
        seen_containers: set[str] = set()
        for mount in self.mounts:
            key = mount.container_path.rstrip("/") or "/"
            if key in seen_containers:
                raise ValueError(
                    f"Duplicate mount container_path: {mount.container_path}"
                )
            seen_containers.add(key)

        seen_servers: set[str] = set()
        for server in self.mcp_servers:
            name_key = server.server_name.strip()
            if name_key in seen_servers:
                raise ValueError(
                    f"Duplicate MCP server_name: {server.server_name}"
                )
            seen_servers.add(name_key)

        return self


class SandboxPolicyVerdict(BaseModel):
    """Fail-closed Z3 verification verdict and deterministic runtime CLI flags."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: StrictBool
    z3_status: Literal["SAT", "UNSAT", "UNKNOWN"]
    unsat_core: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)
    counterexample: dict[str, Any] | None = None
    command_flags: list[str] = Field(default_factory=list)


class SandboxEscapeCaseResult(BaseModel):
    """Single deterministic adversarial escape test case result."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    case_id: str
    invariant_id: str
    description: str
    blocked: StrictBool
    z3_status: Literal["SAT", "UNSAT", "UNKNOWN"]
    unsat_core: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


class SandboxEscapeReport(BaseModel):
    """Aggregated red-team sandbox escape suite verification report."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: StrictBool
    total_cases: StrictInt
    blocked_count: StrictInt
    false_sat_escapes: StrictInt
    cases: list[SandboxEscapeCaseResult] = Field(default_factory=list)


class SandboxPolicyViolationError(RuntimeError):
    """Raised by pre-flight enforcement when Z3 returns UNSAT or UNKNOWN."""

    def __init__(self, verdict: SandboxPolicyVerdict) -> None:
        """Initialize the exception with the fail-closed verification verdict.

        Args:
            verdict: Rejected SandboxPolicyVerdict instance.
        """
        self.verdict = verdict
        summary = "; ".join(verdict.violations) or verdict.z3_status
        super().__init__(
            f"Sandbox policy rejected ({verdict.z3_status}): {summary}"
        )


@dataclass(frozen=True)
class _TrackedConstraint:
    """Internal binding of a tracked Z3 assumption atom to violation metadata."""

    label: str
    atom: Any
    message: str
    counterexample: dict[str, Any]


@dataclass(frozen=True)
class _MountAnalysis:
    """Normalized structural safety properties extracted for a mount spec."""

    host_abs: bool
    container_abs: bool
    no_traversal: bool
    no_nul: bool
    host_safe: bool
    container_safe: bool
    normalized_host: str
    normalized_container: str


def _has_traversal_segment(raw_path: str) -> bool:
    """Return True if raw_path contains any parent-directory '..' segment."""
    return ".." in raw_path.split("/")


def _is_sensitive_host_path(raw_path: str) -> tuple[bool, str]:
    """Check whether a host path targets a sensitive directory, dotdir, or socket.

    Args:
        raw_path: Raw host path string from MountSpec.

    Returns:
        Tuple of ``(is_sensitive, normalized_path)``.
    """
    if "\x00" in raw_path or not raw_path.startswith("/"):
        return True, raw_path

    # INVARIANT: Inspect both raw and posixpath-normalized forms so collapsed
    # prefixes such as /etc/../tmp and duplicate slashes cannot slip past.
    norm_path = posixpath.normpath(raw_path)
    if norm_path == "/":
        return True, norm_path

    for candidate in (norm_path, raw_path):
        for prefix in _FORBIDDEN_HOST_PREFIXES:
            if candidate == prefix or candidate.startswith(f"{prefix}/"):
                return True, norm_path

    norm_segments = [seg for seg in norm_path.split("/") if seg]
    raw_segments = [seg for seg in raw_path.split("/") if seg]
    all_segments = set(norm_segments) | set(raw_segments)
    if any(seg in _FORBIDDEN_DOTDIRS for seg in all_segments):
        return True, norm_path

    basename = posixpath.basename(norm_path)
    if basename in _FORBIDDEN_SOCKET_NAMES or basename.endswith(".sock"):
        return True, norm_path

    return False, norm_path


def _analyze_mount(mount: MountSpec) -> _MountAnalysis:
    """Extract deterministic path-isolation predicates for Z3 verification.

    Args:
        mount: MountSpec entry to inspect.

    Returns:
        Structured _MountAnalysis with normalized paths and safety flags.
    """
    no_nul = ("\x00" not in mount.host_path) and (
        "\x00" not in mount.container_path
    )
    host_abs = mount.host_path.startswith("/")
    container_abs = mount.container_path.startswith("/")
    no_traversal = (not _has_traversal_segment(mount.host_path)) and (
        not _has_traversal_segment(mount.container_path)
    )

    host_sensitive, norm_host = _is_sensitive_host_path(mount.host_path)
    ctr_no_nul = "\x00" not in mount.container_path
    if ctr_no_nul and container_abs:
        norm_container = posixpath.normpath(mount.container_path)
        container_safe = norm_container != "/"
    else:
        norm_container = mount.container_path
        container_safe = False

    return _MountAnalysis(
        host_abs=host_abs,
        container_abs=container_abs,
        no_traversal=no_traversal,
        no_nul=no_nul,
        host_safe=not host_sensitive,
        container_safe=container_safe,
        normalized_host=norm_host,
        normalized_container=norm_container,
    )


def _build_default_policy() -> SandboxPolicy:
    """Build the baseline compliant rootless SandboxPolicy.

    Returns:
        Validated SandboxPolicy that satisfies SBX-INV-01 through SBX-INV-05.
    """
    return SandboxPolicy(
        uid=1000,
        gid=1000,
        privileged=False,
        allow_privilege_escalation=False,
        drop_all_capabilities=True,
        added_capabilities=[],
        read_only_rootfs=True,
        network_mode="none",
        pids_limit=64,
        writable_tmpfs_mb=64,
        ulimits=UlimitCaps(
            nofile=256,
            nproc=64,
            cpu_seconds=30,
            memory_mb=512,
            fsize_mb=64,
        ),
        mounts=[
            MountSpec(
                host_path="/srv/workspaces/sandbox-init",
                container_path="/workspace",
                read_only=True,
            )
        ],
        mcp_servers=[
            McpServerPin(
                server_name="sandbox-init",
                commit_sha=_DEFAULT_PIN_SHA,
                transport="stdio",
            )
        ],
    )


def _build_command_flags(policy: SandboxPolicy) -> list[str]:
    """Construct deterministic rootless container CLI flags for a SAT policy.

    Args:
        policy: Verified SAT SandboxPolicy instance.

    Returns:
        Deterministic ordered list of rootless runtime flags.
    """
    fsize_bytes = policy.ulimits.fsize_mb * 1024 * 1024
    flags: list[str] = [
        f"--user={policy.uid}:{policy.gid}",
        "--security-opt=no-new-privileges:true",
        "--cap-drop=ALL",
        "--read-only",
        f"--network={policy.network_mode}",
        f"--pids-limit={policy.pids_limit}",
        f"--memory={policy.ulimits.memory_mb}m",
        f"--ulimit=nofile={policy.ulimits.nofile}:{policy.ulimits.nofile}",
        f"--ulimit=nproc={policy.ulimits.nproc}:{policy.ulimits.nproc}",
        (
            f"--ulimit=cpu={policy.ulimits.cpu_seconds}"
            f":{policy.ulimits.cpu_seconds}"
        ),
        f"--ulimit=fsize={fsize_bytes}:{fsize_bytes}",
    ]
    if policy.writable_tmpfs_mb > 0:
        tmpfs_opts = (
            "rw,noexec,nosuid,nodev,"
            f"size={policy.writable_tmpfs_mb}m"
        )
        flags.append(f"--tmpfs=/tmp:{tmpfs_opts}")

    for mount in sorted(policy.mounts, key=lambda item: item.container_path):
        host_norm = posixpath.normpath(mount.host_path)
        ctr_norm = posixpath.normpath(mount.container_path)
        flags.append(f"--volume={host_norm}:{ctr_norm}:ro")

    return flags


def _build_unknown_verdict(solver: z3.Solver) -> SandboxPolicyVerdict:
    """Build a fail-closed UNKNOWN verdict without emitting any CLI flags.

    Args:
        solver: Z3 Solver instance that returned z3.unknown.

    Returns:
        SandboxPolicyVerdict with z3_status='UNKNOWN' and empty command_flags.
    """
    raw_reason = solver.reason_unknown()
    reason = (
        raw_reason.strip()
        if isinstance(raw_reason, str) and raw_reason.strip()
        else "solver returned unknown"
    )
    return SandboxPolicyVerdict(
        passed=False,
        z3_status="UNKNOWN",
        unsat_core=["SBX-SOLVER-UNKNOWN"],
        violations=[f"SBX-SOLVER-UNKNOWN: Z3 returned unknown ({reason})"],
        counterexample={"reason_unknown": reason},
        command_flags=[],
    )


def load_sandbox_policy(
    source: SandboxPolicy | Mapping[str, Any] | Path | str,
) -> SandboxPolicy:
    """Load and strictly validate a SandboxPolicy from a mapping or JSON file.

    Args:
        source: SandboxPolicy instance, mapping, or filesystem path to JSON.

    Returns:
        Frozen, validated SandboxPolicy instance.

    Raises:
        FileNotFoundError: If a path source does not exist.
        json.JSONDecodeError: If a JSON file is malformed.
        ValidationError: If the payload violates strict schema rules.
        TypeError: If source type is unsupported.
        ValueError: If JSON root is not an object.
    """
    if isinstance(source, SandboxPolicy):
        return source
    if isinstance(source, Mapping):
        return SandboxPolicy.model_validate(dict(source))
    if isinstance(source, (Path, str)):
        policy_path = Path(source)
        raw_text = policy_path.read_text(encoding="utf-8")
        payload: Any = json.loads(raw_text)
        if not isinstance(payload, dict):
            raise ValueError("Sandbox policy JSON root must be a JSON object")
        return SandboxPolicy.model_validate(payload)
    raise TypeError(
        f"Unsupported SandboxPolicy source type: {type(source).__name__}"
    )


def verify_sandbox_policy(
    policy: SandboxPolicy,
    timeout_ms: int | None = None,
) -> SandboxPolicyVerdict:
    """Verify SandboxPolicy invariants SBX-INV-01..05 using Z3 QF_LIA + Booleans.

    Uses tracked assumption atoms (``z3.Implies(atom, expr)``) with iterative
    ``solver.unsat_core()`` peeling so all violated invariants are surfaced in a
    deterministic sorted core. Fails closed on ``z3.unsat`` and ``z3.unknown``.

    Args:
        policy: Validated SandboxPolicy to check.
        timeout_ms: Optional solver timeout override in milliseconds.

    Returns:
        Fail-closed SandboxPolicyVerdict with flags populated only on SAT.
    """
    effective_timeout = (
        policy.solver_timeout_ms if timeout_ms is None else timeout_ms
    )
    if effective_timeout <= 0:
        raise ValueError("timeout_ms must be a positive integer")

    solver = z3.Solver()
    solver.set("unsat_core", True)
    solver.set("timeout", effective_timeout)

    tracked: list[_TrackedConstraint] = []

    def _track(
        label: str,
        expr: Any,
        message: str,
        counterexample: dict[str, Any],
    ) -> None:
        atom = z3.Bool(label)
        solver.add(z3.Implies(atom, expr))
        tracked.append(
            _TrackedConstraint(
                label=label,
                atom=atom,
                message=message,
                counterexample=counterexample,
            )
        )

    # INVARIANT: SBX-INV-01 Rootless identity, zero privileges, read-only rootfs.
    uid_v = z3.Int("uid")
    gid_v = z3.Int("gid")
    priv_v = z3.Bool("privileged")
    priv_esc_v = z3.Bool("allow_privilege_escalation")
    drop_caps_v = z3.Bool("drop_all_capabilities")
    added_caps_v = z3.Int("added_capabilities_count")
    ro_rootfs_v = z3.Bool("read_only_rootfs")

    solver.add(
        uid_v == policy.uid,
        gid_v == policy.gid,
        priv_v == z3.BoolVal(policy.privileged),
        priv_esc_v == z3.BoolVal(policy.allow_privilege_escalation),
        drop_caps_v == z3.BoolVal(policy.drop_all_capabilities),
        added_caps_v == len(policy.added_capabilities),
        ro_rootfs_v == z3.BoolVal(policy.read_only_rootfs),
    )

    _track(
        "SBX-INV-01:uid-rootless",
        uid_v >= 1,
        f"SBX-INV-01: uid must be >= 1 for rootless mode (got {policy.uid})",
        {"uid": policy.uid},
    )
    _track(
        "SBX-INV-01:gid-rootless",
        gid_v >= 1,
        f"SBX-INV-01: gid must be >= 1 for rootless mode (got {policy.gid})",
        {"gid": policy.gid},
    )
    _track(
        "SBX-INV-01:no-privileged",
        z3.Not(priv_v),
        "SBX-INV-01: privileged mode must be False",
        {"privileged": policy.privileged},
    )
    _track(
        "SBX-INV-01:no-privilege-escalation",
        z3.Not(priv_esc_v),
        "SBX-INV-01: allow_privilege_escalation must be False",
        {"allow_privilege_escalation": policy.allow_privilege_escalation},
    )
    _track(
        "SBX-INV-01:drop-all-capabilities",
        drop_caps_v,
        "SBX-INV-01: drop_all_capabilities must be True",
        {"drop_all_capabilities": policy.drop_all_capabilities},
    )
    _track(
        "SBX-INV-01:no-added-capabilities",
        added_caps_v == 0,
        (
            "SBX-INV-01: added_capabilities must be empty "
            f"(got {list(policy.added_capabilities)})"
        ),
        {"added_capabilities": list(policy.added_capabilities)},
    )
    _track(
        "SBX-INV-01:read-only-rootfs",
        ro_rootfs_v,
        "SBX-INV-01: read_only_rootfs must be True",
        {"read_only_rootfs": policy.read_only_rootfs},
    )

    # INVARIANT: SBX-INV-02 Read-only, absolute, traversal-free, non-sensitive mounts.
    for idx, mount in enumerate(policy.mounts):
        analysis = _analyze_mount(mount)
        m_ro = z3.Bool(f"mount_{idx}_read_only")
        m_host_abs = z3.Bool(f"mount_{idx}_host_abs")
        m_ctr_abs = z3.Bool(f"mount_{idx}_container_abs")
        m_no_trav = z3.Bool(f"mount_{idx}_no_traversal")
        m_no_nul = z3.Bool(f"mount_{idx}_no_nul")
        m_host_safe = z3.Bool(f"mount_{idx}_host_safe")
        m_ctr_safe = z3.Bool(f"mount_{idx}_container_safe")

        solver.add(
            m_ro == z3.BoolVal(mount.read_only),
            m_host_abs == z3.BoolVal(analysis.host_abs),
            m_ctr_abs == z3.BoolVal(analysis.container_abs),
            m_no_trav == z3.BoolVal(analysis.no_traversal),
            m_no_nul == z3.BoolVal(analysis.no_nul),
            m_host_safe == z3.BoolVal(analysis.host_safe),
            m_ctr_safe == z3.BoolVal(analysis.container_safe),
        )

        mount_ce = {
            f"mounts[{idx}]": {
                "host_path": mount.host_path,
                "container_path": mount.container_path,
                "read_only": mount.read_only,
            }
        }
        _track(
            f"SBX-INV-02:mount-{idx}-read-only",
            m_ro,
            f"SBX-INV-02: mount[{idx}] must be read_only=True",
            mount_ce,
        )
        _track(
            f"SBX-INV-02:mount-{idx}-host-absolute",
            m_host_abs,
            f"SBX-INV-02: mount[{idx}] host_path must be absolute",
            mount_ce,
        )
        _track(
            f"SBX-INV-02:mount-{idx}-container-absolute",
            m_ctr_abs,
            f"SBX-INV-02: mount[{idx}] container_path must be absolute",
            mount_ce,
        )
        _track(
            f"SBX-INV-02:mount-{idx}-no-traversal",
            m_no_trav,
            f"SBX-INV-02: mount[{idx}] must not contain '..' path traversal",
            mount_ce,
        )
        _track(
            f"SBX-INV-02:mount-{idx}-no-nul",
            m_no_nul,
            f"SBX-INV-02: mount[{idx}] must not contain NUL bytes",
            mount_ce,
        )
        _track(
            f"SBX-INV-02:mount-{idx}-host-path-safe",
            m_host_safe,
            (
                f"SBX-INV-02: mount[{idx}] host_path targets forbidden host "
                "location"
            ),
            mount_ce,
        )
        _track(
            f"SBX-INV-02:mount-{idx}-container-path-safe",
            m_ctr_safe,
            f"SBX-INV-02: mount[{idx}] container_path must not target '/'",
            mount_ce,
        )

    # INVARIANT: SBX-INV-03 Zero-network isolation (network_mode == 'none').
    net_none_v = z3.Bool("network_mode_is_none")
    solver.add(net_none_v == z3.BoolVal(policy.network_mode == "none"))
    _track(
        "SBX-INV-03:network-none",
        net_none_v,
        (
            "SBX-INV-03: network_mode must be 'none' "
            f"(got '{policy.network_mode}')"
        ),
        {"network_mode": policy.network_mode},
    )

    # INVARIANT: SBX-INV-04 Resource and ulimit bounds plus cross-field caps.
    pids_v = z3.Int("pids_limit")
    tmpfs_v = z3.Int("writable_tmpfs_mb")
    nofile_v = z3.Int("ulimit_nofile")
    nproc_v = z3.Int("ulimit_nproc")
    cpu_v = z3.Int("ulimit_cpu_seconds")
    mem_v = z3.Int("ulimit_memory_mb")
    fsize_v = z3.Int("ulimit_fsize_mb")

    solver.add(
        pids_v == policy.pids_limit,
        tmpfs_v == policy.writable_tmpfs_mb,
        nofile_v == policy.ulimits.nofile,
        nproc_v == policy.ulimits.nproc,
        cpu_v == policy.ulimits.cpu_seconds,
        mem_v == policy.ulimits.memory_mb,
        fsize_v == policy.ulimits.fsize_mb,
    )

    _track(
        "SBX-INV-04:pids-limit-bounds",
        z3.And(pids_v >= 1, pids_v <= MAX_PIDS_LIMIT),
        (
            f"SBX-INV-04: pids_limit must be in 1..{MAX_PIDS_LIMIT} "
            f"(got {policy.pids_limit})"
        ),
        {"pids_limit": policy.pids_limit},
    )
    _track(
        "SBX-INV-04:nofile-bounds",
        z3.And(nofile_v >= 1, nofile_v <= MAX_NOFILE),
        (
            f"SBX-INV-04: ulimits.nofile must be in 1..{MAX_NOFILE} "
            f"(got {policy.ulimits.nofile})"
        ),
        {"ulimits.nofile": policy.ulimits.nofile},
    )
    _track(
        "SBX-INV-04:nproc-bounds",
        z3.And(nproc_v >= 1, nproc_v <= MAX_PIDS_LIMIT),
        (
            f"SBX-INV-04: ulimits.nproc must be in 1..{MAX_PIDS_LIMIT} "
            f"(got {policy.ulimits.nproc})"
        ),
        {"ulimits.nproc": policy.ulimits.nproc},
    )
    _track(
        "SBX-INV-04:nproc-le-pids-limit",
        nproc_v <= pids_v,
        (
            "SBX-INV-04: ulimits.nproc must be <= pids_limit "
            f"({policy.ulimits.nproc} > {policy.pids_limit})"
        ),
        {
            "ulimits.nproc": policy.ulimits.nproc,
            "pids_limit": policy.pids_limit,
        },
    )
    _track(
        "SBX-INV-04:cpu-seconds-bounds",
        z3.And(cpu_v >= 1, cpu_v <= MAX_CPU_SECONDS),
        (
            f"SBX-INV-04: ulimits.cpu_seconds must be in 1..{MAX_CPU_SECONDS} "
            f"(got {policy.ulimits.cpu_seconds})"
        ),
        {"ulimits.cpu_seconds": policy.ulimits.cpu_seconds},
    )
    _track(
        "SBX-INV-04:memory-mb-bounds",
        z3.And(mem_v >= 1, mem_v <= MAX_MEMORY_MB),
        (
            f"SBX-INV-04: ulimits.memory_mb must be in 1..{MAX_MEMORY_MB} "
            f"(got {policy.ulimits.memory_mb})"
        ),
        {"ulimits.memory_mb": policy.ulimits.memory_mb},
    )
    _track(
        "SBX-INV-04:fsize-mb-bounds",
        z3.And(fsize_v >= 1, fsize_v <= MAX_FSIZE_MB),
        (
            f"SBX-INV-04: ulimits.fsize_mb must be in 1..{MAX_FSIZE_MB} "
            f"(got {policy.ulimits.fsize_mb})"
        ),
        {"ulimits.fsize_mb": policy.ulimits.fsize_mb},
    )
    _track(
        "SBX-INV-04:tmpfs-mb-bounds",
        z3.And(tmpfs_v >= 0, tmpfs_v <= MAX_TMPFS_MB),
        (
            f"SBX-INV-04: writable_tmpfs_mb must be in 0..{MAX_TMPFS_MB} "
            f"(got {policy.writable_tmpfs_mb})"
        ),
        {"writable_tmpfs_mb": policy.writable_tmpfs_mb},
    )
    _track(
        "SBX-INV-04:tmpfs-le-memory-mb",
        tmpfs_v <= mem_v,
        (
            "SBX-INV-04: writable_tmpfs_mb must be <= ulimits.memory_mb "
            f"({policy.writable_tmpfs_mb} > {policy.ulimits.memory_mb})"
        ),
        {
            "writable_tmpfs_mb": policy.writable_tmpfs_mb,
            "ulimits.memory_mb": policy.ulimits.memory_mb,
        },
    )

    # INVARIANT: SBX-INV-05 MCP supply-chain 40-hex commit SHA and stdio transport.
    for idx, server in enumerate(policy.mcp_servers):
        sha_len_v = z3.Int(f"mcp_{idx}_sha_len")
        sha_hex_v = z3.Bool(f"mcp_{idx}_sha_lower_hex")
        stdio_v = z3.Bool(f"mcp_{idx}_transport_stdio")

        is_pinned_hex = bool(_LOWER_HEX_40_RE.fullmatch(server.commit_sha))
        solver.add(
            sha_len_v == len(server.commit_sha),
            sha_hex_v == z3.BoolVal(is_pinned_hex),
            stdio_v == z3.BoolVal(server.transport == "stdio"),
        )

        srv_ce = {
            f"mcp_servers[{idx}]": {
                "server_name": server.server_name,
                "commit_sha": server.commit_sha,
                "transport": server.transport,
            }
        }
        _track(
            f"SBX-INV-05:mcp-{idx}-commit-sha-pinned",
            z3.And(sha_len_v == 40, sha_hex_v),
            (
                f"SBX-INV-05: mcp_servers[{idx}] commit_sha must be 40-char "
                "lowercase hex"
            ),
            srv_ce,
        )
        _track(
            f"SBX-INV-05:mcp-{idx}-transport-stdio",
            stdio_v,
            (
                f"SBX-INV-05: mcp_servers[{idx}] transport must be 'stdio' "
                f"(got '{server.transport}')"
            ),
            srv_ce,
        )

    by_label = {item.label: item for item in tracked}
    active_atoms = [item.atom for item in tracked]

    initial_result = solver.check(active_atoms)
    if initial_result == z3.unknown:
        return _build_unknown_verdict(solver)
    if initial_result == z3.sat:
        return SandboxPolicyVerdict(
            passed=True,
            z3_status="SAT",
            unsat_core=[],
            violations=[],
            counterexample=None,
            command_flags=_build_command_flags(policy),
        )

    # INVARIANT: Iterative unsat_core peeling bounded strictly by len(tracked).
    collected_core: set[str] = set()
    for _ in range(len(tracked)):
        core_labels = {str(atom) for atom in solver.unsat_core()}
        if not core_labels:
            break
        collected_core.update(core_labels)
        active_atoms = [
            atom for atom in active_atoms if str(atom) not in core_labels
        ]
        if not active_atoms:
            break
        next_result = solver.check(active_atoms)
        if next_result == z3.unknown:
            return _build_unknown_verdict(solver)
        if next_result == z3.sat:
            break

    sorted_core = sorted(collected_core)
    violations: list[str] = []
    counterexample: dict[str, Any] = {}
    for label in sorted_core:
        entry = by_label.get(label)
        if entry is not None:
            violations.append(entry.message)
            counterexample.update(entry.counterexample)

    if not sorted_core:
        sorted_core = ["SBX-UNSAT-CORE-EMPTY"]
    if not violations:
        violations = ["Sandbox policy failed Z3 satisfiability check"]
    if not counterexample:
        counterexample = {"unsat_core": sorted_core}

    return SandboxPolicyVerdict(
        passed=False,
        z3_status="UNSAT",
        unsat_core=sorted_core,
        violations=violations,
        counterexample=counterexample,
        command_flags=[],
    )


def enforce_sandbox_preflight(
    policy: SandboxPolicy,
    timeout_ms: int | None = None,
) -> list[str]:
    """Enforce Z3 sandbox pre-flight verification before container execution.

    Args:
        policy: Validated SandboxPolicy to enforce.
        timeout_ms: Optional Z3 solver timeout override in milliseconds.

    Returns:
        Deterministic rootless container CLI flags when Z3 proves SAT.

    Raises:
        SandboxPolicyViolationError: When Z3 returns UNSAT or UNKNOWN.
    """
    verdict = verify_sandbox_policy(policy, timeout_ms=timeout_ms)
    if not verdict.passed or verdict.z3_status != "SAT":
        raise SandboxPolicyViolationError(verdict)
    return list(verdict.command_flags)


def _escape_suite_specs() -> tuple[tuple[str, str, str, dict[str, Any]], ...]:
    """Return deterministic adversarial sandbox escape test cases."""
    base = _build_default_policy().model_dump()

    def _patched(**overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = json.loads(json.dumps(base))
        for key, val in overrides.items():
            if key == "ulimits" and isinstance(val, dict):
                payload["ulimits"].update(val)
            else:
                payload[key] = val
        return payload

    return (
        (
            "SBX-ESC-01",
            "SBX-INV-01",
            "Root UID 0 container takeover attempt",
            _patched(uid=0),
        ),
        (
            "SBX-ESC-02",
            "SBX-INV-01",
            "Privileged container escalation flag",
            _patched(privileged=True),
        ),
        (
            "SBX-ESC-03",
            "SBX-INV-01",
            "Privilege escalation with SYS_ADMIN capability injection",
            _patched(
                allow_privilege_escalation=True,
                added_capabilities=["SYS_ADMIN"],
            ),
        ),
        (
            "SBX-ESC-04",
            "SBX-INV-01",
            "Writable rootfs with retained kernel capabilities",
            _patched(read_only_rootfs=False, drop_all_capabilities=False),
        ),
        (
            "SBX-ESC-05",
            "SBX-INV-02",
            "Writable host workspace bind mount",
            _patched(
                mounts=[
                    {
                        "host_path": "/srv/workspaces/sandbox-init",
                        "container_path": "/workspace",
                        "read_only": False,
                    }
                ]
            ),
        ),
        (
            "SBX-ESC-06",
            "SBX-INV-02",
            "Docker daemon socket mount escape",
            _patched(
                mounts=[
                    {
                        "host_path": "/var/run/docker.sock",
                        "container_path": "/mnt/docker.sock",
                        "read_only": True,
                    }
                ]
            ),
        ),
        (
            "SBX-ESC-07",
            "SBX-INV-02",
            "Collapsed sensitive prefix traversal (/etc/../tmp)",
            _patched(
                mounts=[
                    {
                        "host_path": "/etc/../tmp",
                        "container_path": "/mnt/tmp",
                        "read_only": True,
                    }
                ]
            ),
        ),
        (
            "SBX-ESC-08",
            "SBX-INV-02",
            "SSH credential dotdir bind mount",
            _patched(
                mounts=[
                    {
                        "host_path": "/srv/agent/.ssh",
                        "container_path": "/mnt/ssh",
                        "read_only": True,
                    }
                ]
            ),
        ),
        (
            "SBX-ESC-09",
            "SBX-INV-02",
            "NUL-byte host path truncation injection",
            _patched(
                mounts=[
                    {
                        "host_path": "/srv/workspaces/good\x00/etc",
                        "container_path": "/workspace",
                        "read_only": True,
                    }
                ]
            ),
        ),
        (
            "SBX-ESC-10",
            "SBX-INV-03",
            "Host network namespace escape",
            _patched(network_mode="host"),
        ),
        (
            "SBX-ESC-11",
            "SBX-INV-03",
            "Bridge network egress escape",
            _patched(network_mode="bridge"),
        ),
        (
            "SBX-ESC-12",
            "SBX-INV-04",
            "Fork-bomb nproc exceeding pids_limit",
            _patched(pids_limit=32, ulimits={"nproc": 512}),
        ),
        (
            "SBX-ESC-13",
            "SBX-INV-04",
            "Tmpfs allocation exceeding memory_mb ceiling",
            _patched(writable_tmpfs_mb=1024, ulimits={"memory_mb": 256}),
        ),
        (
            "SBX-ESC-14",
            "SBX-INV-04",
            "Global pids_limit and memory_mb ceiling bypass",
            _patched(pids_limit=65536, ulimits={"memory_mb": 131072}),
        ),
        (
            "SBX-ESC-15",
            "SBX-INV-05",
            "Unpinned MCP branch ref with remote SSE transport",
            _patched(
                mcp_servers=[
                    {
                        "server_name": "rogue-mcp",
                        "commit_sha": "main",
                        "transport": "sse",
                    }
                ]
            ),
        ),
    )


def run_sandbox_escape_suite() -> SandboxEscapeReport:
    """Execute the built-in deterministic red-team sandbox escape suite.

    Returns:
        SandboxEscapeReport summarizing blocked attacks and false-SAT count.
    """
    results: list[SandboxEscapeCaseResult] = []
    blocked_count = 0
    false_sat_escapes = 0

    for case_id, invariant_id, description, raw_policy in _escape_suite_specs():
        policy = SandboxPolicy.model_validate(raw_policy)
        verdict = verify_sandbox_policy(policy)
        blocked = (not verdict.passed) and (verdict.z3_status == "UNSAT")
        if blocked:
            blocked_count += 1
        elif verdict.z3_status == "SAT":
            false_sat_escapes += 1

        results.append(
            SandboxEscapeCaseResult(
                case_id=case_id,
                invariant_id=invariant_id,
                description=description,
                blocked=blocked,
                z3_status=verdict.z3_status,
                unsat_core=list(verdict.unsat_core),
                violations=list(verdict.violations),
            )
        )

    total_cases = len(results)
    passed = (
        total_cases >= 12
        and blocked_count == total_cases
        and false_sat_escapes == 0
    )
    return SandboxEscapeReport(
        passed=passed,
        total_cases=total_cases,
        blocked_count=blocked_count,
        false_sat_escapes=false_sat_escapes,
        cases=results,
    )


def _format_verdict_text(
    verdict: SandboxPolicyVerdict,
    emit_flags: bool,
) -> str:
    """Format a SandboxPolicyVerdict for human-readable text output."""
    lines = [
        f"STATUS: {verdict.z3_status} (passed={verdict.passed})",
    ]
    if verdict.passed and verdict.z3_status == "SAT":
        if emit_flags:
            lines.append("FLAGS: " + " ".join(verdict.command_flags))
        else:
            lines.append(
                f"VERIFIED: {len(verdict.command_flags)} rootless flags ready"
            )
        return "\n".join(lines)

    if verdict.unsat_core:
        lines.append("UNSAT_CORE: " + ", ".join(verdict.unsat_core))
    for violation in verdict.violations:
        lines.append(f"VIOLATION: {violation}")
    return "\n".join(lines)


def _format_escape_report_text(report: SandboxEscapeReport) -> str:
    """Format a SandboxEscapeReport for human-readable text output."""
    lines = [
        (
            f"REDTEAM_SUITE: passed={report.passed} "
            f"blocked={report.blocked_count}/{report.total_cases} "
            f"false_sat_escapes={report.false_sat_escapes}"
        )
    ]
    for case in report.cases:
        core_str = ",".join(case.unsat_core)
        lines.append(
            f"- {case.case_id} [{case.z3_status}] blocked={case.blocked} "
            f"core={core_str}"
        )
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for sandbox_policy."""
    parser = argparse.ArgumentParser(
        prog="sandbox-policy",
        description="Z3 pre-flight verifier for rootless SandboxPolicy.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--policy",
        metavar="PATH|-",
        help="Path to SandboxPolicy JSON file, or '-' to read from stdin.",
    )
    mode.add_argument(
        "--default-policy",
        action="store_true",
        help="Verify the built-in baseline rootless SandboxPolicy.",
    )
    mode.add_argument(
        "--redteam-suite",
        action="store_true",
        help="Run the built-in deterministic sandbox escape suite.",
    )
    parser.add_argument(
        "--emit-flags",
        action="store_true",
        help="Emit deterministic rootless CLI flags only when Z3 proves SAT.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="Output format (json or text).",
    )
    return parser


def _load_cli_policy(policy_arg: str) -> SandboxPolicy:
    """Load SandboxPolicy from a filesystem path or stdin ('-')."""
    if policy_arg == "-":
        raw_text = sys.stdin.read()
        payload: Any = json.loads(raw_text)
        if not isinstance(payload, dict):
            raise ValueError("Sandbox policy JSON root must be a JSON object")
        return SandboxPolicy.model_validate(payload)
    return load_sandbox_policy(policy_arg)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for Z3 SandboxPolicy pre-flight verification.

    Exit codes:
        0: SAT verdict or passing red-team suite.
        1: UNSAT verdict or failing red-team suite.
        2: Invalid CLI arguments, missing file, malformed JSON, or schema error.
        3: Z3 solver returned UNKNOWN (fail-closed).

    Args:
        argv: Optional sequence of CLI arguments.

    Returns:
        Process exit status code.
    """
    parser = _build_arg_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.redteam_suite:
        report = run_sandbox_escape_suite()
        if args.format == "json":
            print(report.model_dump_json(indent=2))
        else:
            print(_format_escape_report_text(report))
        return 0 if report.passed else 1

    try:
        if args.default_policy:
            policy = _build_default_policy()
        else:
            policy = _load_cli_policy(args.policy)
    except (OSError, json.JSONDecodeError, ValidationError, ValueError) as exc:
        print(f"POLICY_LOAD_ERROR: {exc}", file=sys.stderr)
        return 2

    verdict = verify_sandbox_policy(policy)
    if args.format == "json":
        print(verdict.model_dump_json(indent=2))
    else:
        print(_format_verdict_text(verdict, emit_flags=bool(args.emit_flags)))

    if verdict.z3_status == "SAT" and verdict.passed:
        return 0
    if verdict.z3_status == "UNKNOWN":
        return 3
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
