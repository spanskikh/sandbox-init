"""Red-phase PyTest and Z3 suites for sandbox_init.version_bump (CR-051)."""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path

import pytest

from sandbox_init.version_bump import (
    VersionBumpError,
    apply_version_bump,
    bump_minor_semver,
    main,
    parse_semver,
    verify_version_bump_z3,
)


def _sha256_tree(root: Path) -> dict[str, str]:
    """Return sorted relative-path to SHA-256 hex digest map under root.

    Args:
        root: Root directory to hash recursively.

    Returns:
        Mapping of POSIX relative file paths to SHA-256 hex digests.
    """
    digests: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            digests[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def _build_mini_cluster(tmp_path: Path) -> Path:
    """Create a self-contained multi-repo fixture covering all 6 surfaces.

    Args:
        tmp_path: PyTest temporary directory for isolated cluster fixture.

    Returns:
        Path to the synthetic projects root directory.
    """
    projects = tmp_path / "projects"
    manifest_data = {
        "schema_version": "1.0.0",
        "cluster_release": "CR-050",
        "total_disjoint_tools": 7,
        "total_offline_tests": 283,
        "redteam_families": ["prompt_injection_override"],
        "redteam_cases": 50,
        "uat_scenarios": ["UAT-1"],
        "golden_scenarios": ["sat"],
        "repos": {
            "sandbox-init": {
                "version": "1.4.0",
                "role": "orchestrator_mcp",
                "mcp_tools": [
                    "check_cluster_allocation",
                    "check_cluster_plan",
                    "record_node_memory_telemetry",
                    "synthesize_valid_allocation",
                ],
                "offline_test_count": 138,
            },
            "interview-ops": {
                "version": "1.1.0",
                "role": "product_mcp",
                "mcp_tools": [
                    "audit_cv_proposal",
                    "generate_verified_cv_claims",
                    "hybrid_search_ssot",
                ],
                "offline_test_count": 54,
            },
            "spanskikh": {
                "version": "1.2.0",
                "role": "governance_hub",
                "mcp_tools": [],
                "offline_test_count": 91,
            },
        },
    }
    manifest_text = json.dumps(manifest_data, indent=2, sort_keys=True) + "\n"

    # NOTE: sandbox-init defines __version__; interview-ops & spanskikh omit it.
    sb_src = projects / "sandbox-init" / "src" / "sandbox_init"
    sb_src.mkdir(parents=True)
    (projects / "sandbox-init" / "pyproject.toml").write_text(
        '[project]\nname = "sandbox-init"\nversion = "1.4.0"\n',
        encoding="utf-8",
    )
    (sb_src / "__init__.py").write_text(
        '__version__ = "1.4.0"\n__all__ = ["__version__"]\n',
        encoding="utf-8",
    )
    (sb_src / "_fallback_manifest.json").write_text(
        manifest_text, encoding="utf-8"
    )
    (projects / "sandbox-init" / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.4.0] - 2026-12-14 — CR-050: Sync\n- Done.\n",
        encoding="utf-8",
    )

    iv_src = projects / "interview-ops" / "src" / "interview_ops"
    iv_src.mkdir(parents=True)
    (projects / "interview-ops" / "pyproject.toml").write_text(
        '[project]\nname = "interview-ops"\nversion = "1.1.0"\n',
        encoding="utf-8",
    )
    (iv_src / "__init__.py").write_text(
        '"""Interview ops package without dunder version."""\n',
        encoding="utf-8",
    )
    (projects / "interview-ops" / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.1.0] - 2026-12-14 — CR-050: Sync\n- Done.\n",
        encoding="utf-8",
    )

    hub = projects / "spanskikh"
    hub.mkdir(parents=True)
    (hub / "pyproject.toml").write_text(
        '[project]\nname = "spanskikh-profile"\nversion = "1.2.0"\n',
        encoding="utf-8",
    )
    (hub / "cluster_manifest.json").write_text(manifest_text, encoding="utf-8")
    (hub / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.2.0] - 2026-12-14 — CR-050: Sync\n- Done.\n",
        encoding="utf-8",
    )
    (hub / "RELEASES.md").write_text(
        "# Product Releases\n\n---\n\n"
        "## Release `v1.2.0` (Prior Release — 2026-12-14)\n"
        "- Summary.\n",
        encoding="utf-8",
    )
    return projects


