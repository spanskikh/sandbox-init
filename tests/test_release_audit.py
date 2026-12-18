from __future__ import annotations

import importlib
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import pytest

import sandbox_init
from sandbox_init.manifest import load_cluster_manifest
from sandbox_init.release_audit import (
    DEFAULT_REPO_VERSION_OVERRIDES,
    AuditViolationCode,
    main,
    run_release_audit,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_release_audit.sh"
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_CR_RELEASE_RE = re.compile(r"^CR-(\d{3})$")


def _parse_semver(version: str) -> tuple[int, int, int]:
    """Parse strict MAJOR.MINOR.PATCH SemVer into a comparable 3-int tuple."""
    match = _SEMVER_RE.fullmatch(version.strip())
    assert match is not None, f"Invalid strict SemVer version: {version!r}"
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _seed_mini_workspace(base: Path, *, version: str = "0.10.0") -> Path:
    spanskikh = base / "spanskikh"
    (spanskikh / "docs" / "releases").mkdir(parents=True, exist_ok=True)
    (spanskikh / "logs").mkdir(parents=True, exist_ok=True)

    (spanskikh / "pyproject.toml").write_text(
        f'[project]\nname = "spanskikh"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (spanskikh / "RELEASES.md").write_text(
        "# Releases\n\n## Release v0.10.0\n- Covers CR-028, BUG-001, CAPA-001, and FEAT-001.\n",
        encoding="utf-8",
    )
    (spanskikh / "docs" / "BACKLOG.md").write_text(
        "# Defects\n\n## Summary Matrix\n- BUG-001: Fixed.\n\n"
        "## Detailed Records\n- BUG-001 details and CAPA-001.\n\n"
        "## Feature Backlog (FEAT-XXX)\n- FEAT-001: Audit CLI.\n",
        encoding="utf-8",
    )
    (spanskikh / "logs" / "v0.10.0-cr028-plan.log").write_text(
        "Phase 1 plan log\n", encoding="utf-8"
    )
    (spanskikh / "logs" / "v0.10.0-cr028-edit.log").write_text(
        "Phase 2 edit log\n", encoding="utf-8"
    )

    repo = base / "sandbox-init"
    (repo / "src" / "sandbox_init").mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "sandbox-init"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [0.10.0] — CR-028 (FEAT-001, BUG-001, CAPA-001)\n",
        encoding="utf-8",
    )
    (repo / "src" / "sandbox_init" / "ok.py").write_text(
        'SHORT_MSG = "clean string literal under 85 chars"\n',
        encoding="utf-8",
    )
    return base


def test_cluster_release_audit_passes_across_all_repos() -> None:
    report = run_release_audit(
        projects_root=REPO_ROOT.parent,
        repo_root=REPO_ROOT,
        all_repos=True,
    )
    assert report.passed is True, report.model_dump_json(indent=2)
    assert report.violations == []
    assert "sandbox-init" in report.repos_audited


def test_release_audit_catches_seeded_long_string_literal(
    tmp_path: Path,
) -> None:
    ws = _seed_mini_workspace(tmp_path)
    bad_py = ws / "sandbox-init" / "src" / "sandbox_init" / "long_lit.py"
    over_85 = "x" * 90
    bad_py.write_text(f'TOO_LONG = "{over_85}"\n', encoding="utf-8")

    report = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
    )
    assert report.passed is False
    codes = {v.code for v in report.violations}
    assert AuditViolationCode.LONG_STRING_LITERAL in codes


def test_release_audit_catches_unregistered_bug_and_cr(
    tmp_path: Path,
) -> None:
    ws = _seed_mini_workspace(tmp_path)
    (ws / "sandbox-init" / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [0.10.0] — CR-999 and BUG-999 unregistered\n",
        encoding="utf-8",
    )

    report = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
    )
    assert report.passed is False
    codes = {v.code for v in report.violations}
    assert AuditViolationCode.UNREGISTERED_DEFECT_OR_CAPA in codes
    assert AuditViolationCode.CHANGELOG_RELEASES_DRIFT in codes


def test_release_audit_catches_version_mismatch_and_missing_phase_log(
    tmp_path: Path,
) -> None:
    ws = _seed_mini_workspace(tmp_path, version="0.9.0")
    report = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        target_version="0.10.0",
        check_phase_log_specs=("v0.10.0-cr999",),
    )
    assert report.passed is False
    codes = {v.code for v in report.violations}
    assert AuditViolationCode.VERSION_MISMATCH in codes
    assert AuditViolationCode.MISSING_PHASE_LOG in codes


def test_release_audit_catches_leaked_host_path_and_cyrillic(
    tmp_path: Path,
) -> None:
    ws = _seed_mini_workspace(tmp_path)
    leaked_path = "/" + "home/" + "runner/secret.txt"
    cyr_word = "\u041f\u0440\u043e\u0435\u043a\u0442"
    (ws / "sandbox-init" / "README.md").write_text(
        f"# {cyr_word}\nLeaked: {leaked_path}\n",
        encoding="utf-8",
    )

    report = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
    )
    assert report.passed is False
    codes = {v.code for v in report.violations}
    assert AuditViolationCode.HOST_PATH_OR_SECRET_LEAK in codes
    assert AuditViolationCode.CYRILLIC_LANGUAGE_DRIFT in codes


def test_release_audit_catches_seeded_cyrillic_in_python_source(
    tmp_path: Path,
) -> None:
    ws = _seed_mini_workspace(tmp_path)
    cyr_word = "\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430\u0454"
    bad_py = ws / "sandbox-init" / "src" / "sandbox_init" / "bad_lang.py"
    bad_py.write_text(
        f'"""Module {cyr_word}."""\nVAL = 1\n',
        encoding="utf-8",
    )

    report = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
    )
    assert report.passed is False
    cyr_hits = [
        v for v in report.violations if v.code == AuditViolationCode.CYRILLIC_LANGUAGE_DRIFT
    ]
    assert cyr_hits
    assert any(v.file.endswith("bad_lang.py") for v in cyr_hits)


