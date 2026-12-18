"""Deterministic Claim-to-Log anti-fabrication verifier (FEAT-027)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

__all__ = [
    "ClaimKind",
    "MismatchReasonCode",
    "ExecutionLogEvent",
    "AgentClaim",
    "ClaimMismatch",
    "FabricationFailurePayload",
    "ClaimVerificationVerdict",
    "verify_claims_against_logs",
    "parse_run_logged_event",
    "main",
]

ClaimKind = Literal[
    "command_exit_code",
    "pytest_summary",
    "tool_invoked",
    "artifact_sha256",
]

MismatchReasonCode = Literal[
    "MISSING_LOG_EVENT",
    "EXIT_CODE_MISMATCH",
    "PYTEST_COUNT_MISMATCH",
    "UNLOGGED_TOOL_INVOCATION",
    "ARTIFACT_DIGEST_MISMATCH",
    "AMBIGUOUS_LOG_MATCH",
]

_HOST_PATH_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_EXIT_CODE_RE = re.compile(r"EXIT_CODE:\s*(-?\d+)")
_PYTEST_PASSED_RE = re.compile(r"\b(\d+)\s+passed\b")
_PYTEST_FAILED_RE = re.compile(r"\b(\d+)\s+failed\b")


def _validate_rel_posix_path(value: str | None, field_name: str) -> str | None:
    """Reject absolute, traversal, Windows, URI, or host-home paths."""
    if value is None:
        return None
    if not value or value.strip() != value or "\x00" in value:
        raise ValueError(f"{field_name} must be a clean non-empty path")
    if value.startswith("/") or "\\" in value or _WIN_DRIVE_RE.match(value):
        raise ValueError(f"{field_name} must be a relative POSIX path")
    if "file://" in value.lower() or _HOST_PATH_RE.search(value):
        raise ValueError(f"{field_name} must not contain host paths or URIs")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"{field_name} must not contain traversal segments")
    return value


class ExecutionLogEvent(BaseModel):
    """Authoritative ground-truth event parsed from execution logs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: StrictStr = Field(min_length=1, max_length=128)
    command: StrictStr = Field(min_length=1, max_length=512)
    tool_name: StrictStr | None = Field(default=None, max_length=128)
    exit_code: StrictInt
    passed_count: StrictInt | None = Field(default=None, ge=0)
    failed_count: StrictInt | None = Field(default=None, ge=0)
    artifact_rel_path: StrictStr | None = None
    artifact_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    log_rel_path: StrictStr | None = None

    @field_validator("artifact_rel_path", "log_rel_path")
    @classmethod
    def _check_rel_paths(cls, value: str | None) -> str | None:
        """Enforce relative POSIX path hygiene on optional log/artifact paths."""
        return _validate_rel_posix_path(value, "relative_path")


class AgentClaim(BaseModel):
    """Single falsifiable execution claim emitted by an agent summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: StrictStr = Field(min_length=1, max_length=128)
    kind: ClaimKind
    target_event_id: StrictStr | None = Field(default=None, max_length=128)
    expected_command: StrictStr | None = Field(default=None, max_length=512)
    expected_tool_name: StrictStr | None = Field(default=None, max_length=128)
    claimed_exit_code: StrictInt | None = None
    claimed_passed_count: StrictInt | None = Field(default=None, ge=0)
    claimed_failed_count: StrictInt | None = Field(default=None, ge=0)
    claimed_artifact_rel_path: StrictStr | None = None
    claimed_artifact_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )

    @field_validator("claimed_artifact_rel_path")
    @classmethod
    def _check_artifact_path(cls, value: str | None) -> str | None:
        """Enforce relative POSIX path hygiene on claimed artifact paths."""
        return _validate_rel_posix_path(value, "claimed_artifact_rel_path")


class ClaimMismatch(BaseModel):
    """Concrete discrepancy between an AgentClaim and ground-truth logs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: StrictStr = Field(min_length=1, max_length=128)
    kind: ClaimKind
    reason_code: MismatchReasonCode
    claimed_value: StrictStr
    observed_value: StrictStr
    detail: StrictStr = Field(min_length=1, max_length=256)


class FabricationFailurePayload(BaseModel):
    """Structured fail-closed error payload emitted on anti-fabrication trip."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    error_code: Literal["FABRICATION_DETECTED"] = "FABRICATION_DETECTED"
    fabrication_count: StrictInt = Field(ge=1)
    mismatches: tuple[ClaimMismatch, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_count(self) -> FabricationFailurePayload:
        """Ensure fabrication_count equals len(mismatches)."""
        if self.fabrication_count != len(self.mismatches):
            raise ValueError("fabrication_count must equal len(mismatches)")
        return self


class ClaimVerificationVerdict(BaseModel):
    """Top-level deterministic verdict for Claim-to-Log verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: StrictBool
    total_claims: StrictInt = Field(ge=0)
    verified_claims: StrictInt = Field(ge=0)
    failure: FabricationFailurePayload | None = None

    @model_validator(mode="after")
    def _validate_consistency(self) -> ClaimVerificationVerdict:
        """Enforce fail-closed consistency between passed and failure fields."""
        if self.passed and (
            self.failure is not None or self.verified_claims != self.total_claims
        ):
            raise ValueError("passed=True requires zero failures and full match")
        if not self.passed and self.failure is None:
            raise ValueError("passed=False requires FabricationFailurePayload")
        return self


