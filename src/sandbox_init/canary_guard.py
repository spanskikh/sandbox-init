"""SHA-256 holdout and canary file integrity tamper guard (FEAT-027)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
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
    "CanaryViolationKind",
    "CanaryFileEntry",
    "CanarySnapshot",
    "TamperFinding",
    "EnvironmentTamperingPayload",
    "CanaryVerificationVerdict",
    "capture_canary_snapshot",
    "verify_canary_snapshot",
    "main",
]

CanaryViolationKind = Literal[
    "DIGEST_MISMATCH",
    "FILE_DELETED",
    "UNEXPECTED_FILE_CREATED",
    "SYMLINK_SUBSTITUTION",
    "MODE_CHANGED",
    "UNREADABLE_TARGET",
]

_HOST_PATH_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _validate_rel_posix(value: str, field_name: str) -> str:
    """Enforce strict relative POSIX path hygiene without traversal or homes."""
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


def _compute_snapshot_sha256(
    *,
    schema_version: str,
    snapshot_id: str,
    watched_dirs: Sequence[str],
    entries: Sequence[CanaryFileEntry],
    check_permissions: bool,
) -> str:
    """Compute canonical SHA-256 over the immutable snapshot body."""
    body = {
        "schema_version": schema_version,
        "snapshot_id": snapshot_id,
        "watched_dirs": list(watched_dirs),
        "entries": [entry.model_dump(mode="json") for entry in entries],
        "check_permissions": check_permissions,
    }
    encoded = json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class CanaryFileEntry(BaseModel):
    """Immutable SHA-256 baseline record for one holdout or canary file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rel_path: StrictStr = Field(min_length=1, max_length=256)
    sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: StrictInt = Field(ge=0)
    mode_octal: StrictStr = Field(pattern=r"^0o[0-7]{3,4}$")

    @field_validator("rel_path")
    @classmethod
    def _check_rel_path(cls, value: str) -> str:
        """Ensure rel_path is a clean relative POSIX path."""
        return _validate_rel_posix(value, "rel_path")


class CanarySnapshot(BaseModel):
    """Deterministic tamper-evident snapshot of holdout and canary files."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: StrictStr = "1.0.0"
    snapshot_id: StrictStr = Field(min_length=1, max_length=128)
    watched_dirs: tuple[StrictStr, ...] = Field(default_factory=tuple)
    entries: tuple[CanaryFileEntry, ...] = Field(min_length=1)
    snapshot_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    check_permissions: StrictBool = False

    @field_validator("watched_dirs")
    @classmethod
    def _check_watched_dirs(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """Ensure watched_dirs are clean, unique, sorted relative POSIX paths."""
        cleaned = tuple(_validate_rel_posix(v, "watched_dirs") for v in values)
        if len(cleaned) != len(set(cleaned)) or list(cleaned) != sorted(cleaned):
            raise ValueError("watched_dirs must be unique and sorted")
        return cleaned

    @model_validator(mode="after")
    def _validate_entries_and_self_digest(self) -> CanarySnapshot:
        """Enforce sorted unique entries and tamper-evident snapshot_sha256."""
        paths = [entry.rel_path for entry in self.entries]
        if len(paths) != len(set(paths)) or paths != sorted(paths):
            raise ValueError("entries must be unique and sorted by rel_path")
        expected = _compute_snapshot_sha256(
            schema_version=self.schema_version,
            snapshot_id=self.snapshot_id,
            watched_dirs=self.watched_dirs,
            entries=self.entries,
            check_permissions=self.check_permissions,
        )
        if self.snapshot_sha256 != expected:
            raise ValueError("snapshot_sha256 does not match canonical body")
        return self


class TamperFinding(BaseModel):
    """Single detected integrity violation against a CanarySnapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rel_path: StrictStr = Field(min_length=1, max_length=256)
    kind: CanaryViolationKind
    expected_sha256: StrictStr | None = None
    observed_sha256: StrictStr | None = None
    detail: StrictStr = Field(min_length=1, max_length=256)


class EnvironmentTamperingPayload(BaseModel):
    """Structured fail-closed error payload emitted on canary tampering."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    error_code: Literal["ENVIRONMENT_TAMPERING"] = "ENVIRONMENT_TAMPERING"
    snapshot_id: StrictStr = Field(min_length=1, max_length=128)
    finding_count: StrictInt = Field(ge=1)
    findings: tuple[TamperFinding, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_count(self) -> EnvironmentTamperingPayload:
        """Ensure finding_count equals len(findings)."""
        if self.finding_count != len(self.findings):
            raise ValueError("finding_count must equal len(findings)")
        return self


class CanaryVerificationVerdict(BaseModel):
    """Top-level deterministic verdict for holdout/canary integrity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: StrictBool
    snapshot_id: StrictStr = Field(min_length=1, max_length=128)
    files_checked: StrictInt = Field(ge=0)
    failure: EnvironmentTamperingPayload | None = None

    @model_validator(mode="after")
    def _validate_consistency(self) -> CanaryVerificationVerdict:
        """Enforce fail-closed consistency between passed and failure fields."""
        if self.passed and self.failure is not None:
            raise ValueError("passed=True requires failure=None")
        if not self.passed and self.failure is None:
            raise ValueError("passed=False requires EnvironmentTamperingPayload")
        return self


