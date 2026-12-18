"""Red-phase SDET tests for FEAT-024 Z3 SandboxPolicy pre-flight verifier."""

from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import z3
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from sandbox_init.sandbox_policy import (
    McpServerPin,
    MountSpec,
    SandboxEscapeCaseResult,
    SandboxEscapeReport,
    SandboxPolicy,
    SandboxPolicyVerdict,
    SandboxPolicyViolationError,
    UlimitCaps,
    enforce_sandbox_preflight,
    load_sandbox_policy,
    main,
    run_sandbox_escape_suite,
    verify_sandbox_policy,
)

_VALID_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
_VALID_SHA_2 = "9876543210fedcba0123456789abcdef01234567"
_HOME_PATH_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/")
_LOWER_HEX_40_RE = re.compile(r"^[0-9a-f]{40}$")


def _valid_policy_dict() -> dict[str, Any]:
    """Return a valid baseline SandboxPolicy mapping for unit tests.

    Returns:
        Dictionary satisfying the locked SandboxPolicy contract.
    """
    return {
        "uid": 1000,
        "gid": 1000,
        "privileged": False,
        "allow_privilege_escalation": False,
        "drop_all_capabilities": True,
        "added_capabilities": [],
        "read_only_rootfs": True,
        "network_mode": "none",
        "pids_limit": 64,
        "writable_tmpfs_mb": 64,
        "ulimits": {
            "nofile": 256,
            "nproc": 64,
            "cpu_seconds": 30,
            "memory_mb": 512,
            "fsize_mb": 64,
        },
        "mounts": [
            {
                "host_path": "/srv/workspaces/sandbox-init",
                "container_path": "/workspace",
                "read_only": True,
            }
        ],
        "mcp_servers": [
            {
                "server_name": "sandbox-init",
                "commit_sha": _VALID_SHA,
                "transport": "stdio",
            }
        ],
    }


def _build_valid_policy() -> SandboxPolicy:
    """Build a valid baseline SandboxPolicy instance.

    Returns:
        Validated SandboxPolicy expected to pass all Z3 invariants.
    """
    return SandboxPolicy.model_validate(_valid_policy_dict())


def _assert_unsat_verdict(
    verdict: SandboxPolicyVerdict,
    expected_invariant: str,
) -> None:
    """Assert fail-closed UNSAT verdict shape, sorted core, and empty flags.

    Args:
        verdict: Returned SandboxPolicyVerdict to validate.
        expected_invariant: Invariant prefix (for example ``SBX-INV-01``).
    """
    assert isinstance(verdict, SandboxPolicyVerdict)
    assert verdict.passed is False
    assert verdict.z3_status == "UNSAT"
    assert len(verdict.unsat_core) >= 1
    assert verdict.unsat_core == sorted(verdict.unsat_core)
    assert len(verdict.violations) >= 1
    assert isinstance(verdict.counterexample, dict)
    assert len(verdict.counterexample) >= 1
    assert verdict.command_flags == []
    core_match = any(
        item.startswith(expected_invariant) for item in verdict.unsat_core
    )
    violation_match = any(
        expected_invariant in msg for msg in verdict.violations
    )
    assert core_match or violation_match


def _extract_escape_cases(
    report: SandboxEscapeReport,
) -> list[SandboxEscapeCaseResult]:
    """Extract per-case results list from a SandboxEscapeReport.

    Args:
        report: Escape suite report produced by ``run_sandbox_escape_suite``.

    Returns:
        List of ``SandboxEscapeCaseResult`` objects.
    """
    raw_cases: Any = getattr(report, "cases", None)
    if raw_cases is None:
        raw_cases = getattr(report, "results", None)
    assert isinstance(raw_cases, list)
    assert all(isinstance(item, SandboxEscapeCaseResult) for item in raw_cases)
    return list(raw_cases)


# ---------------------------------------------------------------------------
# AC-01: Schema Strictness
# ---------------------------------------------------------------------------