@pytest.mark.ac("AC-01")
def test_dry_run_plans_six_surfaces_and_is_byte_identical(
    tmp_path: Path,
) -> None:
    """Verify --dry-run plans all 6 surfaces without mutating any bytes."""
    projects = _build_mini_cluster(tmp_path)
    before = _sha256_tree(projects)

    report = apply_version_bump(
        projects,
        repos=["sandbox-init", "spanskikh"],
        cr_id="CR-051",
        summary="Release automation gates",
        dry_run=True,
        bump_date="2026-12-15",
    )

    assert report.dry_run is True
    assert report.committed is False
    assert report.rolled_back is False
    assert report.z3_verdict.passed is True
    assert report.z3_verdict.z3_status == "SAT"
    surfaces = {chg.surface for chg in report.changes}
    assert surfaces == {
        "pyproject",
        "init_version",
        "changelog",
        "cluster_manifest",
        "fallback_manifest",
        "releases_md",
    }
    assert _sha256_tree(projects) == before

    exit_code = main(
        [
            "--projects-root",
            str(projects),
            "--repos",
            "sandbox-init,spanskikh",
            "--cr-id",
            "CR-051",
            "--summary",
            "Release automation gates",
            "--dry-run",
        ]
    )
    assert exit_code == 0
    assert _sha256_tree(projects) == before


@pytest.mark.ac("AC-01")
def test_apply_skips_init_when_dunder_version_absent(tmp_path: Path) -> None:
    """Verify apply updates all valid surfaces and skips absent __version__."""
    projects = _build_mini_cluster(tmp_path)
    iv_init = (
        projects / "interview-ops" / "src" / "interview_ops" / "__init__.py"
    )
    iv_init_before = iv_init.read_bytes()

    report = apply_version_bump(
        projects,
        repos=["sandbox-init", "interview-ops", "spanskikh"],
        cr_id="CR-051",
        summary="CR-051 minor bump",
        dry_run=False,
        bump_date="2026-12-15",
    )

    assert report.committed is True
    assert report.rolled_back is False
    assert report.z3_verdict.z3_status == "SAT"
    # INVARIANT: __init__.py lacking __version__ must remain byte-identical.
    assert iv_init.read_bytes() == iv_init_before
    iv_init_changes = [
        c
        for c in report.changes
        if c.repo == "interview-ops" and c.surface == "init_version"
    ]
    assert all(c.skipped and not c.applied for c in iv_init_changes)

    sb_meta = tomllib.loads(
        (projects / "sandbox-init" / "pyproject.toml").read_text("utf-8")
    )
    assert sb_meta["project"]["version"] == "1.5.0"
    iv_meta = tomllib.loads(
        (projects / "interview-ops" / "pyproject.toml").read_text("utf-8")
    )
    assert iv_meta["project"]["version"] == "1.2.0"

    sb_init = (
        projects / "sandbox-init" / "src" / "sandbox_init" / "__init__.py"
    ).read_text("utf-8")
    assert '__version__ = "1.5.0"' in sb_init

    live_manifest = (
        projects / "spanskikh" / "cluster_manifest.json"
    ).read_bytes()
    fb_manifest = (
        projects
        / "sandbox-init"
        / "src"
        / "sandbox_init"
        / "_fallback_manifest.json"
    ).read_bytes()
    assert live_manifest == fb_manifest
    parsed = json.loads(live_manifest.decode("utf-8"))
    assert parsed["repos"]["sandbox-init"]["version"] == "1.5.0"
    assert parsed["repos"]["interview-ops"]["version"] == "1.2.0"
    assert parsed["repos"]["spanskikh"]["version"] == "1.3.0"

    releases_md = (projects / "spanskikh" / "RELEASES.md").read_text("utf-8")
    assert "## Release `v1.3.0`" in releases_md
    assert "CR-051" in releases_md