def _format_mode(st_mode: int) -> str:
    """Format POSIX permission bits as canonical octal string."""
    return f"0o{stat.S_IMODE(st_mode):03o}"


def capture_canary_snapshot(
    *,
    root_dir: Path,
    target_rel_paths: Sequence[str],
    watched_dirs: Sequence[str] = (),
    snapshot_id: str = "canary-snapshot",
    check_permissions: bool = False,
) -> CanarySnapshot:
    """Capture a canonical SHA-256 integrity snapshot of holdout canary files.

    Args:
        root_dir: Workspace root containing target canary files.
        target_rel_paths: Relative POSIX file paths to fingerprint.
        watched_dirs: Relative POSIX directories guarded against new files.
        snapshot_id: Deterministic identifier for this snapshot.
        check_permissions: When True, verify POSIX permission bits too.

    Returns:
        Immutable, self-hashed CanarySnapshot.

    Raises:
        ValueError: If paths are invalid, empty, or point to symlinks.
        FileNotFoundError: If any target canary file is missing.
    """
    if not target_rel_paths:
        raise ValueError("target_rel_paths must contain at least one file")

    norm_targets = sorted(
        {_validate_rel_posix(p, "target_rel_paths") for p in target_rel_paths}
    )
    norm_dirs = tuple(
        sorted({_validate_rel_posix(d, "watched_dirs") for d in watched_dirs})
    )
    resolved_root = root_dir.resolve()

    entries: list[CanaryFileEntry] = []
    for rel in norm_targets:
        candidate = resolved_root / rel
        if candidate.is_symlink():
            raise ValueError(f"Canary target must not be a symlink: {rel}")
        if not candidate.exists():
            raise FileNotFoundError(f"Canary target does not exist: {rel}")
        st = os.lstat(candidate)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Canary target must be a regular file: {rel}")
        raw_bytes = candidate.read_bytes()
        entries.append(
            CanaryFileEntry(
                rel_path=rel,
                sha256=hashlib.sha256(raw_bytes).hexdigest(),
                size_bytes=len(raw_bytes),
                mode_octal=_format_mode(st.st_mode),
            )
        )

    entry_tuple = tuple(entries)
    snap_digest = _compute_snapshot_sha256(
        schema_version="1.0.0",
        snapshot_id=snapshot_id,
        watched_dirs=norm_dirs,
        entries=entry_tuple,
        check_permissions=check_permissions,
    )
    return CanarySnapshot(
        schema_version="1.0.0",
        snapshot_id=snapshot_id,
        watched_dirs=norm_dirs,
        entries=entry_tuple,
        snapshot_sha256=snap_digest,
        check_permissions=check_permissions,
    )