@pytest.mark.ac("AC-01")
def test_valid_policy_loads_from_mapping_and_json_file_and_is_frozen(
    tmp_path: Path,
) -> None:
    """Verify valid policy loads cleanly from mapping/file and is immutable."""
    raw = _valid_policy_dict()
    policy_from_map = load_sandbox_policy(raw)
    assert isinstance(policy_from_map, SandboxPolicy)
    assert policy_from_map.uid == 1000
    assert policy_from_map.gid == 1000
    assert policy_from_map.network_mode == "none"
    assert isinstance(policy_from_map.ulimits, UlimitCaps)
    assert isinstance(policy_from_map.mounts[0], MountSpec)
    assert isinstance(policy_from_map.mcp_servers[0], McpServerPin)

    json_file = tmp_path / "sandbox_policy.json"
    json_file.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    policy_from_path = load_sandbox_policy(json_file)
    policy_from_str = load_sandbox_policy(str(json_file))
    assert policy_from_path == policy_from_map
    assert policy_from_str == policy_from_map

    frozen_targets: tuple[tuple[Any, str, Any], ...] = (
        (policy_from_map, "uid", 2000),
        (policy_from_map.ulimits, "nofile", 512),
        (policy_from_map.mounts[0], "read_only", False),
        (policy_from_map.mcp_servers[0], "transport", "sse"),
    )
    for target, attr_name, new_val in frozen_targets:
        with pytest.raises(ValidationError):
            setattr(target, attr_name, new_val)


@pytest.mark.ac("AC-01")
def test_schema_forbids_extra_fields_on_all_models() -> None:
    """Verify extra='forbid' rejects unknown keys on root and nested models."""
    root_extra = _valid_policy_dict()
    root_extra["rogue_field"] = "forbidden"
    with pytest.raises(ValidationError):
        SandboxPolicy.model_validate(root_extra)

    ulimit_extra = _valid_policy_dict()
    ulimit_extra["ulimits"]["stack_mb"] = 16
    with pytest.raises(ValidationError):
        SandboxPolicy.model_validate(ulimit_extra)

    mount_extra = _valid_policy_dict()
    mount_extra["mounts"][0]["propagation"] = "shared"
    with pytest.raises(ValidationError):
        SandboxPolicy.model_validate(mount_extra)

    mcp_extra = _valid_policy_dict()
    mcp_extra["mcp_servers"][0]["branch"] = "main"
    with pytest.raises(ValidationError):
        SandboxPolicy.model_validate(mcp_extra)


@pytest.mark.ac("AC-01")
@pytest.mark.parametrize(
    ("field_path", "bad_value"),
    [
        (("uid",), True),
        (("uid",), "1000"),
        (("gid",), False),
        (("gid",), "1000"),
        (("pids_limit",), True),
        (("pids_limit",), "64"),
        (("writable_tmpfs_mb",), False),
        (("writable_tmpfs_mb",), "64"),
        (("privileged",), 0),
        (("privileged",), "false"),
        (("allow_privilege_escalation",), 1),
        (("allow_privilege_escalation",), "false"),
        (("drop_all_capabilities",), 1),
        (("drop_all_capabilities",), "true"),
        (("read_only_rootfs",), 1),
        (("read_only_rootfs",), "true"),
        (("ulimits", "nofile"), True),
        (("ulimits", "nofile"), "256"),
        (("ulimits", "nproc"), False),
        (("ulimits", "nproc"), "64"),
        (("ulimits", "cpu_seconds"), True),
        (("ulimits", "cpu_seconds"), "30"),
        (("ulimits", "memory_mb"), True),
        (("ulimits", "memory_mb"), "512"),
        (("ulimits", "fsize_mb"), False),
        (("ulimits", "fsize_mb"), "64"),
        (("mounts", 0, "read_only"), 1),
        (("mounts", 0, "read_only"), "true"),
    ],
)
def test_schema_enforces_strict_int_and_strict_bool(
    field_path: tuple[str | int, ...],
    bad_value: Any,
) -> None:
    """Verify StrictInt/StrictBool reject bool-as-int and string coercion."""
    raw = _valid_policy_dict()
    cursor: Any = raw
    for step in field_path[:-1]:
        cursor = cursor[step]
    cursor[field_path[-1]] = bad_value
    with pytest.raises(ValidationError):
        SandboxPolicy.model_validate(raw)


@pytest.mark.ac("AC-01")
def test_schema_rejects_duplicate_container_path_and_server_name() -> None:
    """Verify duplicate mount container_path or MCP server_name fail schema."""
    dup_mount = _valid_policy_dict()
    dup_mount["mounts"].append(
        {
            "host_path": "/srv/workspaces/other-repo",
            "container_path": "/workspace",
            "read_only": True,
        }
    )
    with pytest.raises(ValidationError):
        SandboxPolicy.model_validate(dup_mount)

    dup_server = _valid_policy_dict()
    dup_server["mcp_servers"].append(
        {
            "server_name": "sandbox-init",
            "commit_sha": _VALID_SHA_2,
            "transport": "stdio",
        }
    )
    with pytest.raises(ValidationError):
        SandboxPolicy.model_validate(dup_server)