@pytest.mark.ac("AC-02")
@pytest.mark.parametrize("fail_at_index", [0, 2, 5])
def test_fault_injected_atomic_rollback_on_surface_k(
    tmp_path: Path, fail_at_index: int
) -> None:
    """Verify fault on surface k atomically rolls back surfaces 0..k-1."""
    projects = _build_mini_cluster(tmp_path)
    before = _sha256_tree(projects)

    def _fault_hook(surface_index: int, target_path: Path) -> None:
        if surface_index == fail_at_index:
            msg = f"Injected write fault at {surface_index}: {target_path.name}"
            raise OSError(msg)

    with pytest.raises(VersionBumpError):
        apply_version_bump(
            projects,
            repos=["sandbox-init", "spanskikh"],
            cr_id="CR-051",
            summary="Fault injection rollback check",
            dry_run=False,
            bump_date="2026-12-15",
            fault_hook=_fault_hook,
        )

    # INVARIANT: All 6 surfaces revert to exact pre-run bytes with zero debris.
    assert _sha256_tree(projects) == before
    leftover = [
        p
        for p in projects.rglob("*")
        if p.name.endswith(".tmp") or ".version_bump" in p.name
    ]
    assert leftover == []


@pytest.mark.ac("AC-03")
def test_z3_monotonic_semver_and_six_surface_equality_sat_and_unsat() -> None:
    """Verify Z3 proofs accept synchronized bumps and reject drift/downgrade."""
    assert parse_semver("1.4.0") == (1, 4, 0)
    assert bump_minor_semver("1.4.0") == "1.5.0"

    old_versions = {"sandbox-init": "1.4.0", "spanskikh": "1.2.0"}
    valid_surfaces = {
        "sandbox-init": {
            "pyproject": "1.5.0",
            "init_version": "1.5.0",
            "changelog": "1.5.0",
            "cluster_manifest": "1.5.0",
            "fallback_manifest": "1.5.0",
        },
        "spanskikh": {
            "pyproject": "1.3.0",
            "changelog": "1.3.0",
            "cluster_manifest": "1.3.0",
            "fallback_manifest": "1.3.0",
            "releases_md": "1.3.0",
        },
    }
    sat = verify_version_bump_z3(old_versions, valid_surfaces)
    assert sat.passed is True
    assert sat.z3_status == "SAT"
    assert sat.unsat_core == []

    # Downgrade must return UNSAT with tracked unsat_core.
    downgrade = {
        "sandbox-init": {k: "1.3.0" for k in valid_surfaces["sandbox-init"]}
    }
    res_down = verify_version_bump_z3({"sandbox-init": "1.4.0"}, downgrade)
    assert res_down.passed is False
    assert res_down.z3_status == "UNSAT"
    assert len(res_down.unsat_core) >= 1

    # Zero-bump equality must return UNSAT.
    same_ver = {
        "sandbox-init": {k: "1.4.0" for k in valid_surfaces["sandbox-init"]}
    }
    res_same = verify_version_bump_z3({"sandbox-init": "1.4.0"}, same_ver)
    assert res_same.passed is False
    assert res_same.z3_status == "UNSAT"
    assert len(res_same.unsat_core) >= 1

    # Single-surface mismatch (changelog drift) must return UNSAT.
    drifted = {
        "sandbox-init": {
            **valid_surfaces["sandbox-init"],
            "changelog": "1.4.0",
        }
    }
    res_drift = verify_version_bump_z3({"sandbox-init": "1.4.0"}, drifted)
    assert res_drift.passed is False
    assert res_drift.z3_status == "UNSAT"
    assert len(res_drift.unsat_core) >= 1

    # Unapproved major jump must fail when allow_major=False and pass if True.
    major_jump = {
        "sandbox-init": {k: "2.0.0" for k in valid_surfaces["sandbox-init"]}
    }
    res_maj_blocked = verify_version_bump_z3(
        {"sandbox-init": "1.4.0"}, major_jump, allow_major=False
    )
    assert res_maj_blocked.passed is False
    assert res_maj_blocked.z3_status == "UNSAT"

    res_maj_ok = verify_version_bump_z3(
        {"sandbox-init": "1.4.0"}, major_jump, allow_major=True
    )
    assert res_maj_ok.passed is True
    assert res_maj_ok.z3_status == "SAT"
