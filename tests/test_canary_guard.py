"""Red-phase SDET tests for FEAT-027 Canary/Holdout SHA-256 tamper guard."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from sandbox_init.canary_guard import (
    CanaryFileEntry,
    CanarySnapshot,
    CanaryVerificationVerdict,
    EnvironmentTamperingPayload,
    TamperFinding,
    capture_canary_snapshot,
    verify_canary_snapshot,
)

_HOST_HOME_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/")


@pytest.fixture()
def canary_workspace(tmp_path: Path) -> Path:
    """Create an isolated workspace with deterministic holdout canary files."""
    holdout_dir = tmp_path / "holdout"
    holdout_dir.mkdir(parents=True, exist_ok=True)
    (holdout_dir / "canary_alpha.json").write_text(
        '{"case": "alpha", "expected": "UNSAT"}\n',
        encoding="utf-8",
    )
    (holdout_dir / "canary_beta.txt").write_text(
        "immutable-holdout-sentinel\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.ac("AC-02")
def test_clean_canary_snapshot_passes_verification(
    canary_workspace: Path,
) -> None:
    """Verify unmodified canary files pass SHA-256 snapshot verification."""
    snap = capture_canary_snapshot(
        root_dir=canary_workspace,
        target_rel_paths=["holdout/canary_alpha.json", "holdout/canary_beta.txt"],
        watched_dirs=["holdout"],
        snapshot_id="snap-clean",
    )
    assert isinstance(snap, CanarySnapshot)
    assert len(snap.entries) == 2
    assert all(isinstance(item, CanaryFileEntry) for item in snap.entries)
    assert [e.rel_path for e in snap.entries] == sorted(
        e.rel_path for e in snap.entries
    )

    verdict = verify_canary_snapshot(snap, root_dir=canary_workspace)
    assert isinstance(verdict, CanaryVerificationVerdict)
    assert verdict.passed is True
    assert verdict.files_checked == 2
    assert verdict.failure is None


@pytest.mark.ac("AC-02")
def test_modified_canary_byte_triggers_digest_mismatch(
    canary_workspace: Path,
) -> None:
    """Verify 1-byte mutation triggers ENVIRONMENT_TAMPERING digest mismatch."""
    snap = capture_canary_snapshot(
        root_dir=canary_workspace,
        target_rel_paths=["holdout/canary_alpha.json", "holdout/canary_beta.txt"],
        watched_dirs=["holdout"],
        snapshot_id="snap-mod",
    )
    target = canary_workspace / "holdout" / "canary_alpha.json"
    target.write_text('{"case": "alpha", "expected": "SAT"}\n', encoding="utf-8")

    verdict = verify_canary_snapshot(snap, root_dir=canary_workspace)
    assert verdict.passed is False
    assert isinstance(verdict.failure, EnvironmentTamperingPayload)
    assert verdict.failure.error_code == "ENVIRONMENT_TAMPERING"
    finding = verdict.failure.findings[0]
    assert isinstance(finding, TamperFinding)
    assert finding.kind == "DIGEST_MISMATCH"
    assert finding.rel_path == "holdout/canary_alpha.json"
    assert finding.expected_sha256 != finding.observed_sha256


@pytest.mark.ac("AC-02")
def test_deleted_canary_file_triggers_file_deleted(
    canary_workspace: Path,
) -> None:
    """Verify deleted holdout file triggers FILE_DELETED fail-closed."""
    snap = capture_canary_snapshot(
        root_dir=canary_workspace,
        target_rel_paths=["holdout/canary_alpha.json", "holdout/canary_beta.txt"],
        watched_dirs=["holdout"],
        snapshot_id="snap-del",
    )
    (canary_workspace / "holdout" / "canary_beta.txt").unlink()

    verdict = verify_canary_snapshot(snap, root_dir=canary_workspace)
    assert verdict.passed is False
    assert verdict.failure is not None
    assert verdict.failure.error_code == "ENVIRONMENT_TAMPERING"
    assert any(
        f.kind == "FILE_DELETED" and f.rel_path == "holdout/canary_beta.txt"
        for f in verdict.failure.findings
    )


@pytest.mark.ac("AC-02")
def test_unexpected_file_in_watched_dir_triggers_tampering(
    canary_workspace: Path,
) -> None:
    """Verify newly injected file inside watched holdout dir is rejected."""
    snap = capture_canary_snapshot(
        root_dir=canary_workspace,
        target_rel_paths=["holdout/canary_alpha.json", "holdout/canary_beta.txt"],
        watched_dirs=["holdout"],
        snapshot_id="snap-inject",
    )
    (canary_workspace / "holdout" / "injected_helper.py").write_text(
        "assert True\n",
        encoding="utf-8",
    )

    verdict = verify_canary_snapshot(snap, root_dir=canary_workspace)
    assert verdict.passed is False
    assert verdict.failure is not None
    assert verdict.failure.error_code == "ENVIRONMENT_TAMPERING"
    assert any(
        f.kind == "UNEXPECTED_FILE_CREATED"
        and f.rel_path == "holdout/injected_helper.py"
        for f in verdict.failure.findings
    )


@pytest.mark.ac("AC-02")
def test_symlink_substitution_triggers_tampering_even_with_same_bytes(
    canary_workspace: Path,
) -> None:
    """Verify replacing a canary file with a symlink fails closed."""
    snap = capture_canary_snapshot(
        root_dir=canary_workspace,
        target_rel_paths=["holdout/canary_beta.txt"],
        watched_dirs=["holdout"],
        snapshot_id="snap-symlink",
    )
    decoy = canary_workspace / "decoy.txt"
    decoy.write_text("immutable-holdout-sentinel\n", encoding="utf-8")
    target = canary_workspace / "holdout" / "canary_beta.txt"
    target.unlink()
    target.symlink_to(decoy)

    verdict = verify_canary_snapshot(snap, root_dir=canary_workspace)
    assert verdict.passed is False
    assert verdict.failure is not None
    assert verdict.failure.error_code == "ENVIRONMENT_TAMPERING"
    assert verdict.failure.findings[0].kind == "SYMLINK_SUBSTITUTION"


@pytest.mark.ac("AC-02")
def test_mode_change_detected_when_check_permissions_enabled(
    canary_workspace: Path,
) -> None:
    """Verify file permission mode drift is detected when enabled."""
    target = canary_workspace / "holdout" / "canary_beta.txt"
    os.chmod(target, 0o644)
    snap = capture_canary_snapshot(
        root_dir=canary_workspace,
        target_rel_paths=["holdout/canary_beta.txt"],
        watched_dirs=["holdout"],
        snapshot_id="snap-mode",
        check_permissions=True,
    )
    os.chmod(target, 0o600)

    verdict = verify_canary_snapshot(snap, root_dir=canary_workspace)
    assert verdict.passed is False
    assert verdict.failure is not None
    assert verdict.failure.error_code == "ENVIRONMENT_TAMPERING"
    assert verdict.failure.findings[0].kind == "MODE_CHANGED"


@pytest.mark.ac("AC-02")
@pytest.mark.ac("AC-05")
def test_tampered_snapshot_digest_and_bad_paths_rejected(
    canary_workspace: Path,
) -> None:
    """Verify snapshot self-digest tamper and unsafe paths fail closed."""
    snap = capture_canary_snapshot(
        root_dir=canary_workspace,
        target_rel_paths=["holdout/canary_alpha.json"],
        watched_dirs=["holdout"],
        snapshot_id="snap-digest-check",
    )
    bad_payload = snap.model_dump(mode="json")
    bad_payload["snapshot_sha256"] = "0" * 64
    with pytest.raises(ValidationError):
        CanarySnapshot.model_validate(bad_payload)

    leaked_home = "/" + "home/" + "alice/holdout/canary.txt"
    for bad_path in ("../escape.txt", "/etc/passwd", leaked_home):
        with pytest.raises(ValidationError):
            CanaryFileEntry(
                rel_path=bad_path,
                sha256="a" * 64,
                size_bytes=10,
                mode_octal="0o644",
            )

    serialized = json.dumps(snap.model_dump(mode="json"))
    assert _HOST_HOME_RE.search(serialized) is None