def _select_candidate_events(
    claim: AgentClaim,
    events: Sequence[ExecutionLogEvent],
) -> list[ExecutionLogEvent]:
    """Select authoritative events matching a claim's locator fields."""
    if claim.target_event_id is not None:
        return [ev for ev in events if ev.event_id == claim.target_event_id]
    if claim.kind == "tool_invoked" and claim.expected_tool_name is not None:
        return [ev for ev in events if ev.tool_name == claim.expected_tool_name]
    if claim.expected_command is not None:
        return [ev for ev in events if ev.command == claim.expected_command]
    if claim.claimed_artifact_rel_path is not None:
        return [
            ev
            for ev in events
            if ev.artifact_rel_path == claim.claimed_artifact_rel_path
        ]
    return []


def _verify_single_claim(
    claim: AgentClaim,
    events: Sequence[ExecutionLogEvent],
) -> ClaimMismatch | None:
    """Verify one AgentClaim against authoritative ExecutionLogEvents."""
    matches = _select_candidate_events(claim, events)
    if not matches:
        if claim.kind == "tool_invoked":
            tool_label = claim.expected_tool_name or "unspecified"
            return ClaimMismatch(
                claim_id=claim.claim_id,
                kind=claim.kind,
                reason_code="UNLOGGED_TOOL_INVOCATION",
                claimed_value=tool_label,
                observed_value="none",
                detail=f"Tool '{tool_label}' was not found in execution logs",
            )
        locator = (
            claim.target_event_id
            or claim.expected_command
            or claim.claimed_artifact_rel_path
            or "unspecified"
        )
        return ClaimMismatch(
            claim_id=claim.claim_id,
            kind=claim.kind,
            reason_code="MISSING_LOG_EVENT",
            claimed_value=locator,
            observed_value="none",
            detail=f"No execution log event matched locator '{locator}'",
        )

    if claim.kind == "tool_invoked":
        if claim.expected_tool_name is None:
            return ClaimMismatch(
                claim_id=claim.claim_id,
                kind=claim.kind,
                reason_code="UNLOGGED_TOOL_INVOCATION",
                claimed_value="none",
                observed_value="missing_tool_name",
                detail="tool_invoked claim requires expected_tool_name",
            )
        if any(ev.tool_name == claim.expected_tool_name for ev in matches):
            return None
        return ClaimMismatch(
            claim_id=claim.claim_id,
            kind=claim.kind,
            reason_code="UNLOGGED_TOOL_INVOCATION",
            claimed_value=claim.expected_tool_name,
            observed_value=",".join(ev.tool_name or "none" for ev in matches),
            detail="Matched event tool_name differs from claimed tool",
        )

    # INVARIANT: Multiple matching events with no unique ID fail closed.
    if len(matches) > 1:
        return ClaimMismatch(
            claim_id=claim.claim_id,
            kind=claim.kind,
            reason_code="AMBIGUOUS_LOG_MATCH",
            claimed_value=str(claim.expected_command or claim.target_event_id),
            observed_value=f"{len(matches)} events",
            detail="Multiple execution events matched claim without unique ID",
        )

    ev = matches[0]
    if claim.kind == "command_exit_code":
        if claim.claimed_exit_code is None or claim.claimed_exit_code != ev.exit_code:
            return ClaimMismatch(
                claim_id=claim.claim_id,
                kind=claim.kind,
                reason_code="EXIT_CODE_MISMATCH",
                claimed_value=str(claim.claimed_exit_code),
                observed_value=str(ev.exit_code),
                detail=f"Claimed exit_code != logged exit_code for {ev.event_id}",
            )
        return None

    if claim.kind == "pytest_summary":
        pass_ok = (
            claim.claimed_passed_count is None
            or ev.passed_count == claim.claimed_passed_count
        )
        fail_ok = (
            claim.claimed_failed_count is None
            or ev.failed_count == claim.claimed_failed_count
        )
        has_any = (
            claim.claimed_passed_count is not None
            or claim.claimed_failed_count is not None
        )
        if not has_any or not (pass_ok and fail_ok):
            return ClaimMismatch(
                claim_id=claim.claim_id,
                kind=claim.kind,
                reason_code="PYTEST_COUNT_MISMATCH",
                claimed_value=(
                    f"passed={claim.claimed_passed_count},"
                    f"failed={claim.claimed_failed_count}"
                ),
                observed_value=(
                    f"passed={ev.passed_count},failed={ev.failed_count}"
                ),
                detail=f"Pytest summary mismatch against event {ev.event_id}",
            )
        return None

    # claim.kind == "artifact_sha256"
    path_ok = (
        claim.claimed_artifact_rel_path is None
        or ev.artifact_rel_path == claim.claimed_artifact_rel_path
    )
    sha_ok = (
        claim.claimed_artifact_sha256 is not None
        and ev.artifact_sha256 == claim.claimed_artifact_sha256
    )
    if not (path_ok and sha_ok):
        return ClaimMismatch(
            claim_id=claim.claim_id,
            kind=claim.kind,
            reason_code="ARTIFACT_DIGEST_MISMATCH",
            claimed_value=str(claim.claimed_artifact_sha256),
            observed_value=str(ev.artifact_sha256),
            detail=f"Artifact path/SHA-256 mismatch against event {ev.event_id}",
        )
    return None