def test_release_audit_cli_and_runner_script_dry_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _seed_mini_workspace(tmp_path, version="0.10.0")
    rc_sum = main(
        [
            "--projects-root",
            str(ws),
            "--all-repos",
            "--target-version",
            "0.10.0",
            "--check-phase-logs",
            "v0.10.0-cr028",
            "--format",
            "summary",
        ]
    )
    assert rc_sum == 0
    out_sum = capsys.readouterr().out.strip()
    assert "[release-audit] passed=True" in out_sum
    assert "target_version=0.10.0" in out_sum
    assert "phase_logs=2" in out_sum

    rc_json = main(
        [
            "--projects-root",
            str(ws),
            "--repo-root",
            str(ws / "sandbox-init"),
            "--format",
            "json",
        ]
    )
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True

    assert RUNNER_SCRIPT.is_file(), "Missing scripts/run_release_audit.sh"
    py_dir = str(Path(sys.executable).resolve().parent)
    proc = subprocess.run(
        ["bash", str(RUNNER_SCRIPT), "--dry-run"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{py_dir}:/usr/bin:/bin", "PYTHON_BIN": sys.executable},
    )
    assert proc.returncode == 0, f"Dry-run failed: {proc.stderr}"
    assert "=== DRY-RUN PRE-RELEASE AUDIT (CR-028) ===" in proc.stdout
    assert "sandbox_init.release_audit" in proc.stdout

    # Standalone container layout (WORKDIR /app, no sibling spanskikh checkout)
    app_dir = tmp_path / "standalone_root" / "app"
    (app_dir / "src" / "sandbox_init").mkdir(parents=True, exist_ok=True)
    (app_dir / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (app_dir / ".github" / "workflows" / "ci.yml").write_text(
        "name: CI\non: [push]\n", encoding="utf-8"
    )
    sb_ver = DEFAULT_REPO_VERSION_OVERRIDES.get("sandbox-init", "1.0.0")
    (app_dir / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        f'[project]\nname = "sandbox-init"\nversion = "{sb_ver}"\n',
        encoding="utf-8",
    )
    (app_dir / "src" / "sandbox_init" / "clean.py").write_text(
        'MSG = "standalone container ok"\n', encoding="utf-8"
    )
    standalone_rep = run_release_audit(
        projects_root=app_dir.parent,
        repo_root=app_dir,
        all_repos=True,
        target_version="1.0.0",
        check_sdlc=True,
        check_compliance_doc=True,
    )
    assert standalone_rep.passed is True, standalone_rep.model_dump_json(indent=2)
    assert standalone_rep.repos_audited == ["sandbox-init"]


def _seed_sdlc_workspace(
    base: Path,
    *,
    version: str = "1.0.0",
    create_symlinks: bool = True,
) -> Path:
    spanskikh = base / "spanskikh"
    (spanskikh / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (spanskikh / "docs" / "releases").mkdir(parents=True, exist_ok=True)
    (spanskikh / "scripts").mkdir(parents=True, exist_ok=True)
    (spanskikh / "logs").mkdir(parents=True, exist_ok=True)

    pep517 = (
        "[build-system]\n"
        'requires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
    )
    ci_yaml = "name: CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
    (spanskikh / ".github" / "workflows" / "ci.yml").write_text(
        ci_yaml, encoding="utf-8"
    )
    # NOTE: Align seeded hub/sandbox versions with manifest cohort overrides.
    hub_ver = (
        DEFAULT_REPO_VERSION_OVERRIDES.get("spanskikh", version)
        if version == "1.0.0"
        else version
    )
    sb_ver = (
        DEFAULT_REPO_VERSION_OVERRIDES.get("sandbox-init", version)
        if version == "1.0.0"
        else version
    )
    (spanskikh / "pyproject.toml").write_text(
        pep517 + f'[project]\nname = "spanskikh"\nversion = "{hub_ver}"\n',
        encoding="utf-8",
    )
    (spanskikh / "GEMINI.md").write_text(
        "# Workspace Anchor\n\nFollow DEVPROCESS.md.\n", encoding="utf-8"
    )
    (spanskikh / "DEVPROCESS.md").write_text(
        "# DEVPROCESS\n\n"
        "Frozen v1.0.0 SDLC baseline.\n"
        "- CAPA-008 HITL Git Gate\n"
        "- CAPA-014 sudo -u auditor -H chmod 700\n"
        "- CAPA-015 PEP 517 and active CI parity\n"
        "- CAPA-016 honest docs sync and COMPLIANCE_PACK.md\n"
        "- CAPA-018 FEAT-012 7-pillar goal traceability\n",
        encoding="utf-8",
    )
    goal_readme = (
        "# Sample Repo\n\n"
        "## Goal-Traceability Matrix\n\n"
        "| Explicit Business & Technical Goals | Implicit Constraints & Non-Claims "
        "| Success Criteria | Risks & Mitigations | Tests & Metrics |\n"
        "| :--- | :--- | :--- | :--- | :--- |\n"
        "| Block invalid plans | Local-first, 16 GiB RAM, non-certification "
        "| 0 false SAT | OOM mitigated by Z3 | PyTest + Hypothesis |\n\n"
        "## External Demo Scenarios\n\n"
        "### Demo Track A: Business / Hiring Manager\n\n"
        "Prevent costly cloud outages and audit failures by running one offline "
        "verification command that proves every deployment plan respects memory "
        "limits before release, producing a clear pass or counterexample report.\n\n"
        "### Demo Track B: Technical / Systems Architect\n\n"
        "```bash\n"
        "python -m sandbox_init.orchestrator --scenario all --format summary\n"
        "```\n"
    )
    (spanskikh / "README.md").write_text(goal_readme, encoding="utf-8")
    (spanskikh / "RELEASES.md").write_text(
        f"# Releases\n\n## Release `v{version}`\n"
        "- Covers CR-032, CR-033, CR-034, BUG-001, CAPA-001, CAPA-002, FEAT-001.\n",
        encoding="utf-8",
    )
    (spanskikh / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [{version}] - CR-032 (FEAT-001, BUG-001, CAPA-001)\n",
        encoding="utf-8",
    )
    (spanskikh / "docs" / "PRODUCT_GUIDE.md").write_text(
        "# Product Guide\n\nOperator workflows.\n", encoding="utf-8"
    )
    (spanskikh / "docs" / "BACKLOG.md").write_text(
        "# Defects\n\n"
        "## Summary Matrix\n\n"
        "| Defect ID | Repo | Severity | Status | Summary | Root Cause | CAPA |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| **BUG-001** | hub | Low | **RESOLVED** | Sample | Cause | CAPA-001 |\n\n"
        "## Detailed Records\n\n"
        "### BUG-001: First bug\n"
        f"- **Status:** **RESOLVED / VERIFIED (`v{version}`)**\n\n"
        "### CAPA-001: First rule\n- Active.\n\n"
        "### CAPA-002: Second rule\n- Active.\n\n"
        "## Feature Backlog (FEAT-XXX)\n\n"
        f"| **FEAT-001** | Track A | hub | SDLC freeze | v{version} | Done |\n",
        encoding="utf-8",
    )
    (spanskikh / "docs" / "COMPLIANCE_PACK.md").write_text(
        "# Regulatory Compliance Pack\n\n"
        "Engineering readiness evidence; not legal advice or certification.\n"
        "Explicitly separates SDLC controls from runtime operator duties.\n\n"
        "## EU AI Act Article 9 (Risk Management)\n"
        "- Mapped to BACKLOG.md and CAPA-014.\n\n"
        "## EU AI Act Article 12 (Record-Keeping)\n"
        "- Mapped to DuckDB audit logs and run_logged.sh.\n\n"
        "## EU AI Act Article 14 (Human Oversight)\n"
        "- Mapped to CAPA-008 HITL Git Gate vs. runtime operator oversight.\n\n"
        "## EU AI Act Article 15 (Accuracy, Robustness, Cybersecurity)\n"
        "- Mapped to Z3 SMT proofs and sanitized CycloneDX SBOMs.\n\n"
        "## ISO/IEC 42001 Alignment\n"
        "- AI Management System governance traceability.\n",
        encoding="utf-8",
    )
    (spanskikh / "docs" / "releases" / "v0.10.2-retrospective.md").write_text(
        "# Release v0.10.2 Retrospective\n\n"
        "## Lessons Learned\n- Clean.\n\n"
        "## Rejected Ideas\n- None.\n\n"
        "## Unlucky Probe-Runs\n- None.\n\n"
        "## Release Chat Digest\n- Closed.\n",
        encoding="utf-8",
    )
    (spanskikh / "docs" / "releases" / "v1.0.0-refine.md").write_text(
        "# Release v1.0.0 Refine\n\n"
        "## Next-Session Bootstrap Prompt\n- Ready.\n",
        encoding="utf-8",
    )
    for script_name in (
        "create-audit-bundle.sh",
        "run_isolated_audit.sh",
        "run_logged.sh",
    ):
        (spanskikh / "scripts" / script_name).write_text(
            "#!/usr/bin/env bash\nexit 0\n", encoding="utf-8"
        )

    repo = base / "sandbox-init"
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "sandbox_init").mkdir(parents=True, exist_ok=True)
    (repo / "docs").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text(ci_yaml, encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        pep517 + f'[project]\nname = "sandbox-init"\nversion = "{sb_ver}"\n',
        encoding="utf-8",
    )
    (repo / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [{sb_ver}] - CR-032 (FEAT-001, BUG-001, CAPA-001)\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text(goal_readme, encoding="utf-8")
    (repo / "docs" / "ENGINEERING_PROFILE.md").write_text(
        "# Engineering Profile\n\n"
        "## 1. Concepts and Theories\n"
        "- Explicit Goals: deterministic Z3 verification.\n"
        "- Implicit Constraints & Non-Claims: local-first, zero cloud APIs.\n\n"
        "## 4. Processes and Procedures\n"
        "- Success Criteria: 0 false SAT exits.\n"
        "- Risks & Mitigations: OOM prevented by Z3 SMT bounds.\n\n"
        "## 5. Test Approach, Tools, Environment & Metrics\n"
        "- Tests & Metrics: PyTest + Hypothesis verification pyramid.\n",
        encoding="utf-8",
    )
    (repo / "src" / "sandbox_init" / "ok.py").write_text(
        'SHORT_MSG = "clean string literal under 85 chars"\n', encoding="utf-8"
    )

    if create_symlinks:
        (base / "GEMINI.md").symlink_to(Path("spanskikh") / "GEMINI.md")
        (base / "AGENTS.md").symlink_to(Path("spanskikh") / "GEMINI.md")

    return base


def test_sdlc_conformance_passes_on_valid_workspace(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _seed_sdlc_workspace(tmp_path, version="1.0.0", create_symlinks=True)
    report = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        target_version="1.0.0",
        check_sdlc=True,
        require_symlinks=True,
        check_compliance_doc=True,
    )
    assert report.passed is True, report.model_dump_json(indent=2)
    assert report.violations == []

    rc = main(
        [
            "--projects-root",
            str(ws),
            "--all-repos",
            "--target-version",
            "1.0.0",
            "--check-sdlc",
            "--require-symlinks",
            "--check-compliance-doc",
            "--format",
            "summary",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert "[release-audit] passed=True" in out


def test_sdlc_conformance_rejects_broken_symlink_when_required(
    tmp_path: Path,
) -> None:
    ws = _seed_sdlc_workspace(tmp_path, version="1.0.0", create_symlinks=False)

    # Without --require-symlinks, missing workspace symlinks are allowed (CI/Docker)
    relaxed = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        check_sdlc=True,
        require_symlinks=False,
    )
    assert relaxed.passed is True, relaxed.model_dump_json(indent=2)

    # With --require-symlinks, missing symlinks must fail SDLC conformance
    strict_missing = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        check_sdlc=True,
        require_symlinks=True,
    )
    assert strict_missing.passed is False
    codes = {v.code for v in strict_missing.violations}
    assert AuditViolationCode.SDLC_CONFORMANCE_FAILURE in codes

    # Broken symlink target must also fail SDLC conformance
    (ws / "GEMINI.md").symlink_to(Path("spanskikh") / "DOES_NOT_EXIST.md")
    (ws / "AGENTS.md").symlink_to(Path("spanskikh") / "GEMINI.md")
    strict_broken = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        check_sdlc=True,
        require_symlinks=True,
    )
    assert strict_broken.passed is False
    broken_codes = {v.code for v in strict_broken.violations}
    assert AuditViolationCode.SDLC_CONFORMANCE_FAILURE in broken_codes


def test_sdlc_conformance_rejects_missing_pep517_and_ci(tmp_path: Path) -> None:
    ws = _seed_sdlc_workspace(tmp_path, version="1.0.0", create_symlinks=False)
    (ws / "sandbox-init" / "pyproject.toml").write_text(
        '[project]\nname = "sandbox-init"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    (ws / "sandbox-init" / ".github" / "workflows" / "ci.yml").unlink()

    report = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        check_sdlc=True,
    )
    assert report.passed is False
    sdlc_hits = [
        v
        for v in report.violations
        if v.code == AuditViolationCode.SDLC_CONFORMANCE_FAILURE
    ]
    assert len(sdlc_hits) >= 2
    details = " ".join(f"{v.file}:{v.detail}" for v in sdlc_hits).lower()
    assert "build-system" in details or "pyproject.toml" in details
    assert "ci.yml" in details


def test_sdlc_conformance_rejects_non_contiguous_capa_or_open_bug(
    tmp_path: Path,
) -> None:
    ws_gap = _seed_sdlc_workspace(
        tmp_path / "gap", version="1.0.0", create_symlinks=False
    )
    (ws_gap / "spanskikh" / "docs" / "BACKLOG.md").write_text(
        "# Defects\n\n"
        "## Summary Matrix\n\n"
        "| Defect ID | Repo | Severity | Status | Summary | Root Cause | CAPA |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| **BUG-001** | hub | Low | **RESOLVED** | Sample | Cause | CAPA-001 |\n\n"
        "## Detailed Records\n\n"
        "### BUG-001: First bug\n- **Status:** **RESOLVED**\n\n"
        "### CAPA-001: First rule\n- Active.\n\n"
        "### CAPA-003: Skipped CAPA-002\n- Gap.\n\n"
        "## Feature Backlog (FEAT-XXX)\n\n"
        "| **FEAT-001** | Track A | hub | SDLC freeze | v1.0.0 | Done |\n",
        encoding="utf-8",
    )
    gap_report = run_release_audit(
        projects_root=ws_gap,
        repo_root=ws_gap / "sandbox-init",
        all_repos=True,
        check_sdlc=True,
    )
    assert gap_report.passed is False
    assert AuditViolationCode.SDLC_CONFORMANCE_FAILURE in {
        v.code for v in gap_report.violations
    }

    ws_open = _seed_sdlc_workspace(
        tmp_path / "open_bug", version="1.0.0", create_symlinks=False
    )
    (ws_open / "spanskikh" / "docs" / "BACKLOG.md").write_text(
        "# Defects\n\n"
        "## Summary Matrix\n\n"
        "| Defect ID | Repo | Severity | Status | Summary | Root Cause | CAPA |\n"
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n"
        "| **BUG-001** | hub | High | **OPEN** | Unfixed | Cause | CAPA-001 |\n\n"
        "## Detailed Records\n\n"
        "### BUG-001: Unfixed bug\n- **Status:** **OPEN**\n\n"
        "### CAPA-001: First rule\n- Active.\n\n"
        "### CAPA-002: Second rule\n- Active.\n\n"
        "## Feature Backlog (FEAT-XXX)\n\n"
        "| **FEAT-001** | Track A | hub | SDLC freeze | v1.0.0 | Done |\n",
        encoding="utf-8",
    )
    open_report = run_release_audit(
        projects_root=ws_open,
        repo_root=ws_open / "sandbox-init",
        all_repos=True,
        check_sdlc=True,
    )
    assert open_report.passed is False
    assert AuditViolationCode.SDLC_CONFORMANCE_FAILURE in {
        v.code for v in open_report.violations
    }


def test_compliance_doc_check_passes_and_catches_missing_article(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _seed_sdlc_workspace(tmp_path, version="1.0.0", create_symlinks=False)
    ok_report = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        check_compliance_doc=True,
    )
    assert ok_report.passed is True, ok_report.model_dump_json(indent=2)

    comp_doc = ws / "spanskikh" / "docs" / "COMPLIANCE_PACK.md"
    comp_doc.write_text(
        "# Compliance Pack\n\n"
        "Engineering readiness evidence; not legal certification.\n"
        "SDLC vs runtime operator boundary.\n"
        "- EU AI Act Article 9\n"
        "- EU AI Act Article 12\n"
        "- EU AI Act Article 15\n"
        "- ISO/IEC 42001\n",
        encoding="utf-8",
    )
    missing_art = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        check_compliance_doc=True,
    )
    assert missing_art.passed is False
    assert AuditViolationCode.COMPLIANCE_MATRIX_GAP in {
        v.code for v in missing_art.violations
    }

    comp_doc.unlink()
    rc = main(
        [
            "--projects-root",
            str(ws),
            "--all-repos",
            "--check-compliance-doc",
            "--format",
            "json",
        ]
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False
    assert any(
        v["code"] == AuditViolationCode.COMPLIANCE_MATRIX_GAP
        for v in payload["violations"]
    )


def test_goal_traceability_passes_and_catches_seeded_gaps(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _seed_sdlc_workspace(tmp_path, version="1.0.0", create_symlinks=True)
    ok = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        target_version="1.0.0",
        check_sdlc=True,
        require_symlinks=True,
        check_compliance_doc=True,
        check_goals=True,
    )
    assert ok.passed is True, ok.model_dump_json(indent=2)

    rc_ok = main(
        [
            "--projects-root",
            str(ws),
            "--all-repos",
            "--target-version",
            "1.0.0",
            "--check-goals",
            "--format",
            "summary",
        ]
    )
    assert rc_ok == 0
    assert "[release-audit] passed=True" in capsys.readouterr().out

    # 1. Seed internal jargon inside Business / Hiring Manager demo track
    readme_path = ws / "sandbox-init" / "README.md"
    orig_readme = readme_path.read_text(encoding="utf-8")
    readme_path.write_text(
        orig_readme.replace(
            "before release,", "before release (see CR-032 and BUG-014),"
        ),
        encoding="utf-8",
    )
    jargon_rep = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        check_goals=True,
    )
    assert jargon_rep.passed is False
    assert any(
        v.code == AuditViolationCode.GOAL_TRACEABILITY_GAP
        and "jargon" in v.detail.lower()
        for v in jargon_rep.violations
    )

    # 2. Remove Architect fenced command block and Goal-Traceability heading
    readme_path.write_text(
        "# Sample Repo\n\n"
        "### Demo Track A: Business / Hiring Manager\n\n"
        "Clean executive summary explaining risk reduction and business ROI "
        "with deterministic offline validation outputs for leadership.\n\n"
        "### Demo Track B: Technical / Systems Architect\n\n"
        "Run the CLI without any code block.\n",
        encoding="utf-8",
    )
    missing_rep = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        check_goals=True,
    )
    assert missing_rep.passed is False
    gap_details = [
        v.detail
        for v in missing_rep.violations
        if v.code == AuditViolationCode.GOAL_TRACEABILITY_GAP
    ]
    assert any("Goal-Traceability" in d for d in gap_details)
    assert any("command block" in d for d in gap_details)

    # 3. Restore README and seed stale template placeholder in ENGINEERING_PROFILE
    readme_path.write_text(orig_readme, encoding="utf-8")
    prof_path = ws / "sandbox-init" / "docs" / "ENGINEERING_PROFILE.md"
    prof_path.write_text(
        "# Engineering Profile — `project-name`\n\n"
        "Initial baseline pending v0.1.0.\n",
        encoding="utf-8",
    )
    rc_fail = main(
        [
            "--projects-root",
            str(ws),
            "--all-repos",
            "--check-goals",
            "--format",
            "json",
        ]
    )
    assert rc_fail == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False
    assert any(
        v["code"] == AuditViolationCode.GOAL_TRACEABILITY_GAP
        and "placeholder" in v["detail"].lower()
        for v in payload["violations"]
    )