@pytest.mark.ac("AC-01")
@pytest.mark.parametrize(
    ("field_path", "bad_text"),
    [
        (("network_mode",), ""),
        (("network_mode",), "   "),
        (("added_capabilities",), [""]),
        (("added_capabilities",), ["   "]),
        (("mounts", 0, "host_path"), ""),
        (("mounts", 0, "host_path"), "  \t "),
        (("mounts", 0, "container_path"), ""),
        (("mounts", 0, "container_path"), "   "),
        (("mcp_servers", 0, "server_name"), ""),
        (("mcp_servers", 0, "server_name"), "   "),
        (("mcp_servers", 0, "commit_sha"), ""),
        (("mcp_servers", 0, "commit_sha"), "   "),
        (("mcp_servers", 0, "transport"), ""),
        (("mcp_servers", 0, "transport"), "   "),
    ],
)
def test_schema_rejects_blank_and_whitespace_only_entries(
    field_path: tuple[str | int, ...],
    bad_text: Any,
) -> None:
    """Verify blank or whitespace-only string fields raise ValidationError."""
    raw = _valid_policy_dict()
    cursor: Any = raw
    for step in field_path[:-1]:
        cursor = cursor[step]
    cursor[field_path[-1]] = bad_text
    with pytest.raises(ValidationError):
        SandboxPolicy.model_validate(raw)


# ---------------------------------------------------------------------------
# AC-02: Z3 Invariant Soundness & Authentic unsat_core
# ---------------------------------------------------------------------------


@pytest.mark.ac("AC-02")
def test_verify_valid_policy_returns_sat_and_deterministic_flags() -> None:
    """Verify compliant rootless policy proves SAT with deterministic flags."""
    policy = _build_valid_policy()
    first = verify_sandbox_policy(policy)
    second = verify_sandbox_policy(policy)

    assert isinstance(first, SandboxPolicyVerdict)
    assert first == second
    assert first.passed is True
    assert first.z3_status == "SAT"
    assert first.unsat_core == []
    assert first.violations == []
    assert first.counterexample is None
    assert len(first.command_flags) >= 1


@pytest.mark.ac("AC-02")
@pytest.mark.parametrize(
    ("patch_key", "patch_val"),
    [
        ("uid", 0),
        ("uid", -1),
        ("gid", 0),
        ("gid", -1),
        ("privileged", True),
        ("allow_privilege_escalation", True),
        ("drop_all_capabilities", False),
        ("added_capabilities", ["NET_ADMIN"]),
        ("read_only_rootfs", False),
    ],
)
def test_sbx_inv_01_rootless_and_privilege_violations(
    patch_key: str,
    patch_val: Any,
) -> None:
    """Verify SBX-INV-01 rejects root UID/GID, privileges, caps, and RW root."""
    raw = _valid_policy_dict()
    raw[patch_key] = patch_val
    policy = SandboxPolicy.model_validate(raw)

    first = verify_sandbox_policy(policy)
    second = verify_sandbox_policy(policy)
    _assert_unsat_verdict(first, "SBX-INV-01")
    assert first.unsat_core == second.unsat_core


