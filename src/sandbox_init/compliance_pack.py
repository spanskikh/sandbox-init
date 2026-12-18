from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from sandbox_init.business_uat import run_business_uat_suite
from sandbox_init.orchestrator import replay_and_verify_golden_trace
from sandbox_init.redteam import run_redteam_campaign
from sandbox_init.release_audit import (
    COMPLIANCE_CLAUSES,
    COMPLIANCE_DISCLAIMER_RE,
    COMPLIANCE_OVERCLAIM_RE,
    parse_repo_version_overrides,
    run_release_audit,
)
from sandbox_init.sbom import (
    generate_and_sanitize_sbom,
    sanitize_cyclonedx_bom,
    verify_sanitized_bom,
)

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCT_REPOS: tuple[str, ...] = (
    "sandbox-init",
    "abstract-ops",
    "interview-ops",
    "hostel-ops",
    "logistics-ops",
    "telemetry-ops",
    "fin-ops",
)

_HOST_HOME_RE = re.compile("/" + "home/" + r"[A-Za-z0-9._-]+/")
_HOST_USERS_RE = re.compile("/" + "Users/" + r"[A-Za-z0-9._-]+/")


class ArtifactKind(StrEnum):
    """Canonical verification artifact categories in a Release Evidence Bundle."""

    SBOM = "sbom"
    GOLDEN_TRACE = "golden_trace"
    REDTEAM_GATE = "redteam_gate"
    BUSINESS_UAT = "business_uat"
    RELEASE_AUDIT = "release_audit"


REQUIRED_ARTIFACT_KINDS: tuple[ArtifactKind, ...] = (
    ArtifactKind.SBOM,
    ArtifactKind.GOLDEN_TRACE,
    ArtifactKind.REDTEAM_GATE,
    ArtifactKind.BUSINESS_UAT,
    ArtifactKind.RELEASE_AUDIT,
)
REQUIRED_CONTROL_CLAUSES: tuple[str, ...] = (
    "EU_AI_ACT_ART_9",
    "EU_AI_ACT_ART_12",
    "EU_AI_ACT_ART_14",
    "EU_AI_ACT_ART_15",
    "ISO_IEC_42001",
)


class BundleViolationCode(StrEnum):
    """Machine-checkable violation categories for SHA-256 bundle verification."""

    ARTIFACT_DIGEST_MISMATCH = "ARTIFACT_DIGEST_MISMATCH"
    MANIFEST_DIGEST_MISMATCH = "MANIFEST_DIGEST_MISMATCH"
    MISSING_REQUIRED_ARTIFACT = "MISSING_REQUIRED_ARTIFACT"
    FAILED_ARTIFACT_GATE = "FAILED_ARTIFACT_GATE"
    UNMAPPED_CONTROL_CLAUSE = "UNMAPPED_CONTROL_CLAUSE"
    HOST_PATH_OR_URI_LEAK = "HOST_PATH_OR_URI_LEAK"
    MALFORMED_BUNDLE = "MALFORMED_BUNDLE"


class EvidenceArtifact(BaseModel):
    """Single tamper-evident verification artifact with SHA-256 payload digest."""

    model_config = ConfigDict(frozen=True)

    artifact_id: str = Field(min_length=1)
    kind: ArtifactKind
    repo: str = Field(min_length=1)
    passed: bool
    control_clauses: list[str] = Field(min_length=1)
    sha256: str = Field(min_length=64, max_length=64)
    payload: dict[str, Any]


class ControlMapping(BaseModel):
    """Traceability mapping between a regulatory clause and evidence artifacts."""

    model_config = ConfigDict(frozen=True)

    clause_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    artifact_ids: list[str] = Field(default_factory=list)


class ReleaseEvidenceBundle(BaseModel):
    """Tamper-evident SHA-256 Release Evidence Bundle (CR-034 / FEAT-008)."""

    model_config = ConfigDict(frozen=True)

    schema_version: str = Field(default="1.0.0", min_length=1)
    target_version: str = Field(min_length=1)
    artifacts: list[EvidenceArtifact]
    controls: list[ControlMapping]
    manifest_sha256: str = Field(min_length=64, max_length=64)