@pytest.mark.skipif(
    not (REPO_ROOT.parent / "spanskikh" / "DEVPROCESS.md").is_file(),
    reason="Sibling spanskikh hub absent in standalone single-repo clone",
)
def test_live_workspace_sdlc_and_compliance_audit() -> None:
    projects_root = REPO_ROOT.parent
    has_symlinks = (projects_root / "GEMINI.md").is_symlink()
    report = run_release_audit(
        projects_root=projects_root,
        repo_root=REPO_ROOT,
        all_repos=True,
        check_sdlc=True,
        require_symlinks=has_symlinks,
        check_compliance_doc=True,
        check_goals=True,
    )
    assert report.passed is True, report.model_dump_json(indent=2)
    assert report.violations == []
    assert "spanskikh" in report.repos_audited
    assert "sandbox-init" in report.repos_audited
    if (projects_root / "logistics-ops").is_dir():
        assert "logistics-ops" in report.repos_audited
    if (projects_root / "telemetry-ops").is_dir():
        assert "telemetry-ops" in report.repos_audited


@pytest.mark.ac("AC-04")
def test_default_repo_version_overrides_telemetry_and_abstract_ops() -> None:
    """Verify cohort overrides track cluster_manifest.json with CR-050 floors."""
    manifest = load_cluster_manifest(verify=True)
    assert (
        DEFAULT_REPO_VERSION_OVERRIDES["telemetry-ops"]
        == manifest.repos["telemetry-ops"].version
    )
    assert _parse_semver(DEFAULT_REPO_VERSION_OVERRIDES["telemetry-ops"]) >= (0, 2, 0)
    assert (
        DEFAULT_REPO_VERSION_OVERRIDES["abstract-ops"]
        == manifest.repos["abstract-ops"].version
    )
    assert _parse_semver(DEFAULT_REPO_VERSION_OVERRIDES["abstract-ops"]) >= (2, 1, 0)


