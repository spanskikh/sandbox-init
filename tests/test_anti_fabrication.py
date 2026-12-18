"""Red-phase SDET tests for FEAT-027 Claim-to-Log anti-fabrication gate."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from sandbox_init.anti_fabrication import (
    AgentClaim,
    ClaimMismatch,
    ClaimVerificationVerdict,
    ExecutionLogEvent,
    FabricationFailurePayload,
    parse_run_logged_event,
    verify_claims_against_logs,
)

_HOST_HOME_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/")
_DIGEST_A = hashlib.sha256(b"artifact-alpha").hexdigest()
_DIGEST_B = hashlib.sha256(b"artifact-beta").hexdigest()


def _sample_events() -> list[ExecutionLogEvent]:
    """Build deterministic ground-truth execution log events for testing."""
    return [
        ExecutionLogEvent(
            event_id="evt-pytest",
            command=".venv/bin/pytest -v -m 'not integration'",
            tool_name="pytest",
            exit_code=0,
            passed_count=42,
            failed_count=0,
            log_rel_path="logs/20261218-190000-100_pytest.log",
        ),
        ExecutionLogEvent(
            event_id="evt-sbom",
            command="python -m sandbox_init.sbom",
            tool_name="sbom_sanitizer",
            exit_code=0,
            artifact_rel_path="reports/sbom.json",
            artifact_sha256=_DIGEST_A,
            log_rel_path="logs/20261218-190001-101_sbom.log",
        ),
    ]


@pytest.mark.ac("AC-01")
def test_matching_claims_pass_with_zero_fabrications() -> None:
    """Verify truthful agent claims against logs pass with no failure."""
    events = _sample_events()
    claims = [
        AgentClaim(
            claim_id="c-exit",
            kind="command_exit_code",
            target_event_id="evt-pytest",
            claimed_exit_code=0,
        ),
        AgentClaim(
            claim_id="c-pytest",
            kind="pytest_summary",
            target_event_id="evt-pytest",
            claimed_passed_count=42,
            claimed_failed_count=0,
        ),
        AgentClaim(
            claim_id="c-tool",
            kind="tool_invoked",
            expected_tool_name="sbom_sanitizer",
        ),
        AgentClaim(
            claim_id="c-digest",
            kind="artifact_sha256",
            target_event_id="evt-sbom",
            claimed_artifact_rel_path="reports/sbom.json",
            claimed_artifact_sha256=_DIGEST_A,
        ),
    ]

    verdict = verify_claims_against_logs(claims, events)
    assert isinstance(verdict, ClaimVerificationVerdict)
    assert verdict.passed is True
    assert verdict.total_claims == 4
    assert verdict.verified_claims == 4
    assert verdict.failure is None


@pytest.mark.ac("AC-01")
@pytest.mark.parametrize(
    ("claim", "expected_reason"),
    [
        (
            AgentClaim(
                claim_id="c-forged-exit",
                kind="command_exit_code",
                target_event_id="evt-pytest",
                claimed_exit_code=1,
            ),
            "EXIT_CODE_MISMATCH",
        ),
        (
            AgentClaim(
                claim_id="c-inflated-pass",
                kind="pytest_summary",
                target_event_id="evt-pytest",
                claimed_passed_count=99,
                claimed_failed_count=0,
            ),
            "PYTEST_COUNT_MISMATCH",
        ),
        (
            AgentClaim(
                claim_id="c-ghost-tool",
                kind="tool_invoked",
                expected_tool_name="nonexistent_verifier_tool",
            ),
            "UNLOGGED_TOOL_INVOCATION",
        ),
        (
            AgentClaim(
                claim_id="c-bad-sha",
                kind="artifact_sha256",
                target_event_id="evt-sbom",
                claimed_artifact_rel_path="reports/sbom.json",
                claimed_artifact_sha256=_DIGEST_B,
            ),
            "ARTIFACT_DIGEST_MISMATCH",
        ),
        (
            AgentClaim(
                claim_id="c-missing-evt",
                kind="command_exit_code",
                target_event_id="evt-does-not-exist",
                claimed_exit_code=0,
            ),
            "MISSING_LOG_EVENT",
        ),
    ],
)
def test_fabricated_claims_emit_fabrication_detected(
    claim: AgentClaim,
    expected_reason: str,
) -> None:
    """Verify every fabrication vector fails closed with FABRICATION_DETECTED."""
    verdict = verify_claims_against_logs([claim], _sample_events())
    assert verdict.passed is False
    assert verdict.verified_claims == 0
    assert isinstance(verdict.failure, FabricationFailurePayload)
    assert verdict.failure.error_code == "FABRICATION_DETECTED"
    assert verdict.failure.fabrication_count == 1
    mismatch = verdict.failure.mismatches[0]
    assert isinstance(mismatch, ClaimMismatch)
    assert mismatch.claim_id == claim.claim_id
    assert mismatch.reason_code == expected_reason


@pytest.mark.ac("AC-01")
def test_ambiguous_log_match_fails_closed() -> None:
    """Verify claims matching multiple conflicting events fail closed."""
    events = [
        ExecutionLogEvent(
            event_id="evt-1",
            command=".venv/bin/pytest -q",
            tool_name="pytest",
            exit_code=0,
        ),
        ExecutionLogEvent(
            event_id="evt-2",
            command=".venv/bin/pytest -q",
            tool_name="pytest",
            exit_code=1,
        ),
    ]
    claim = AgentClaim(
        claim_id="c-ambig",
        kind="command_exit_code",
        expected_command=".venv/bin/pytest -q",
        claimed_exit_code=0,
    )

    verdict = verify_claims_against_logs([claim], events)
    assert verdict.passed is False
    assert verdict.failure is not None
    assert verdict.failure.error_code == "FABRICATION_DETECTED"
    assert verdict.failure.mismatches[0].reason_code == "AMBIGUOUS_LOG_MATCH"


@pytest.mark.ac("AC-05")
def test_models_enforce_extra_forbid_frozen_and_path_hygiene() -> None:
    """Verify Pydantic v2 extra='forbid', immutability, and path hygiene."""
    with pytest.raises(ValidationError):
        ExecutionLogEvent(
            event_id="evt-extra",
            command="pytest",
            exit_code=0,
            unexpected_field="nope",  # type: ignore[call-arg]
        )

    event = _sample_events()[0]
    with pytest.raises(ValidationError):
        event.exit_code = 2

    leaked_home = "/" + "home/" + "alice/projects/logs/run.log"
    with pytest.raises(ValidationError):
        ExecutionLogEvent(
            event_id="evt-leak",
            command="pytest",
            exit_code=0,
            log_rel_path=leaked_home,
        )

    with pytest.raises(ValidationError):
        AgentClaim(
            claim_id="c-leak",
            kind="artifact_sha256",
            claimed_artifact_rel_path="../escape/secret.json",
            claimed_artifact_sha256=_DIGEST_A,
        )


@pytest.mark.ac("AC-01")
@pytest.mark.ac("AC-05")
def test_parse_run_logged_event_extracts_exit_code_and_pytest_counts(
    tmp_path: Path,
) -> None:
    """Verify run_logged.sh adapter extracts exit code and pytest totals."""
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / "20261218-190500-42_verify.log"
    log_file.write_text(
        "=== stdout ===\n"
        "12 passed, 2 failed, 1 skipped in 1.42s\n"
        "=== stderr ===\n"
        "EXIT_CODE: 1\n",
        encoding="utf-8",
    )

    event = parse_run_logged_event(
        log_file,
        repo_root=tmp_path,
        event_id="evt-parsed",
        command=".venv/bin/pytest -q",
    )
    assert event.exit_code == 1
    assert event.passed_count == 12
    assert event.failed_count == 2
    assert event.log_rel_path == "logs/20261218-190500-42_verify.log"
    serialized = json.dumps(event.model_dump(mode="json"))
    assert _HOST_HOME_RE.search(serialized) is None