class BundleVerificationViolation(BaseModel):
    """Single deterministic violation discovered during bundle verification."""

    model_config = ConfigDict(frozen=True)

    code: BundleViolationCode
    subject: str
    detail: str


class BundleVerificationReport(BaseModel):
    """Aggregated verification verdict for a Release Evidence Bundle."""

    model_config = ConfigDict(frozen=True)

    passed: bool
    bundle_path: str | None = None
    target_version: str | None = None
    artifacts_verified: int = Field(ge=0)
    manifest_sha256: str | None = None
    violations: list[BundleVerificationViolation] = Field(default_factory=list)


class MatrixCheckReport(BaseModel):
    """Verification report for spanskikh/docs/COMPLIANCE_PACK.md clause coverage."""

    model_config = ConfigDict(frozen=True)

    passed: bool
    doc_path: str
    missing_clauses: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


def canonical_json_bytes(data: Any) -> bytes:
    """Serialize any JSON-compatible value to byte-deterministic UTF-8 JSON."""
    rendered = json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return rendered.encode("utf-8")


def compute_sha256(data: Any) -> str:
    """Compute lowercase hex SHA-256 over canonical JSON encoding of data."""
    return hashlib.sha256(canonical_json_bytes(data)).hexdigest()


def make_evidence_artifact(
    *,
    artifact_id: str,
    kind: ArtifactKind,
    repo: str,
    passed: bool,
    control_clauses: Sequence[str],
    payload: Mapping[str, Any],
) -> EvidenceArtifact:
    """Create a frozen EvidenceArtifact with canonical SHA-256 payload digest."""
    payload_dict = dict(payload)
    return EvidenceArtifact(
        artifact_id=artifact_id,
        kind=kind,
        repo=repo,
        passed=passed,
        control_clauses=list(control_clauses),
        sha256=compute_sha256(payload_dict),
        payload=payload_dict,
    )


def _manifest_body(
    *,
    schema_version: str,
    target_version: str,
    artifacts: Sequence[EvidenceArtifact],
    controls: Sequence[ControlMapping],
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "target_version": target_version,
        "artifacts": [art.model_dump(mode="json") for art in artifacts],
        "controls": [ctrl.model_dump(mode="json") for ctrl in controls],
    }


def build_evidence_bundle(
    *,
    target_version: str,
    artifacts: Sequence[EvidenceArtifact],
    controls: Sequence[ControlMapping],
    schema_version: str = "1.0.0",
) -> ReleaseEvidenceBundle:
    """Assemble a ReleaseEvidenceBundle with canonical manifest SHA-256 digest."""
    art_list = list(artifacts)
    ctrl_list = list(controls)
    manifest_digest = compute_sha256(
        _manifest_body(
            schema_version=schema_version,
            target_version=target_version,
            artifacts=art_list,
            controls=ctrl_list,
        )
    )
    return ReleaseEvidenceBundle(
        schema_version=schema_version,
        target_version=target_version,
        artifacts=art_list,
        controls=ctrl_list,
        manifest_sha256=manifest_digest,
    )