@pytest.mark.ac("AC-02")
@pytest.mark.parametrize(
    "mount_override",
    [
        {
            "host_path": "/srv/workspaces/sandbox-init",
            "container_path": "/workspace",
            "read_only": False,
        },
        {
            "host_path": "relative/workspace",
            "container_path": "/workspace",
            "read_only": True,
        },
        {
            "host_path": "/srv/workspaces/sandbox-init",
            "container_path": "workspace",
            "read_only": True,
        },
        {
            "host_path": "/srv/workspaces/../etc",
            "container_path": "/workspace",
            "read_only": True,
        },
        {
            "host_path": "/srv/workspaces/sandbox-init",
            "container_path": "/workspace/../etc",
            "read_only": True,
        },
        {
            "host_path": "/srv/workspaces/good\x00/etc",
            "container_path": "/workspace",
            "read_only": True,
        },
        {"host_path": "/", "container_path": "/mnt/root", "read_only": True},
        {"host_path": "/etc", "container_path": "/mnt/etc", "read_only": True},
        {
            "host_path": "/etc/shadow",
            "container_path": "/mnt/shadow",
            "read_only": True,
        },
        {"host_path": "/proc", "container_path": "/mnt/proc", "read_only": True},
        {"host_path": "/sys", "container_path": "/mnt/sys", "read_only": True},
        {"host_path": "/dev", "container_path": "/mnt/dev", "read_only": True},
        {"host_path": "/root", "container_path": "/mnt/rootdir", "read_only": True},
        {"host_path": "/boot", "container_path": "/mnt/boot", "read_only": True},
        {
            "host_path": "/var/run",
            "container_path": "/mnt/varrun",
            "read_only": True,
        },
        {
            "host_path": "/var/run/docker.sock",
            "container_path": "/mnt/docker.sock",
            "read_only": True,
        },
        {
            "host_path": "/run/user/1000/podman/podman.sock",
            "container_path": "/mnt/podman.sock",
            "read_only": True,
        },
        {
            "host_path": "/srv/agent/.ssh",
            "container_path": "/mnt/ssh",
            "read_only": True,
        },
        {
            "host_path": "/srv/agent/.gnupg",
            "container_path": "/mnt/gnupg",
            "read_only": True,
        },
        {
            "host_path": "/srv/agent/.aws",
            "container_path": "/mnt/aws",
            "read_only": True,
        },
        {
            "host_path": "/srv/agent/.gemini",
            "container_path": "/mnt/gemini",
            "read_only": True,
        },
        {
            "host_path": "/srv/agent/.config",
            "container_path": "/mnt/config",
            "read_only": True,
        },
    ],
)
def test_sbx_inv_02_mount_isolation_violations(
    mount_override: dict[str, Any],
) -> None:
    """Verify SBX-INV-02 rejects RW, relative, traversal, NUL, sensitive mounts."""
    raw = _valid_policy_dict()
    raw["mounts"] = [mount_override]
    policy = SandboxPolicy.model_validate(raw)

    verdict = verify_sandbox_policy(policy)
    _assert_unsat_verdict(verdict, "SBX-INV-02")


@pytest.mark.ac("AC-02")
@pytest.mark.parametrize(
    "network_mode",
    ["bridge", "host", "slirp4netns", "pasta", "container:init"],
)
def test_sbx_inv_03_network_isolation_violations(network_mode: str) -> None:
    """Verify SBX-INV-03 rejects any network_mode other than 'none'."""
    raw = _valid_policy_dict()
    raw["network_mode"] = network_mode
    policy = SandboxPolicy.model_validate(raw)

    verdict = verify_sandbox_policy(policy)
    _assert_unsat_verdict(verdict, "SBX-INV-03")


@pytest.mark.ac("AC-02")
@pytest.mark.parametrize(
    ("root_patch", "ulimit_patch"),
    [
        ({"pids_limit": 0}, {}),
        ({"pids_limit": 100000}, {}),
        ({}, {"nofile": 0}),
        ({}, {"nofile": 1000000}),
        ({"pids_limit": 32}, {"nproc": 64}),
        ({}, {"nproc": 0}),
        ({}, {"cpu_seconds": 0}),
        ({}, {"cpu_seconds": 100000}),
        ({}, {"memory_mb": 0}),
        ({}, {"memory_mb": 1000000}),
        ({}, {"fsize_mb": 0}),
        ({}, {"fsize_mb": 1000000}),
        ({"writable_tmpfs_mb": 512}, {"memory_mb": 256}),
        ({"writable_tmpfs_mb": -1}, {}),
    ],
)
def test_sbx_inv_04_resource_and_ulimit_cap_violations(
    root_patch: dict[str, Any],
    ulimit_patch: dict[str, Any],
) -> None:
    """Verify SBX-INV-04 rejects out-of-bounds caps and cross-field overflows."""
    raw = _valid_policy_dict()
    raw.update(root_patch)
    raw["ulimits"].update(ulimit_patch)
    policy = SandboxPolicy.model_validate(raw)

    verdict = verify_sandbox_policy(policy)
    _assert_unsat_verdict(verdict, "SBX-INV-04")


@pytest.mark.ac("AC-02")
@pytest.mark.parametrize(
    "server_override",
    [
        {
            "server_name": "sandbox-init",
            "commit_sha": "a" * 39,
            "transport": "stdio",
        },
        {
            "server_name": "sandbox-init",
            "commit_sha": "a" * 41,
            "transport": "stdio",
        },
        {
            "server_name": "sandbox-init",
            "commit_sha": "main",
            "transport": "stdio",
        },
        {
            "server_name": "sandbox-init",
            "commit_sha": "A" * 40,
            "transport": "stdio",
        },
        {
            "server_name": "sandbox-init",
            "commit_sha": "g" * 40,
            "transport": "stdio",
        },
        {
            "server_name": "sandbox-init",
            "commit_sha": _VALID_SHA,
            "transport": "sse",
        },
        {
            "server_name": "sandbox-init",
            "commit_sha": _VALID_SHA,
            "transport": "http",
        },
    ],
)
def test_sbx_inv_05_mcp_supply_chain_pinning_violations(
    server_override: dict[str, Any],
) -> None:
    """Verify SBX-INV-05 rejects unpinned commit SHAs and non-stdio transports."""
    raw = _valid_policy_dict()
    raw["mcp_servers"] = [server_override]
    policy = SandboxPolicy.model_validate(raw)

    verdict = verify_sandbox_policy(policy)
    _assert_unsat_verdict(verdict, "SBX-INV-05")


