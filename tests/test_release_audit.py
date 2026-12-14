from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from sandbox_init.release_audit import (
    DEFAULT_REPO_VERSION_OVERRIDES,
    AuditViolationCode,
    main,
    run_release_audit,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_release_audit.sh"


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
    (spanskikh / "docs" / "DEFECTS_AND_CAPA.md").write_text(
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
    (app_dir / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        '[project]\nname = "sandbox-init"\nversion = "1.0.0"\n',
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
    (spanskikh / "pyproject.toml").write_text(
        pep517 + f'[project]\nname = "spanskikh"\nversion = "{version}"\n',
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
    (spanskikh / "docs" / "DEFECTS_AND_CAPA.md").write_text(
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
        "- Mapped to DEFECTS_AND_CAPA.md and CAPA-014.\n\n"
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
        pep517 + f'[project]\nname = "sandbox-init"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (repo / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [{version}] - CR-032 (FEAT-001, BUG-001, CAPA-001)\n",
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
    (ws_gap / "spanskikh" / "docs" / "DEFECTS_AND_CAPA.md").write_text(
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
    (ws_open / "spanskikh" / "docs" / "DEFECTS_AND_CAPA.md").write_text(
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


def test_default_repo_version_overrides_telemetry_and_abstract_ops() -> None:
    assert DEFAULT_REPO_VERSION_OVERRIDES["telemetry-ops"] == "0.2.0"
    assert DEFAULT_REPO_VERSION_OVERRIDES["abstract-ops"] == "2.0.0"


def test_release_audit_cohort_version_overrides_for_abstract_ops_v200(
    tmp_path: Path,
) -> None:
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
        '[project]\nname = "abstract-ops"\nversion = "2.0.0"\n',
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
    assert rep.passed is True, rep.model_dump_json(indent=2)
    assert rep.repo_versions_checked["sandbox-init"] == "1.0.0"
    assert rep.repo_versions_checked["abstract-ops"] == "2.0.0"


def test_release_audit_cohort_version_overrides_for_telemetry_ops(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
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
        '[project]\nname = "telemetry-ops"\nversion = "0.2.0"\n',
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
    assert rep.passed is True, rep.model_dump_json(indent=2)
    assert rep.repo_versions_checked["sandbox-init"] == "1.0.0"
    assert rep.repo_versions_checked["telemetry-ops"] == "0.2.0"

    rc_bad = main(
        [
            "--projects-root",
            str(ws),
            "--all-repos",
            "--target-version",
            "1.0.0",
            "--repo-version",
            "telemetry-ops=0.3.0",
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