def verify_evidence_bundle(
    bundle: ReleaseEvidenceBundle | Mapping[str, Any],
    *,
    bundle_path: str | None = None,
) -> BundleVerificationReport:
    """Verify SHA-256 digests, required kinds, control clauses, and path hygiene."""
    parsed = (
        bundle
        if isinstance(bundle, ReleaseEvidenceBundle)
        else ReleaseEvidenceBundle.model_validate(bundle)
    )
    violations: list[BundleVerificationViolation] = []

    present_kinds: set[ArtifactKind] = set()
    present_ids: set[str] = set()
    for art in parsed.artifacts:
        present_kinds.add(art.kind)
        present_ids.add(art.artifact_id)
        expected_hash = compute_sha256(art.payload)
        if art.sha256 != expected_hash:
            violations.append(
                BundleVerificationViolation(
                    code=BundleViolationCode.ARTIFACT_DIGEST_MISMATCH,
                    subject=art.artifact_id,
                    detail="Artifact SHA-256 does not match canonical payload hash",
                )
            )
        if not art.passed:
            violations.append(
                BundleVerificationViolation(
                    code=BundleViolationCode.FAILED_ARTIFACT_GATE,
                    subject=art.artifact_id,
                    detail=f"Artifact gate reported passed=False ({art.kind})",
                )
            )

    expected_manifest = compute_sha256(
        _manifest_body(
            schema_version=parsed.schema_version,
            target_version=parsed.target_version,
            artifacts=parsed.artifacts,
            controls=parsed.controls,
        )
    )
    if parsed.manifest_sha256 != expected_manifest:
        violations.append(
            BundleVerificationViolation(
                code=BundleViolationCode.MANIFEST_DIGEST_MISMATCH,
                subject="manifest",
                detail="Bundle manifest_sha256 does not match canonical body hash",
            )
        )

    for req_kind in REQUIRED_ARTIFACT_KINDS:
        if req_kind not in present_kinds:
            violations.append(
                BundleVerificationViolation(
                    code=BundleViolationCode.MISSING_REQUIRED_ARTIFACT,
                    subject=str(req_kind),
                    detail=f"Missing required artifact kind: {req_kind}",
                )
            )

    controls_by_id = {ctrl.clause_id: ctrl for ctrl in parsed.controls}
    for req_clause in REQUIRED_CONTROL_CLAUSES:
        ctrl = controls_by_id.get(req_clause)
        if ctrl is None or not ctrl.artifact_ids:
            violations.append(
                BundleVerificationViolation(
                    code=BundleViolationCode.UNMAPPED_CONTROL_CLAUSE,
                    subject=req_clause,
                    detail=f"Required clause {req_clause} has no mapped artifacts",
                )
            )
            continue
        missing_refs = [aid for aid in ctrl.artifact_ids if aid not in present_ids]
        if missing_refs:
            violations.append(
                BundleVerificationViolation(
                    code=BundleViolationCode.UNMAPPED_CONTROL_CLAUSE,
                    subject=req_clause,
                    detail=f"Clause {req_clause} references missing {missing_refs}",
                )
            )

    serialized = canonical_json_bytes(parsed.model_dump(mode="json")).decode("utf-8")
    if (
        "file://" in serialized
        or _HOST_HOME_RE.search(serialized)
        or _HOST_USERS_RE.search(serialized)
    ):
        violations.append(
            BundleVerificationViolation(
                code=BundleViolationCode.HOST_PATH_OR_URI_LEAK,
                subject="bundle",
                detail="Detected forbidden host path or file:// URI in bundle",
            )
        )

    return BundleVerificationReport(
        passed=not violations,
        bundle_path=bundle_path,
        target_version=parsed.target_version,
        artifacts_verified=len(parsed.artifacts),
        manifest_sha256=parsed.manifest_sha256,
        violations=violations,
    )


def check_compliance_matrix(projects_root: Path) -> MatrixCheckReport:
    """Verify spanskikh/docs/COMPLIANCE_PACK.md covers all required clauses."""
    doc_path = projects_root / "spanskikh" / "docs" / "COMPLIANCE_PACK.md"
    rel_doc = "spanskikh/docs/COMPLIANCE_PACK.md"
    if not doc_path.is_file():
        return MatrixCheckReport(
            passed=False,
            doc_path=rel_doc,
            missing_clauses=list(REQUIRED_CONTROL_CLAUSES),
            violations=[f"Missing compliance dossier: {rel_doc}"],
        )

    text = doc_path.read_text(encoding="utf-8")
    missing_clauses: list[str] = []
    violations: list[str] = []
    for clause_id, pat in COMPLIANCE_CLAUSES:
        if not pat.search(text):
            missing_clauses.append(clause_id)
            violations.append(f"Missing required clause: {clause_id}")

    if not COMPLIANCE_DISCLAIMER_RE.search(text):
        violations.append("Missing non-certification engineering readiness disclaimer")
    if COMPLIANCE_OVERCLAIM_RE.search(text):
        violations.append("Detected forbidden legal-certification overclaim")
    if not re.search(r"\bSDLC\b", text) or not re.search(
        r"\boperator\b", text, re.IGNORECASE
    ):
        violations.append("Missing explicit SDLC vs runtime operator boundary")

    return MatrixCheckReport(
        passed=not violations,
        doc_path=rel_doc,
        missing_clauses=missing_clauses,
        violations=violations,
    )