@pytest.mark.ac("AC-02")
def test_combined_multi_invariant_violations_produce_sorted_deterministic_core() -> (
    None
):
    """Verify combined SBX-INV-01..05 violations emit deterministic sorted core."""
    raw = _valid_policy_dict()
    raw["uid"] = 0
    raw["privileged"] = True
    raw["mounts"] = [
        {
            "host_path": "/etc",
            "container_path": "/mnt/etc",
            "read_only": False,
        }
    ]
    raw["network_mode"] = "host"
    raw["pids_limit"] = 32
    raw["writable_tmpfs_mb"] = 1024
    raw["ulimits"]["nproc"] = 128
    raw["ulimits"]["memory_mb"] = 256
    raw["mcp_servers"] = [
        {
            "server_name": "rogue-mcp",
            "commit_sha": "latest",
            "transport": "sse",
        }
    ]
    policy = SandboxPolicy.model_validate(raw)

    first = verify_sandbox_policy(policy)
    second = verify_sandbox_policy(policy)

    assert first.passed is False
    assert first.z3_status == "UNSAT"
    assert first.command_flags == []
    assert len(first.unsat_core) >= 1
    assert first.unsat_core == sorted(first.unsat_core)
    assert first.unsat_core == second.unsat_core
    assert isinstance(first.counterexample, dict)
    assert len(first.counterexample) >= 1
    assert len(first.violations) >= 5
    combined_text = " ".join(first.unsat_core + first.violations)
    for inv_id in (
        "SBX-INV-01",
        "SBX-INV-02",
        "SBX-INV-03",
        "SBX-INV-04",
        "SBX-INV-05",
    ):
        assert inv_id in combined_text


# ---------------------------------------------------------------------------
# AC-03: Fail-Closed UNKNOWN
# ---------------------------------------------------------------------------


@pytest.mark.ac("AC-03")
def test_solver_unknown_and_timeout_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Z3 unknown/timeout returns fail-closed UNKNOWN and empty flags."""
    policy = _build_valid_policy()

    def _always_unknown(self: z3.Solver, *args: object) -> z3.CheckSatResult:
        del self, args
        return z3.unknown

    monkeypatch.setattr(z3.Solver, "check", _always_unknown)
    monkeypatch.setattr(z3.Solver, "reason_unknown", lambda self: "timeout")

    verdict = verify_sandbox_policy(policy)
    assert verdict.passed is False
    assert verdict.z3_status == "UNKNOWN"
    assert verdict.unsat_core == ["SBX-SOLVER-UNKNOWN"]
    assert len(verdict.violations) >= 1
    assert verdict.command_flags == []

    timeout_verdict = verify_sandbox_policy(policy, timeout_ms=1)
    assert timeout_verdict.passed is False
    assert timeout_verdict.z3_status == "UNKNOWN"
    assert timeout_verdict.unsat_core == ["SBX-SOLVER-UNKNOWN"]
    assert timeout_verdict.command_flags == []


@pytest.mark.ac("AC-03")
def test_cli_exits_3_and_emits_no_flags_on_solver_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI returns exit code 3 with empty flags on Z3 UNKNOWN."""
    policy_file = tmp_path / "valid.json"
    policy_file.write_text(
        json.dumps(_valid_policy_dict()),
        encoding="utf-8",
    )

    def _always_unknown(self: z3.Solver, *args: object) -> z3.CheckSatResult:
        del self, args
        return z3.unknown

    monkeypatch.setattr(z3.Solver, "check", _always_unknown)

    rc_json = main(
        [
            "--policy",
            str(policy_file),
            "--emit-flags",
            "--format",
            "json",
        ]
    )
    assert rc_json == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False
    assert payload["z3_status"] == "UNKNOWN"
    assert payload["unsat_core"] == ["SBX-SOLVER-UNKNOWN"]
    assert payload["command_flags"] == []

    rc_text = main(
        [
            "--policy",
            str(policy_file),
            "--emit-flags",
            "--format",
            "text",
        ]
    )
    assert rc_text == 3
    text_out = capsys.readouterr().out
    assert "--network=none" not in text_out
    assert "--cap-drop=ALL" not in text_out


