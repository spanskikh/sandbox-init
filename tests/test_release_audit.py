from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from sandbox_init.release_audit import (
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