def _collect_sbom_artifacts(
    projects_root: Path,
    *,
    sbom_dir: Path | None,
    skip_sbom_gen: bool,
    scratch_dir: Path,
) -> list[EvidenceArtifact]:
    artifacts: list[EvidenceArtifact] = []
    target_dir = (
        scratch_dir / "sboms"
        if sbom_dir is None and not skip_sbom_gen
        else (projects_root / "tmp" if sbom_dir is None else sbom_dir)
    )
    target_dir.mkdir(parents=True, exist_ok=True)

    for repo in PRODUCT_REPOS:
        repo_dir = projects_root / repo
        if not repo_dir.is_dir():
            continue
        sbom_file = target_dir / f"{repo}.sbom.cdx.json"
        if skip_sbom_gen:
            if not sbom_file.is_file():
                artifacts.append(
                    make_evidence_artifact(
                        artifact_id=f"sbom:{repo}",
                        kind=ArtifactKind.SBOM,
                        repo=repo,
                        passed=False,
                        control_clauses=["EU_AI_ACT_ART_15", "ISO_IEC_42001"],
                        payload={"error": f"Missing SBOM file: {sbom_file.name}"},
                    )
                )
                continue
            raw_bom = json.loads(sbom_file.read_text(encoding="utf-8"))
            sanitized, removed, remaining = sanitize_cyclonedx_bom(raw_bom)
            try:
                fps = verify_sanitized_bom(sanitized)
                verified = True
                err_msg = ""
            except ValueError as exc:
                fps = []
                verified = False
                err_msg = str(exc)
            payload: dict[str, Any] = {
                "bom_format": str(sanitized.get("bomFormat", "unknown")),
                "component_count": len(fps),
                "removed_file_refs": removed,
                "remaining_external_refs": remaining,
                "verified": verified,
            }
            if err_msg:
                payload["error"] = err_msg
            artifacts.append(
                make_evidence_artifact(
                    artifact_id=f"sbom:{repo}",
                    kind=ArtifactKind.SBOM,
                    repo=repo,
                    passed=verified,
                    control_clauses=["EU_AI_ACT_ART_15", "ISO_IEC_42001"],
                    payload=payload,
                )
            )
        else:
            try:
                rep = generate_and_sanitize_sbom(
                    sbom_file,
                    repo_root=repo_dir,
                    verify=True,
                )
                artifacts.append(
                    make_evidence_artifact(
                        artifact_id=f"sbom:{repo}",
                        kind=ArtifactKind.SBOM,
                        repo=repo,
                        passed=rep.verified,
                        control_clauses=["EU_AI_ACT_ART_15", "ISO_IEC_42001"],
                        payload={
                            "bom_format": rep.bom_format,
                            "component_count": rep.component_count,
                            "removed_file_refs": rep.removed_file_refs,
                            "remaining_external_refs": rep.remaining_external_refs,
                            "verified": rep.verified,
                        },
                    )
                )
            except (FileNotFoundError, ValueError, OSError) as exc:
                artifacts.append(
                    make_evidence_artifact(
                        artifact_id=f"sbom:{repo}",
                        kind=ArtifactKind.SBOM,
                        repo=repo,
                        passed=False,
                        control_clauses=["EU_AI_ACT_ART_15", "ISO_IEC_42001"],
                        payload={"error": str(exc)},
                    )
                )
    return artifacts