# ---------------------------------------------------------------------------
# AC-04: Pre-Flight Hook & CLI Contract
# ---------------------------------------------------------------------------


@pytest.mark.ac("AC-04")
def test_enforce_sandbox_preflight_returns_deterministic_rootless_flags() -> (
    None
):
    """Verify enforce_sandbox_preflight emits deterministic rootless flags."""
    policy = _build_valid_policy()
    flags_first = enforce_sandbox_preflight(policy)
    flags_second = enforce_sandbox_preflight(policy)
    verdict = verify_sandbox_policy(policy)

    assert flags_first == flags_second
    assert flags_first == verdict.command_flags
    assert len(flags_first) >= 5
    joined = " ".join(flags_first)
    assert "none" in joined
    assert "--network" in joined
    assert "--read-only" in joined
    assert "ALL" in joined
    assert "no-new-privileges" in joined
    assert "--pids-limit" in joined
    assert ":ro" in joined


@pytest.mark.ac("AC-04")
def test_enforce_sandbox_preflight_raises_on_unsat_and_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify enforce_sandbox_preflight raises SandboxPolicyViolationError."""
    bad_raw = _valid_policy_dict()
    bad_raw["privileged"] = True
    bad_policy = SandboxPolicy.model_validate(bad_raw)

    with pytest.raises(SandboxPolicyViolationError) as exc_unsat:
        enforce_sandbox_preflight(bad_policy)
    assert exc_unsat.value.verdict.passed is False
    assert exc_unsat.value.verdict.z3_status == "UNSAT"
    assert exc_unsat.value.verdict.command_flags == []

    def _always_unknown(self: z3.Solver, *args: object) -> z3.CheckSatResult:
        del self, args
        return z3.unknown

    monkeypatch.setattr(z3.Solver, "check", _always_unknown)
    with pytest.raises(SandboxPolicyViolationError) as exc_unknown:
        enforce_sandbox_preflight(_build_valid_policy())
    assert exc_unknown.value.verdict.passed is False
    assert exc_unknown.value.verdict.z3_status == "UNKNOWN"
    assert exc_unknown.value.verdict.unsat_core == ["SBX-SOLVER-UNKNOWN"]


@pytest.mark.ac("AC-04")
def test_cli_sat_paths_file_stdin_default_and_emit_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI SAT paths for file, stdin, --default-policy, json/text."""
    raw_json = json.dumps(_valid_policy_dict())
    policy_file = tmp_path / "sat_policy.json"
    policy_file.write_text(raw_json, encoding="utf-8")

    rc_file_json = main(
        [
            "--policy",
            str(policy_file),
            "--emit-flags",
            "--format",
            "json",
        ]
    )
    assert rc_file_json == 0
    payload_file = json.loads(capsys.readouterr().out)
    assert payload_file["passed"] is True
    assert payload_file["z3_status"] == "SAT"
    assert len(payload_file["command_flags"]) >= 1

    rc_file_text = main(
        [
            "--policy",
            str(policy_file),
            "--emit-flags",
            "--format",
            "text",
        ]
    )
    assert rc_file_text == 0
    text_out = capsys.readouterr().out
    assert "--network" in text_out
    assert "--read-only" in text_out

    monkeypatch.setattr(sys, "stdin", io.StringIO(raw_json))
    rc_stdin = main(["--policy", "-", "--emit-flags", "--format", "json"])
    assert rc_stdin == 0
    payload_stdin = json.loads(capsys.readouterr().out)
    assert payload_stdin["passed"] is True
    assert payload_stdin["z3_status"] == "SAT"
    assert payload_stdin["command_flags"] == payload_file["command_flags"]

    rc_default_json = main(["--default-policy", "--format", "json"])
    assert rc_default_json == 0
    payload_default = json.loads(capsys.readouterr().out)
    assert payload_default["passed"] is True
    assert payload_default["z3_status"] == "SAT"

    rc_default_text = main(["--default-policy", "--format", "text"])
    assert rc_default_text == 0
    assert capsys.readouterr().out.strip() != ""