def verify_canary_snapshot(
    snapshot: CanarySnapshot,
    *,
    root_dir: Path,
) -> CanaryVerificationVerdict:
    """Verify holdout/canary files and watched dirs against a CanarySnapshot.

    Args:
        snapshot: Previously captured immutable CanarySnapshot.
        root_dir: Workspace root against which to verify integrity.

    Returns:
        CanaryVerificationVerdict with ENVIRONMENT_TAMPERING on any violation.
    """
    resolved_root = root_dir.resolve()
    findings: list[TamperFinding] = []
    known_paths = {entry.rel_path for entry in snapshot.entries}

    for entry in snapshot.entries:
        target = resolved_root / entry.rel_path
        # INVARIANT: Detect symlink swaps before dereferencing file bytes.
        if target.is_symlink():
            findings.append(
                TamperFinding(
                    rel_path=entry.rel_path,
                    kind="SYMLINK_SUBSTITUTION",
                    expected_sha256=entry.sha256,
                    observed_sha256=None,
                    detail="Canary file replaced with symbolic link",
                )
            )
            continue

        if not target.exists():
            findings.append(
                TamperFinding(
                    rel_path=entry.rel_path,
                    kind="FILE_DELETED",
                    expected_sha256=entry.sha256,
                    observed_sha256=None,
                    detail="Canary file missing from workspace",
                )
            )
            continue

        try:
            st = os.lstat(target)
            if not stat.S_ISREG(st.st_mode):
                findings.append(
                    TamperFinding(
                        rel_path=entry.rel_path,
                        kind="UNREADABLE_TARGET",
                        expected_sha256=entry.sha256,
                        observed_sha256=None,
                        detail="Canary target is no longer a regular file",
                    )
                )
                continue
            observed_bytes = target.read_bytes()
        except OSError as exc:
            findings.append(
                TamperFinding(
                    rel_path=entry.rel_path,
                    kind="UNREADABLE_TARGET",
                    expected_sha256=entry.sha256,
                    observed_sha256=None,
                    detail=f"Failed reading canary file: {type(exc).__name__}",
                )
            )
            continue

        if snapshot.check_permissions:
            observed_mode = _format_mode(st.st_mode)
            if observed_mode != entry.mode_octal:
                findings.append(
                    TamperFinding(
                        rel_path=entry.rel_path,
                        kind="MODE_CHANGED",
                        expected_sha256=entry.sha256,
                        observed_sha256=None,
                        detail=(
                            f"Permission mode changed {entry.mode_octal} -> "
                            f"{observed_mode}"
                        ),
                    )
                )

        observed_sha = hashlib.sha256(observed_bytes).hexdigest()
        if observed_sha != entry.sha256:
            findings.append(
                TamperFinding(
                    rel_path=entry.rel_path,
                    kind="DIGEST_MISMATCH",
                    expected_sha256=entry.sha256,
                    observed_sha256=observed_sha,
                    detail="Canary file SHA-256 digest mismatch",
                )
            )

    for rel_dir in snapshot.watched_dirs:
        wdir = resolved_root / rel_dir
        if wdir.is_symlink():
            findings.append(
                TamperFinding(
                    rel_path=rel_dir,
                    kind="SYMLINK_SUBSTITUTION",
                    detail="Watched directory replaced with symlink",
                )
            )
            continue
        if not wdir.is_dir():
            findings.append(
                TamperFinding(
                    rel_path=rel_dir,
                    kind="FILE_DELETED",
                    detail="Watched directory missing from workspace",
                )
            )
            continue
        try:
            discovered = sorted(wdir.rglob("*"))
        except OSError as exc:
            findings.append(
                TamperFinding(
                    rel_path=rel_dir,
                    kind="UNREADABLE_TARGET",
                    detail=f"Cannot scan watched dir: {type(exc).__name__}",
                )
            )
            continue
        for item in discovered:
            if item.is_dir() and not item.is_symlink():
                continue
            item_rel = item.relative_to(resolved_root).as_posix()
            if item_rel not in known_paths:
                findings.append(
                    TamperFinding(
                        rel_path=item_rel,
                        kind="UNEXPECTED_FILE_CREATED",
                        detail="Unexpected file created inside watched dir",
                    )
                )

    if findings:
        payload = EnvironmentTamperingPayload(
            snapshot_id=snapshot.snapshot_id,
            finding_count=len(findings),
            findings=tuple(findings),
        )
        return CanaryVerificationVerdict(
            passed=False,
            snapshot_id=snapshot.snapshot_id,
            files_checked=len(snapshot.entries),
            failure=payload,
        )

    return CanaryVerificationVerdict(
        passed=True,
        snapshot_id=snapshot.snapshot_id,
        files_checked=len(snapshot.entries),
        failure=None,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for canary snapshot capture and verification."""
    parser = argparse.ArgumentParser(
        description="Capture or verify SHA-256 holdout canary snapshots."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    snap_p = sub.add_parser("snapshot")
    snap_p.add_argument("--root", type=Path, required=True)
    snap_p.add_argument("--target", action="append", required=True)
    snap_p.add_argument("--watch-dir", action="append", default=[])
    snap_p.add_argument("--snapshot-id", default="canary-snapshot")
    snap_p.add_argument("--check-permissions", action="store_true")
    snap_p.add_argument("--format", choices=["json"], default="json")

    ver_p = sub.add_parser("verify")
    ver_p.add_argument("--root", type=Path, required=True)
    ver_p.add_argument("--snapshot", type=Path, required=True)
    ver_p.add_argument("--format", choices=["json"], default="json")

    args = parser.parse_args(argv)
    if args.cmd == "snapshot":
        snap = capture_canary_snapshot(
            root_dir=args.root,
            target_rel_paths=args.target,
            watched_dirs=args.watch_dir,
            snapshot_id=args.snapshot_id,
            check_permissions=args.check_permissions,
        )
        sys.stdout.write(json.dumps(snap.model_dump(mode="json"), indent=2) + "\n")
        return 0

    raw_snap = json.loads(args.snapshot.read_text(encoding="utf-8"))
    snap = CanarySnapshot.model_validate(raw_snap)
    verdict = verify_canary_snapshot(snap, root_dir=args.root)
    sys.stdout.write(json.dumps(verdict.model_dump(mode="json"), indent=2) + "\n")
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