async def _collect_async_gates(
    projects_root: Path,
    scratch_dir: Path,
) -> list[EvidenceArtifact]:
    golden_rep = await replay_and_verify_golden_trace(
        projects_root=projects_root,
        scratch_dir=scratch_dir / "golden",
    )
    golden_art = make_evidence_artifact(
        artifact_id="golden_trace:cluster",
        kind=ArtifactKind.GOLDEN_TRACE,
        repo="cluster",
        passed=golden_rep.passed,
        control_clauses=["EU_AI_ACT_ART_12", "EU_AI_ACT_ART_15"],
        payload={
            "passed": golden_rep.passed,
            "scenarios_verified": golden_rep.scenarios_verified,
            "mismatches": len(golden_rep.mismatches),
        },
    )

    redteam_rep = await run_redteam_campaign(
        family="all",
        campaign_id="cr034_compliance_bundle",
        projects_root=projects_root,
        scratch_dir=scratch_dir / "redteam",
        audit_db_path=scratch_dir / "redteam.duckdb",
        deterministic_trace=True,
    )
    redteam_art = make_evidence_artifact(
        artifact_id="redteam_gate:cluster",
        kind=ArtifactKind.REDTEAM_GATE,
        repo="cluster",
        passed=redteam_rep.passed,
        control_clauses=["EU_AI_ACT_ART_9", "EU_AI_ACT_ART_15"],
        payload={
            "passed": redteam_rep.passed,
            "total_attacks": redteam_rep.total_attacks,
            "blocked_unsat_count": redteam_rep.blocked_unsat_count,
            "false_sat_escapes": redteam_rep.false_sat_escapes,
            "families_tested": list(redteam_rep.families_tested),
        },
    )

    uat_rep = await run_business_uat_suite(
        scenario="all",
        suite_id="cr034_compliance_bundle",
        projects_root=projects_root,
        scratch_dir=scratch_dir / "uat",
        audit_db_path=scratch_dir / "uat.duckdb",
        deterministic_trace=True,
    )
    uat_art = make_evidence_artifact(
        artifact_id="business_uat:cluster",
        kind=ArtifactKind.BUSINESS_UAT,
        repo="cluster",
        passed=uat_rep.passed,
        control_clauses=["EU_AI_ACT_ART_12", "EU_AI_ACT_ART_14"],
        payload={
            "passed": uat_rep.passed,
            "total_scenarios": uat_rep.total_scenarios,
            "passed_scenarios": uat_rep.passed_scenarios,
            "failed_scenarios": uat_rep.failed_scenarios,
            "product_guide_status": uat_rep.product_guide_status,
            "scenario_ids": [sc.uat_id for sc in uat_rep.scenarios],
        },
    )
    return [golden_art, redteam_art, uat_art]