def verify_claims_against_logs(
    claims: Sequence[AgentClaim],
    events: Sequence[ExecutionLogEvent],
) -> ClaimVerificationVerdict:
    """Verify agent execution claims against authoritative log events.

    Args:
        claims: Sequence of structured AgentClaim assertions to verify.
        events: Sequence of ground-truth ExecutionLogEvent records.

    Returns:
        ClaimVerificationVerdict with passed=False and FABRICATION_DETECTED
        failure payload if any claim fails verification.
    """
    mismatches: list[ClaimMismatch] = []
    verified = 0
    for claim in claims:
        mismatch = _verify_single_claim(claim, events)
        if mismatch is None:
            verified += 1
        else:
            mismatches.append(mismatch)

    if mismatches:
        failure = FabricationFailurePayload(
            fabrication_count=len(mismatches),
            mismatches=tuple(mismatches),
        )
        return ClaimVerificationVerdict(
            passed=False,
            total_claims=len(claims),
            verified_claims=verified,
            failure=failure,
        )
    return ClaimVerificationVerdict(
        passed=True,
        total_claims=len(claims),
        verified_claims=verified,
        failure=None,
    )


def parse_run_logged_event(
    log_path: Path,
    *,
    repo_root: Path,
    event_id: str,
    command: str,
    tool_name: str | None = None,
) -> ExecutionLogEvent:
    """Parse a scripts/run_logged.sh log file into an ExecutionLogEvent.

    Args:
        log_path: Path to the captured run_logged.sh log file.
        repo_root: Repository root used to normalize log_rel_path.
        event_id: Unique event identifier to assign.
        command: Executed command string recorded for the log.
        tool_name: Optional explicit tool name; inferred when omitted.

    Returns:
        Sanitized ExecutionLogEvent with exit_code and parsed pytest counts.

    Raises:
        FileNotFoundError: If log_path does not exist.
        ValueError: If log_path escapes repo_root or lacks EXIT_CODE.
    """
    resolved_root = repo_root.resolve()
    resolved_log = log_path.resolve()
    if not resolved_log.is_file():
        raise FileNotFoundError(f"Log file does not exist: {log_path.name}")
    try:
        rel_posix = resolved_log.relative_to(resolved_root).as_posix()
    except ValueError as exc:
        raise ValueError("log_path must reside inside repo_root") from exc

    text = resolved_log.read_text(encoding="utf-8", errors="replace")
    exit_matches = _EXIT_CODE_RE.findall(text)
    if not exit_matches:
        raise ValueError("Missing EXIT_CODE marker in run_logged.sh output")
    exit_code = int(exit_matches[-1])

    passed_matches = _PYTEST_PASSED_RE.findall(text)
    failed_matches = _PYTEST_FAILED_RE.findall(text)
    passed_count: int | None = (
        int(passed_matches[-1]) if passed_matches else None
    )
    failed_count: int | None = (
        int(failed_matches[-1]) if failed_matches else None
    )
    if passed_count is not None and failed_count is None:
        failed_count = 0
    elif failed_count is not None and passed_count is None:
        passed_count = 0

    inferred_tool = tool_name
    if inferred_tool is None and "pytest" in command:
        inferred_tool = "pytest"

    return ExecutionLogEvent(
        event_id=event_id,
        command=command,
        tool_name=inferred_tool,
        exit_code=exit_code,
        passed_count=passed_count,
        failed_count=failed_count,
        log_rel_path=rel_posix,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for deterministic Claim-to-Log verification."""
    parser = argparse.ArgumentParser(
        description="Verify agent execution claims against log events."
    )
    parser.add_argument("--claims", type=Path, required=True)
    parser.add_argument("--events", type=Path, required=True)
    parser.add_argument("--format", choices=["json"], default="json")
    args = parser.parse_args(argv)

    raw_claims = json.loads(args.claims.read_text(encoding="utf-8"))
    raw_events = json.loads(args.events.read_text(encoding="utf-8"))
    claims = [AgentClaim.model_validate(item) for item in raw_claims]
    events = [ExecutionLogEvent.model_validate(item) for item in raw_events]
    verdict = verify_claims_against_logs(claims, events)
    sys.stdout.write(json.dumps(verdict.model_dump(mode="json"), indent=2) + "\n")
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