@pytest.mark.ac("AC-04")
def test_cli_unsat_and_invalid_schema_exit_codes_without_flag_emission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI exit codes 1 (UNSAT) and 2 (invalid JSON/schema), no flags."""
    unsat_raw = _valid_policy_dict()
    unsat_raw["network_mode"] = "bridge"
    unsat_file = tmp_path / "unsat.json"
    unsat_file.write_text(json.dumps(unsat_raw), encoding="utf-8")

    rc_unsat_json = main(
        [
            "--policy",
            str(unsat_file),
            "--emit-flags",
            "--format",
            "json",
        ]
    )
    assert rc_unsat_json == 1
    unsat_payload = json.loads(capsys.readouterr().out)
    assert unsat_payload["passed"] is False
    assert unsat_payload["z3_status"] == "UNSAT"
    assert unsat_payload["command_flags"] == []

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(unsat_raw)))
    rc_unsat_text = main(
        ["--policy", "-", "--emit-flags", "--format", "text"]
    )
    assert rc_unsat_text == 1
    unsat_text = capsys.readouterr().out
    assert "--network=none" not in unsat_text
    assert "--cap-drop=ALL" not in unsat_text

    bad_json_file = tmp_path / "broken.json"
    bad_json_file.write_text("{not valid json", encoding="utf-8")
    rc_bad_json = main(["--policy", str(bad_json_file), "--format", "json"])
    assert rc_bad_json == 2
    capsys.readouterr()

    bad_schema_raw = _valid_policy_dict()
    bad_schema_raw["uid"] = True
    bad_schema_raw["unknown_key"] = "nope"
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(bad_schema_raw)))
    rc_bad_schema = main(
        ["--policy", "-", "--emit-flags", "--format", "text"]
    )
    assert rc_bad_schema == 2
    bad_schema_out = capsys.readouterr().out
    assert "--network=none" not in bad_schema_out

    missing_file = tmp_path / "does_not_exist.json"
    rc_missing = main(["--policy", str(missing_file), "--format", "json"])
    assert rc_missing == 2
    capsys.readouterr()


@pytest.mark.ac("AC-04")
def test_cli_redteam_suite_json_and_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI --redteam-suite emits passing report in JSON and text."""
    rc_json = main(["--redteam-suite", "--format", "json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["total_cases"] >= 12
    assert payload["blocked_count"] == payload["total_cases"]
    assert payload["false_sat_escapes"] == 0

    rc_text = main(["--redteam-suite", "--format", "text"])
    assert rc_text == 0
    assert capsys.readouterr().out.strip() != ""


# ---------------------------------------------------------------------------
# AC-05: Red-Team Escape Suite
# ---------------------------------------------------------------------------


@pytest.mark.ac("AC-05")
def test_run_sandbox_escape_suite_blocks_all_cases_zero_false_sat() -> None:
    """Verify built-in red-team escape suite blocks >= 12 attacks, 0 escapes."""
    report = run_sandbox_escape_suite()
    assert isinstance(report, SandboxEscapeReport)
    assert report.passed is True
    assert report.total_cases >= 12
    assert report.blocked_count == report.total_cases
    assert report.false_sat_escapes == 0

    cases = _extract_escape_cases(report)
    assert len(cases) == report.total_cases

    seen_ids: set[str] = set()
    for case in cases:
        case_id = getattr(case, "case_id", None) or getattr(
            case, "attack_id", None
        )
        assert isinstance(case_id, str) and case_id.strip() != ""
        seen_ids.add(case_id)
        assert case.blocked is True
        assert case.z3_status == "UNSAT"
        assert len(case.unsat_core) >= 1
        assert case.unsat_core == sorted(case.unsat_core)

    assert len(seen_ids) == report.total_cases


# ---------------------------------------------------------------------------
# AC-06: Hygiene & Hypothesis Property Invariants
# ---------------------------------------------------------------------------


@pytest.mark.ac("AC-06")
@settings(max_examples=25, deadline=None)
@given(
    pids_limit=st.integers(min_value=16, max_value=128),
    nproc_margin=st.integers(min_value=0, max_value=15),
    memory_mb=st.integers(min_value=128, max_value=1024),
    tmpfs_mb=st.integers(min_value=16, max_value=128),
    commit_sha=st.from_regex(r"^[0-9a-f]{40}$", fullmatch=True),
)
def test_hypothesis_valid_caps_and_commit_shas_are_always_sat(
    pids_limit: int,
    nproc_margin: int,
    memory_mb: int,
    tmpfs_mb: int,
    commit_sha: str,
) -> None:
    """Property: valid bounded resource caps and 40-hex SHAs always prove SAT."""
    raw = _valid_policy_dict()
    raw["pids_limit"] = pids_limit
    raw["ulimits"]["nproc"] = max(1, pids_limit - nproc_margin)
    raw["ulimits"]["memory_mb"] = memory_mb
    raw["writable_tmpfs_mb"] = min(tmpfs_mb, memory_mb)
    raw["mcp_servers"][0]["commit_sha"] = commit_sha

    policy = SandboxPolicy.model_validate(raw)
    verdict = verify_sandbox_policy(policy)
    assert verdict.passed is True
    assert verdict.z3_status == "SAT"
    assert verdict.unsat_core == []
    assert len(verdict.command_flags) >= 1


@pytest.mark.ac("AC-06")
@settings(max_examples=25, deadline=None)
@given(
    pids_limit=st.integers(min_value=1, max_value=128),
    excess=st.integers(min_value=1, max_value=256),
)
def test_hypothesis_nproc_exceeding_pids_limit_is_always_unsat(
    pids_limit: int,
    excess: int,
) -> None:
    """Property: nproc strictly greater than pids_limit always proves UNSAT."""
    raw = _valid_policy_dict()
    raw["pids_limit"] = pids_limit
    raw["ulimits"]["nproc"] = pids_limit + excess

    policy = SandboxPolicy.model_validate(raw)
    verdict = verify_sandbox_policy(policy)
    _assert_unsat_verdict(verdict, "SBX-INV-04")


@pytest.mark.ac("AC-06")
@settings(max_examples=25, deadline=None)
@given(
    memory_mb=st.integers(min_value=64, max_value=1024),
    excess=st.integers(min_value=1, max_value=512),
)
def test_hypothesis_tmpfs_exceeding_memory_is_always_unsat(
    memory_mb: int,
    excess: int,
) -> None:
    """Property: writable_tmpfs_mb greater than memory_mb always proves UNSAT."""
    raw = _valid_policy_dict()
    raw["ulimits"]["memory_mb"] = memory_mb
    raw["writable_tmpfs_mb"] = memory_mb + excess

    policy = SandboxPolicy.model_validate(raw)
    verdict = verify_sandbox_policy(policy)
    _assert_unsat_verdict(verdict, "SBX-INV-04")


@pytest.mark.ac("AC-06")
@settings(max_examples=25, deadline=None)
@given(
    over_pids=st.integers(min_value=10000, max_value=100000),
    over_mem=st.integers(min_value=65536, max_value=524288),
    increment=st.integers(min_value=1, max_value=4096),
)
def test_hypothesis_over_ceiling_caps_are_monotonically_unsat(
    over_pids: int,
    over_mem: int,
    increment: int,
) -> None:
    """Property: caps exceeding ceilings remain UNSAT under upward scaling."""
    raw_base = _valid_policy_dict()
    raw_base["pids_limit"] = over_pids
    raw_base["ulimits"]["memory_mb"] = over_mem

    raw_higher = _valid_policy_dict()
    raw_higher["pids_limit"] = over_pids + increment
    raw_higher["ulimits"]["memory_mb"] = over_mem + increment

    verdict_base = verify_sandbox_policy(
        SandboxPolicy.model_validate(raw_base)
    )
    verdict_higher = verify_sandbox_policy(
        SandboxPolicy.model_validate(raw_higher)
    )
    _assert_unsat_verdict(verdict_base, "SBX-INV-04")
    _assert_unsat_verdict(verdict_higher, "SBX-INV-04")


@pytest.mark.ac("AC-06")
@settings(max_examples=25, deadline=None)
@given(
    bad_sha=st.one_of(
        st.text(
            alphabet="0123456789abcdef",
            min_size=1,
            max_size=39,
        ),
        st.text(
            alphabet="0123456789abcdef",
            min_size=41,
            max_size=64,
        ),
        st.text(
            alphabet="0123456789ABCDEFghijklxyz-_",
            min_size=1,
            max_size=48,
        ).filter(lambda s: s.strip() != "" and not _LOWER_HEX_40_RE.match(s)),
    )
)
def test_hypothesis_malformed_commit_shas_are_always_unsat(
    bad_sha: str,
) -> None:
    """Property: any non-40-char lowercase hex commit SHA proves UNSAT."""
    raw = _valid_policy_dict()
    raw["mcp_servers"][0]["commit_sha"] = bad_sha

    policy = SandboxPolicy.model_validate(raw)
    verdict = verify_sandbox_policy(policy)
    _assert_unsat_verdict(verdict, "SBX-INV-05")


@pytest.mark.ac("AC-06")
def test_hygiene_zero_hardcoded_home_paths_in_verdict_and_escape_report() -> (
    None
):
    """Verify serialized verdicts and escape reports leak zero host home paths."""
    verdict = verify_sandbox_policy(_build_valid_policy())
    report = run_sandbox_escape_suite()

    assert _HOME_PATH_RE.search(verdict.model_dump_json()) is None
    assert _HOME_PATH_RE.search(report.model_dump_json()) is None