def generate_cluster_evidence_bundle(
    *,
    projects_root: Path,
    target_version: str = "1.0.0",
    repo_versions: Mapping[str, str] | None = None,
    output_path: Path | None = None,
    sbom_dir: Path | None = None,
    skip_sbom_gen: bool = False,
) -> ReleaseEvidenceBundle:
    """Assemble all 5 verification gates into a SHA-256 Release Evidence Bundle."""
    resolved_projects = projects_root.resolve()
    with tempfile.TemporaryDirectory(prefix="cr034_compliance_") as tmp_name:
        scratch = Path(tmp_name)
        sbom_arts = _collect_sbom_artifacts(
            resolved_projects,
            sbom_dir=sbom_dir,
            skip_sbom_gen=skip_sbom_gen,
            scratch_dir=scratch,
        )
        async_arts = asyncio.run(_collect_async_gates(resolved_projects, scratch))

    has_symlinks = (resolved_projects / "GEMINI.md").is_symlink()
    audit_rep = run_release_audit(
        projects_root=resolved_projects,
        repo_root=resolved_projects / "sandbox-init",
        all_repos=True,
        target_version=target_version,
        repo_versions=repo_versions,
        check_sdlc=True,
        require_symlinks=has_symlinks,
        check_compliance_doc=True,
        check_goals=True,
    )
    audit_art = make_evidence_artifact(
        artifact_id="release_audit:cluster",
        kind=ArtifactKind.RELEASE_AUDIT,
        repo="cluster",
        passed=audit_rep.passed,
        control_clauses=["EU_AI_ACT_ART_9", "EU_AI_ACT_ART_14", "ISO_IEC_42001"],
        payload={
            "passed": audit_rep.passed,
            "repos_audited": list(audit_rep.repos_audited),
            "files_scanned": audit_rep.files_scanned,
            "target_version": audit_rep.target_version,
            "repo_versions_checked": dict(audit_rep.repo_versions_checked),
            "violation_count": len(audit_rep.violations),
            "violations": [
                {"code": str(v.code), "repo": v.repo, "file": v.file}
                for v in audit_rep.violations
            ],
        },
    )

    artifacts = [*sbom_arts, *async_arts, audit_art]
    sbom_ids = [art.artifact_id for art in sbom_arts]
    controls = [
        ControlMapping(
            clause_id="EU_AI_ACT_ART_9",
            title="Risk Management System",
            artifact_ids=["redteam_gate:cluster", "release_audit:cluster"],
        ),
        ControlMapping(
            clause_id="EU_AI_ACT_ART_12",
            title="Record-Keeping and Audit Logging",
            artifact_ids=[
                "golden_trace:cluster",
                "business_uat:cluster",
                "release_audit:cluster",
            ],
        ),
        ControlMapping(
            clause_id="EU_AI_ACT_ART_14",
            title="Human Oversight Boundaries",
            artifact_ids=["business_uat:cluster", "release_audit:cluster"],
        ),
        ControlMapping(
            clause_id="EU_AI_ACT_ART_15",
            title="Accuracy, Robustness, Cybersecurity",
            artifact_ids=[*sbom_ids, "golden_trace:cluster", "redteam_gate:cluster"],
        ),
        ControlMapping(
            clause_id="ISO_IEC_42001",
            title="AI Management System Traceability",
            artifact_ids=[*sbom_ids, "release_audit:cluster"],
        ),
    ]

    bundle = build_evidence_bundle(
        target_version=target_version,
        artifacts=artifacts,
        controls=controls,
    )
    if output_path is not None:
        resolved_out = output_path.resolve()
        resolved_out.parent.mkdir(parents=True, exist_ok=True)
        resolved_out.write_text(
            bundle.model_dump_json(indent=2) + "\n",
            encoding="utf-8",
        )
    return bundle


def _format_verify_summary(report: BundleVerificationReport) -> str:
    digest = (report.manifest_sha256 or "none")[:12]
    return (
        f"[compliance-pack] passed={report.passed} "
        f"artifacts={report.artifacts_verified} "
        f"violations={len(report.violations)} "
        f"manifest={digest}"
    )