@pytest.mark.ac("AC-04")
def test_release_audit_cohort_version_overrides_for_abstract_ops_v200(
    tmp_path: Path,
) -> None:
    """Verify dynamic cohort override resolution for abstract-ops."""
    expected_abs_ver = DEFAULT_REPO_VERSION_OVERRIDES["abstract-ops"]
    ws = _seed_sdlc_workspace(tmp_path, version="1.0.0", create_symlinks=False)
    abs_dir = ws / "abstract-ops"
    (abs_dir / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (abs_dir / "src" / "abstract_ops").mkdir(parents=True, exist_ok=True)
    (abs_dir / "docs").mkdir(parents=True, exist_ok=True)
    (abs_dir / ".github" / "workflows" / "ci.yml").write_text(
        "name: CI\non: [push]\n", encoding="utf-8"
    )
    (abs_dir / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        f'[project]\nname = "abstract-ops"\nversion = "{expected_abs_ver}"\n',
        encoding="utf-8",
    )
    (abs_dir / "README.md").write_text(
        (ws / "sandbox-init" / "README.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (abs_dir / "docs" / "ENGINEERING_PROFILE.md").write_text(
        (ws / "sandbox-init" / "docs" / "ENGINEERING_PROFILE.md").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    (abs_dir / "src" / "abstract_ops" / "ok.py").write_text(
        'MSG = "clean abstract-ops v2 module"\n', encoding="utf-8"
    )
    rep = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        target_version="1.0.0",
        check_sdlc=True,
        check_goals=True,
    )
    expected_sb_ver = DEFAULT_REPO_VERSION_OVERRIDES.get("sandbox-init", "1.0.0")
    assert rep.passed is True, rep.model_dump_json(indent=2)
    assert rep.repo_versions_checked["sandbox-init"] == expected_sb_ver
    assert rep.repo_versions_checked["abstract-ops"] == expected_abs_ver


def test_release_audit_cohort_version_overrides_for_telemetry_ops(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected_tel_ver = DEFAULT_REPO_VERSION_OVERRIDES["telemetry-ops"]
    ws = _seed_sdlc_workspace(tmp_path, version="1.0.0", create_symlinks=False)
    tel_dir = ws / "telemetry-ops"
    (tel_dir / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (tel_dir / "src" / "telemetry_ops").mkdir(parents=True, exist_ok=True)
    (tel_dir / "docs").mkdir(parents=True, exist_ok=True)
    (tel_dir / ".github" / "workflows" / "ci.yml").write_text(
        "name: CI\non: [push]\n", encoding="utf-8"
    )
    (tel_dir / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        f'[project]\nname = "telemetry-ops"\nversion = "{expected_tel_ver}"\n',
        encoding="utf-8",
    )
    (tel_dir / "README.md").write_text(
        (ws / "sandbox-init" / "README.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tel_dir / "docs" / "ENGINEERING_PROFILE.md").write_text(
        (ws / "sandbox-init" / "docs" / "ENGINEERING_PROFILE.md").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    (tel_dir / "src" / "telemetry_ops" / "ok.py").write_text(
        'MSG = "clean telemetry module"\n', encoding="utf-8"
    )

    rep = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        all_repos=True,
        target_version="1.0.0",
        check_sdlc=True,
        check_goals=True,
    )
    expected_sb_ver = DEFAULT_REPO_VERSION_OVERRIDES.get("sandbox-init", "1.0.0")
    assert rep.passed is True, rep.model_dump_json(indent=2)
    assert rep.repo_versions_checked["sandbox-init"] == expected_sb_ver
    assert rep.repo_versions_checked["telemetry-ops"] == expected_tel_ver

    rc_bad = main(
        [
            "--projects-root",
            str(ws),
            "--all-repos",
            "--target-version",
            "1.0.0",
            "--repo-version",
            "telemetry-ops=9.9.9",
            "--format",
            "json",
        ]
    )
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert any(
        v["code"] == AuditViolationCode.VERSION_MISMATCH
        and v["repo"] == "telemetry-ops"
        for v in bad_payload["violations"]
    )


@pytest.mark.slow
@pytest.mark.ac("AC-04")
@pytest.mark.skipif(
    not (REPO_ROOT.parent / "spanskikh" / "cluster_manifest.json").is_file(),
    reason="Sibling spanskikh cluster_manifest.json absent in standalone clone",
)
def test_release_audit_check_manifest_passes_on_live_workspace(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = main(["--check-manifest", "--format", "json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["violations"] == []


@pytest.mark.ac("AC-04")
def test_release_audit_check_manifest_catches_version_and_test_drift(
    tmp_path: Path,
) -> None:
    ws = _seed_mini_workspace(tmp_path, version="1.0.0")
    sandbox_pkg = ws / "sandbox-init" / "src" / "sandbox_init"
    manifest_data = {
        "schema_version": "1.0.0",
        "cluster_release": "CR-046",
        "repos": {
            "spanskikh": {
                "version": "1.0.0",
                "role": "governance_hub",
                "mcp_tools": [],
                "offline_test_count": 1,
            },
            "sandbox-init": {
                "version": "2.0.0",
                "role": "orchestrator_mcp",
                "mcp_tools": ["check_cluster_plan"],
                "offline_test_count": 50,
            },
        },
        "redteam_families": ["prompt_injection_override"],
        "redteam_cases": 5,
        "uat_scenarios": ["UAT-1"],
        "golden_scenarios": ["sat"],
        "total_disjoint_tools": 1,
        "total_offline_tests": 51,
    }
    manifest_text = json.dumps(manifest_data, indent=2, sort_keys=True) + "\n"
    (ws / "spanskikh" / "cluster_manifest.json").write_text(
        manifest_text, encoding="utf-8"
    )
    (sandbox_pkg / "_fallback_manifest.json").write_text(
        '{"drifted": true}\n', encoding="utf-8"
    )
    (ws / "sandbox-init" / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "sandbox-init" / "tests" / "test_ok.py").write_text(
        "def test_one() -> None:\n    assert True\n", encoding="utf-8"
    )
    (ws / "spanskikh" / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "spanskikh" / "tests" / "test_hub.py").write_text(
        "def test_hub() -> None:\n    assert True\n", encoding="utf-8"
    )

    rep = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
    )
    assert rep.passed is False
    codes = {v.code for v in rep.violations}
    assert AuditViolationCode.MANIFEST_DRIFT in codes
    details = " | ".join(v.detail for v in rep.violations)
    assert "fallback" in details.lower()
    assert "version" in details.lower()
    assert "pytest" in details.lower()


def _load_release_audit_module() -> Any:
    """Load sandbox_init.release_audit dynamically for CR-049 contract tests."""
    return importlib.import_module("sandbox_init.release_audit")


def _seed_manifest_two_repo_workspace(
    base: Path,
    *,
    hub_ver: str = "1.1.0",
    sb_ver: str = "1.3.0",
    hub_tests: int = 2,
    sb_tests: int = 3,
    init_dunder_ver: str | None = "1.3.0",
    sb_changelog_ver: str | None = None,
    releases_top_ver: str | None = None,
) -> Path:
    """Seed a clean 2-repo workspace with synced manifest, tests, and docs."""
    ws = _seed_mini_workspace(base, version=hub_ver)
    effective_sb_changelog = sb_changelog_ver or sb_ver
    effective_rel_top = releases_top_ver or hub_ver

    (ws / "spanskikh" / "RELEASES.md").write_text(
        f"# Releases\n\n## Release `v{effective_rel_top}` (Released)\n"
        "- Covers CR-028, BUG-001, CAPA-001, and FEAT-001.\n",
        encoding="utf-8",
    )
    (ws / "spanskikh" / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [{hub_ver}] - CR-028 (FEAT-001, BUG-001, CAPA-001)\n",
        encoding="utf-8",
    )
    (ws / "sandbox-init" / "pyproject.toml").write_text(
        f'[project]\nname = "sandbox-init"\nversion = "{sb_ver}"\n',
        encoding="utf-8",
    )
    (ws / "sandbox-init" / "CHANGELOG.md").write_text(
        f"# Changelog\n\n"
        f"## [{effective_sb_changelog}] - CR-028 (FEAT-001, BUG-001, CAPA-001)\n",
        encoding="utf-8",
    )

    sandbox_pkg = ws / "sandbox-init" / "src" / "sandbox_init"
    if init_dunder_ver is not None:
        (sandbox_pkg / "__init__.py").write_text(
            f'"""Sandbox init package."""\n\n__version__ = "{init_dunder_ver}"\n',
            encoding="utf-8",
        )

    manifest_data: dict[str, Any] = {
        "schema_version": "1.0.0",
        "cluster_release": "CR-049",
        "repos": {
            "spanskikh": {
                "version": hub_ver,
                "role": "governance_hub",
                "mcp_tools": [],
                "offline_test_count": hub_tests,
            },
            "sandbox-init": {
                "version": sb_ver,
                "role": "orchestrator_mcp",
                "mcp_tools": ["check_cluster_plan"],
                "offline_test_count": sb_tests,
            },
        },
        "redteam_families": ["prompt_injection_override"],
        "redteam_cases": 5,
        "uat_scenarios": ["UAT-1"],
        "golden_scenarios": ["sat"],
        "total_disjoint_tools": 1,
        "total_offline_tests": hub_tests + sb_tests,
    }
    manifest_text = json.dumps(manifest_data, indent=2, sort_keys=True) + "\n"
    (ws / "spanskikh" / "cluster_manifest.json").write_text(
        manifest_text, encoding="utf-8"
    )
    (sandbox_pkg / "_fallback_manifest.json").write_text(
        manifest_text, encoding="utf-8"
    )

    sb_test_lines = "\n\n".join(
        f"def test_sb_{idx}() -> None:\n    assert True"
        for idx in range(sb_tests)
    )
    (ws / "sandbox-init" / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "sandbox-init" / "tests" / "test_sb.py").write_text(
        sb_test_lines + "\n", encoding="utf-8"
    )

    hub_test_lines = "\n\n".join(
        f"def test_hub_{idx}() -> None:\n    assert True"
        for idx in range(hub_tests)
    )
    (ws / "spanskikh" / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "spanskikh" / "tests" / "test_hub.py").write_text(
        hub_test_lines + "\n", encoding="utf-8"
    )
    return ws


def _seed_test_runs_db(
    db_path: Path,
    rows: list[tuple[str, str, str, str, int, int, int, datetime]],
) -> None:
    """Create a DuckDB telemetry file and insert deterministic test_runs."""
    from sandbox_init.test_planner import TestTelemetryStore

    store = TestTelemetryStore(db_path)
    store.close()
    conn = duckdb.connect(str(db_path), read_only=False)
    try:
        conn.executemany(
            "INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    finally:
        conn.close()


@pytest.mark.ac("AC-04")
def test_full_regression_gate_duckdb_enforcement_and_masking_prevention(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CAPA-024 DuckDB full-regression gate catches every bypass mode."""
    audit_mod = _load_release_audit_module()
    gate_code = audit_mod.AuditViolationCode.FULL_REGRESSION_GATE_FAILURE

    ws = _seed_manifest_two_repo_workspace(tmp_path / "ws")
    missing_db = tmp_path / "missing_telemetry.duckdb"

    # 1. Missing telemetry DB must fail closed
    rep_missing = audit_mod.run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
        require_full_regression=True,
        telemetry_db=missing_db,
    )
    assert rep_missing.passed is False
    assert gate_code in {v.code for v in rep_missing.violations}

    # 2. Missing repository row in test_runs must fail closed
    t0 = datetime(2026, 12, 14, 8, 0, 0)
    db_path = tmp_path / "telemetry_gate.duckdb"
    _seed_test_runs_db(
        db_path,
        [("r-hub-1", "spanskikh", "aaa", "tier-3", 500, 2, 0, t0)],
    )
    rep_partial = audit_mod.run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
        require_full_regression=True,
        telemetry_db=db_path,
    )
    assert rep_partial.passed is False
    assert gate_code in {v.code for v in rep_partial.violations}

    # 3. Newer dynamic/tier-1 run must NOT be masked by an older tier-3 run
    t1 = t0 + timedelta(minutes=5)
    t2 = t0 + timedelta(minutes=10)
    conn = duckdb.connect(str(db_path), read_only=False)
    try:
        conn.executemany(
            "INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("r-sb-t3", "sandbox-init", "aaa", "tier-3", 900, 3, 0, t1),
                ("r-sb-dyn", "sandbox-init", "bbb", "dynamic", 200, 1, 0, t2),
            ],
        )
    finally:
        conn.close()

    rep_masked = audit_mod.run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
        require_full_regression=True,
        telemetry_db=db_path,
    )
    assert rep_masked.passed is False
    assert gate_code in {v.code for v in rep_masked.violations}

    # 4. Latest tier-3 run with failed_count > 0 must fail closed
    t3 = t0 + timedelta(minutes=15)
    conn = duckdb.connect(str(db_path), read_only=False)
    try:
        conn.execute(
            "INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-sb-fail", "sandbox-init", "ccc", "tier-3", 950, 3, 1, t3),
        )
    finally:
        conn.close()

    rep_failed = audit_mod.run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
        require_full_regression=True,
        telemetry_db=db_path,
    )
    assert rep_failed.passed is False
    assert gate_code in {v.code for v in rep_failed.violations}

    # 5. Latest tier-3 run below manifest offline_test_count floor must fail
    t4 = t0 + timedelta(minutes=20)
    conn = duckdb.connect(str(db_path), read_only=False)
    try:
        conn.execute(
            "INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-sb-low", "sandbox-init", "ddd", "tier-3", 400, 1, 0, t4),
        )
    finally:
        conn.close()

    rep_low = audit_mod.run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
        require_full_regression=True,
        telemetry_db=db_path,
    )
    assert rep_low.passed is False
    assert gate_code in {v.code for v in rep_low.violations}

    # 6. Green latest tier-3 across all repos passes on tier-3, fails on tier-1
    t5 = t0 + timedelta(minutes=25)
    conn = duckdb.connect(str(db_path), read_only=False)
    try:
        conn.execute(
            "INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-sb-ok", "sandbox-init", "eee", "tier-3", 900, 3, 0, t5),
        )
    finally:
        conn.close()

    rep_tier_bypass = audit_mod.run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
        require_full_regression=True,
        telemetry_db=db_path,
        tier="tier-1",
    )
    assert rep_tier_bypass.passed is False
    assert gate_code in {v.code for v in rep_tier_bypass.violations}

    rep_ok = audit_mod.run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
        require_full_regression=True,
        telemetry_db=db_path,
        tier="tier-3",
    )
    assert rep_ok.passed is True, rep_ok.model_dump_json(indent=2)
    assert rep_ok.full_regression_checked is True

    rc_cli = audit_mod.main(
        [
            "--projects-root",
            str(ws),
            "--repo-root",
            str(ws / "sandbox-init"),
            "--check-manifest",
            "--require-full-regression",
            "--telemetry-db",
            str(db_path),
            "--format",
            "json",
        ]
    )
    assert rc_cli == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["full_regression_checked"] is True


@pytest.mark.ac("AC-04")
def test_major_bump_auto_triggers_full_regression_git_and_releases_fallback(
    tmp_path: Path,
) -> None:
    """Verify major bump triggers CAPA-024 gate via git tags and RELEASES.md."""
    audit_mod = _load_release_audit_module()
    gate_code = audit_mod.AuditViolationCode.FULL_REGRESSION_GATE_FAILURE

    # Path A: .git tag v1.0.0 with manifest bumped to 2.0.0
    if shutil.which("git") is not None:
        ws_git = _seed_manifest_two_repo_workspace(
            tmp_path / "ws_git",
            hub_ver="1.1.0",
            sb_ver="2.0.0",
            init_dunder_ver="2.0.0",
            releases_top_ver="1.1.0",
        )
        sb_dir = ws_git / "sandbox-init"
        subprocess.run(["git", "init", "-b", "main", str(sb_dir)], check=True)
        subprocess.run(
            ["git", "-C", str(sb_dir), "config", "user.email", "t@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(sb_dir), "config", "user.name", "Tester"],
            check=True,
        )
        subprocess.run(["git", "-C", str(sb_dir), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(sb_dir), "commit", "-m", "seed"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(sb_dir),
                "-c",
                "tag.gpgSign=false",
                "tag",
                "-a",
                "v1.0.0",
                "-m",
                "v1.0.0",
            ],
            check=True,
        )

        rep_auto_fail = audit_mod.run_release_audit(
            projects_root=ws_git,
            repo_root=sb_dir,
            check_manifest=True,
            require_full_regression=False,
            telemetry_db=tmp_path / "no_db_git.duckdb",
        )
        assert rep_auto_fail.passed is False
        assert rep_auto_fail.full_regression_checked is True
        assert any("sandbox-init" in item for item in rep_auto_fail.major_bump_detected)
        assert gate_code in {v.code for v in rep_auto_fail.violations}

        db_git = tmp_path / "git_green.duckdb"
        t0 = datetime(2026, 12, 14, 9, 0, 0)
        _seed_test_runs_db(
            db_git,
            [
                ("r1", "spanskikh", "aaa", "tier-3", 300, 2, 0, t0),
                ("r2", "sandbox-init", "aaa", "tier-3", 500, 3, 0, t0),
            ],
        )
        rep_auto_ok = audit_mod.run_release_audit(
            projects_root=ws_git,
            repo_root=sb_dir,
            check_manifest=True,
            require_full_regression=False,
            telemetry_db=db_git,
        )
        assert rep_auto_ok.passed is True, rep_auto_ok.model_dump_json(indent=2)
        assert rep_auto_ok.full_regression_checked is True

        # INVARIANT: Already-tagged v2.0.0 repo must not false-trigger gate.
        subprocess.run(
            [
                "git",
                "-C",
                str(sb_dir),
                "-c",
                "tag.gpgSign=false",
                "tag",
                "-a",
                "v2.0.0",
                "-m",
                "v2.0.0",
            ],
            check=True,
        )
        rep_tagged = audit_mod.run_release_audit(
            projects_root=ws_git,
            repo_root=sb_dir,
            check_manifest=True,
            require_full_regression=False,
            telemetry_db=tmp_path / "no_db_tagged.duckdb",
        )
        assert rep_tagged.passed is True, rep_tagged.model_dump_json(indent=2)
        assert rep_tagged.major_bump_detected == []

    # Path B: No .git directory -> RELEASES.md fallback detects major bump
    ws_rel = _seed_manifest_two_repo_workspace(
        tmp_path / "ws_releases",
        hub_ver="2.0.0",
        sb_ver="1.3.0",
        init_dunder_ver="1.3.0",
        releases_top_ver="1.0.0",
    )
    rep_rel_fail = audit_mod.run_release_audit(
        projects_root=ws_rel,
        repo_root=ws_rel / "sandbox-init",
        check_manifest=True,
        require_full_regression=False,
        telemetry_db=tmp_path / "no_db_rel.duckdb",
    )
    assert rep_rel_fail.passed is False
    assert rep_rel_fail.full_regression_checked is True
    assert rep_rel_fail.major_bump_detected
    assert gate_code in {v.code for v in rep_rel_fail.violations}

    db_rel = tmp_path / "rel_green.duckdb"
    t1 = datetime(2026, 12, 14, 9, 30, 0)
    _seed_test_runs_db(
        db_rel,
        [
            ("r1", "spanskikh", "aaa", "tier-3", 300, 2, 0, t1),
            ("r2", "sandbox-init", "aaa", "tier-3", 500, 3, 0, t1),
        ],
    )
    rep_rel_ok = audit_mod.run_release_audit(
        projects_root=ws_rel,
        repo_root=ws_rel / "sandbox-init",
        check_manifest=True,
        require_full_regression=False,
        telemetry_db=db_rel,
    )
    assert rep_rel_ok.passed is True, rep_rel_ok.model_dump_json(indent=2)
    assert rep_rel_ok.full_regression_checked is True


@pytest.mark.ac("AC-05")
def test_check_manifest_enforces_init_dunder_version_and_changelog_semver(
    tmp_path: Path,
) -> None:
    """Verify CAPA-025 enforces __init__.__version__ and CHANGELOG SemVer."""
    ws = _seed_manifest_two_repo_workspace(
        tmp_path / "ws_semver",
        hub_ver="1.1.0",
        sb_ver="1.3.0",
        init_dunder_ver="1.3.0",
    )

    ok_rep = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
    )
    assert ok_rep.passed is True, ok_rep.model_dump_json(indent=2)

    # 1. CHANGELOG.md top SemVer mismatch triggers MANIFEST_DRIFT
    changelog_path = ws / "sandbox-init" / "CHANGELOG.md"
    orig_changelog = changelog_path.read_text(encoding="utf-8")
    changelog_path.write_text(
        "# Changelog\n\n## [1.2.0] - CR-028 (FEAT-001, BUG-001, CAPA-001)\n",
        encoding="utf-8",
    )
    cl_rep = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
    )
    assert cl_rep.passed is False
    assert any(
        v.code == AuditViolationCode.MANIFEST_DRIFT and "CHANGELOG.md" in v.file
        for v in cl_rep.violations
    )

    # 2. src/sandbox_init/__init__.py:__version__ mismatch triggers MANIFEST_DRIFT
    changelog_path.write_text(orig_changelog, encoding="utf-8")
    init_path = ws / "sandbox-init" / "src" / "sandbox_init" / "__init__.py"
    orig_init = init_path.read_text(encoding="utf-8")
    init_path.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    init_rep = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
    )
    assert init_rep.passed is False
    assert any(
        v.code == AuditViolationCode.MANIFEST_DRIFT and "__init__.py" in v.file
        for v in init_rep.violations
    )

    # 3. Top ## [Unreleased] banner above matching ## [1.3.0] must pass cleanly
    init_path.write_text(orig_init, encoding="utf-8")
    changelog_path.write_text(
        "# Changelog\n\n## [Unreleased]\n\n- Pending notes.\n\n"
        "## [1.3.0] - CR-028 (FEAT-001, BUG-001, CAPA-001)\n",
        encoding="utf-8",
    )
    unrel_rep = run_release_audit(
        projects_root=ws,
        repo_root=ws / "sandbox-init",
        check_manifest=True,
    )
    assert unrel_rep.passed is True, unrel_rep.model_dump_json(indent=2)


@pytest.mark.ac("AC-04")
@pytest.mark.ac("AC-05")
def test_cr049_target_versions_dunder_version_and_devprocess_rules() -> None:
    """Verify dynamic manifest cohort parity, CR-050 SemVer floors, and CAPAs."""
    manifest = load_cluster_manifest(prefer_sibling=False, verify=True)
    live_manifest = load_cluster_manifest(prefer_sibling=True, verify=True)

    # INVARIANT: Bundled fallback and live hub manifest must track identical versions.
    assert manifest.cluster_release == live_manifest.cluster_release
    cr_match = _CR_RELEASE_RE.fullmatch(manifest.cluster_release)
    assert cr_match is not None and int(cr_match.group(1)) >= 50, (
        f"Expected cluster_release >= CR-050, got {manifest.cluster_release!r}"
    )

    sb_ver = manifest.repos["sandbox-init"].version
    hub_ver = manifest.repos["spanskikh"].version
    assert getattr(sandbox_init, "__version__", None) == sb_ver
    assert DEFAULT_REPO_VERSION_OVERRIDES["sandbox-init"] == sb_ver
    assert DEFAULT_REPO_VERSION_OVERRIDES["spanskikh"] == hub_ver

    cr050_floors: dict[str, tuple[int, int, int]] = {
        "sandbox-init": (1, 4, 0),
        "spanskikh": (1, 2, 0),
        "abstract-ops": (2, 1, 0),
        "interview-ops": (1, 1, 0),
        "hostel-ops": (1, 1, 0),
        "logistics-ops": (2, 1, 0),
        "telemetry-ops": (0, 2, 0),
    }
    for repo_name, floor in cr050_floors.items():
        actual_ver = manifest.repos[repo_name].version
        assert actual_ver == live_manifest.repos[repo_name].version
        assert _parse_semver(actual_ver) >= floor, (
            f"{repo_name}: version {actual_ver!r} < CR-050 floor {floor}"
        )

    hub_dir = REPO_ROOT.parent / "spanskikh"
    devp_path = hub_dir / "DEVPROCESS.md"
    if devp_path.is_file():
        devp_text = devp_path.read_text(encoding="utf-8")
        assert "CAPA-024" in devp_text
        assert "CAPA-025" in devp_text

    releases_path = hub_dir / "RELEASES.md"
    if releases_path.is_file():
        rel_text = releases_path.read_text(encoding="utf-8")
        assert f"## Release `v{hub_ver}`" in rel_text
        assert manifest.cluster_release in rel_text