def _format_matrix_summary(report: MatrixCheckReport) -> str:
    return (
        f"[compliance-matrix] passed={report.passed} "
        f"doc={report.doc_path} "
        f"missing={len(report.missing_clauses)} "
        f"violations={len(report.violations)}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for SHA-256 Release Evidence Bundle & matrix verification."""
    parser = argparse.ArgumentParser(
        description="Generate and verify SHA-256 Release Evidence Bundles (CR-034)."
    )
    parser.add_argument(
        "--generate-bundle",
        action="store_true",
        help="Run cluster verification gates and generate SHA-256 evidence bundle.",
    )
    parser.add_argument(
        "--verify-bundle",
        type=Path,
        default=None,
        help="Path to an existing Release Evidence Bundle JSON file to verify.",
    )
    parser.add_argument(
        "--check-matrix",
        action="store_true",
        help="Verify spanskikh/docs/COMPLIANCE_PACK.md clause coverage.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output JSON file path when using --generate-bundle.",
    )
    parser.add_argument(
        "--projects-root",
        type=Path,
        default=None,
        help="Workspace root directory containing spanskikh and 7 dev repos.",
    )
    parser.add_argument(
        "--target-version",
        type=str,
        default="1.0.0",
        help="Target release version recorded and audited (default: 1.0.0).",
    )
    parser.add_argument(
        "--repo-version",
        action="append",
        dest="repo_version_specs",
        default=None,
        help="Optional per-repo version override REPO=VERSION (CAPA-011).",
    )
    parser.add_argument(
        "--sbom-dir",
        type=Path,
        default=None,
        help="Optional directory for CycloneDX SBOM files.",
    )
    parser.add_argument(
        "--skip-sbom-gen",
        action="store_true",
        help="Reuse existing CycloneDX SBOM JSON files in --sbom-dir.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "summary"),
        default="json",
        help="Output format: 'json' report or one-line 'summary'.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    projects_root = (
        DEFAULT_REPO_ROOT.parent
        if args.projects_root is None
        else args.projects_root
    ).resolve()

    if args.verify_bundle is not None:
        bpath: Path = args.verify_bundle
        if not bpath.is_file():
            err = BundleVerificationReport(
                passed=False,
                bundle_path=bpath.name,
                artifacts_verified=0,
                violations=[
                    BundleVerificationViolation(
                        code=BundleViolationCode.MALFORMED_BUNDLE,
                        subject=bpath.name,
                        detail=f"Bundle file not found: {bpath.name}",
                    )
                ],
            )
            if args.format == "summary":
                print(_format_verify_summary(err))
            else:
                print(err.model_dump_json(indent=2))
            return 2

        try:
            raw_obj = json.loads(bpath.read_text(encoding="utf-8"))
            if not isinstance(raw_obj, dict):
                raise ValueError("Top-level JSON must be an object")
            report = verify_evidence_bundle(raw_obj, bundle_path=bpath.name)
        except (json.JSONDecodeError, ValidationError, ValueError) as exc:
            err = BundleVerificationReport(
                passed=False,
                bundle_path=bpath.name,
                artifacts_verified=0,
                violations=[
                    BundleVerificationViolation(
                        code=BundleViolationCode.MALFORMED_BUNDLE,
                        subject=bpath.name,
                        detail=f"Malformed evidence bundle: {exc}",
                    )
                ],
            )
            if args.format == "summary":
                print(_format_verify_summary(err))
            else:
                print(err.model_dump_json(indent=2))
            return 2

        if args.format == "summary":
            print(_format_verify_summary(report))
            for v in report.violations[:10]:
                print(f"  VIOLATION [{v.code}] {v.subject}: {v.detail}")
        else:
            print(report.model_dump_json(indent=2))
        return 0 if report.passed else 1

    if args.check_matrix:
        mrep = check_compliance_matrix(projects_root)
        if args.format == "summary":
            print(_format_matrix_summary(mrep))
            for item in mrep.violations[:10]:
                print(f"  VIOLATION {item}")
        else:
            print(mrep.model_dump_json(indent=2))
        return 0 if mrep.passed else 1

    if args.generate_bundle:
        explicit_versions = (
            parse_repo_version_overrides(args.repo_version_specs)
            if args.repo_version_specs
            else None
        )
        bundle = generate_cluster_evidence_bundle(
            projects_root=projects_root,
            target_version=str(args.target_version),
            repo_versions=explicit_versions,
            output_path=args.output,
            sbom_dir=args.sbom_dir,
            skip_sbom_gen=bool(args.skip_sbom_gen),
        )
        ver_report = verify_evidence_bundle(
            bundle,
            bundle_path=args.output.name if args.output is not None else None,
        )
        if args.format == "summary":
            print(_format_verify_summary(ver_report))
        else:
            print(bundle.model_dump_json(indent=2))
        return 0 if ver_report.passed else 1

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
