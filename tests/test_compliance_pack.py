from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from sandbox_init import compliance_pack
from sandbox_init.business_uat import BusinessUatReport
from sandbox_init.compliance_pack import (
    REQUIRED_ARTIFACT_KINDS,
    REQUIRED_CONTROL_CLAUSES,
    ArtifactKind,
    BundleViolationCode,
    ControlMapping,
    EvidenceArtifact,
    ReleaseEvidenceBundle,
    build_evidence_bundle,
    canonical_json_bytes,
    compute_sha256,
    main,
    make_evidence_artifact,
    verify_evidence_bundle,
)
from sandbox_init.orchestrator import GoldenReplayReport, GoldenTraceBundle
from sandbox_init.redteam import RedTeamCampaignReport

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_SCRIPT = REPO_ROOT / "scripts" / "run_compliance_pack.sh"
SIBLING_REPOS: tuple[str, ...] = (
    "spanskikh",
    "abstract-ops",
    "interview-ops",
    "hostel-ops",
    "logistics-ops",
    "telemetry-ops",
    "fin-ops",
)
HAS_FULL_CLUSTER = all((REPO_ROOT.parent / name).is_dir() for name in SIBLING_REPOS)


def _make_clean_bundle(
    *,
    target_version: str = "1.0.0",
    omit_kind: ArtifactKind | None = None,
    fail_kind: ArtifactKind | None = None,
    omit_clause: str | None = None,
    extra_payload: dict[str, Any] | None = None,
) -> ReleaseEvidenceBundle:
    specs: list[tuple[str, ArtifactKind, str, list[str], dict[str, Any]]] = [
        (
            "sbom:sandbox-init",
            ArtifactKind.SBOM,
            "sandbox-init",
            ["EU_AI_ACT_ART_15", "ISO_IEC_42001"],
            {"bom_format": "CycloneDX", "component_count": 42, "removed_file_refs": 0},
        ),
        (
            "golden_trace:cluster",
            ArtifactKind.GOLDEN_TRACE,
            "cluster",
            ["EU_AI_ACT_ART_12", "EU_AI_ACT_ART_15"],
            {"scenarios_verified": 5, "mismatches": 0},
        ),
        (
            "redteam_gate:cluster",
            ArtifactKind.REDTEAM_GATE,
            "cluster",
            ["EU_AI_ACT_ART_9", "EU_AI_ACT_ART_15"],
            {"total_attacks": 25, "blocked_unsat_count": 25, "false_sat_escapes": 0},
        ),
        (
            "business_uat:cluster",
            ArtifactKind.BUSINESS_UAT,
            "cluster",
            ["EU_AI_ACT_ART_12", "EU_AI_ACT_ART_14"],
            {"total_scenarios": 5, "passed_scenarios": 5, "failed_scenarios": 0},
        ),
        (
            "release_audit:cluster",
            ArtifactKind.RELEASE_AUDIT,
            "cluster",
            ["EU_AI_ACT_ART_9", "EU_AI_ACT_ART_14", "ISO_IEC_42001"],
            {"repos_audited": ["spanskikh", "sandbox-init"], "violations": 0},
        ),
    ]

    artifacts: list[EvidenceArtifact] = []
    for art_id, kind, repo, clauses, payload in specs:
        if kind == omit_kind:
            continue
        merged_payload = dict(payload)
        if extra_payload is not None and kind == ArtifactKind.SBOM:
            merged_payload.update(extra_payload)
        artifacts.append(
            make_evidence_artifact(
                artifact_id=art_id,
                kind=kind,
                repo=repo,
                passed=(kind != fail_kind),
                control_clauses=clauses,
                payload=merged_payload,
            )
        )

    present_ids = {art.artifact_id for art in artifacts}
    clause_specs: list[tuple[str, str, list[str]]] = [
        ("EU_AI_ACT_ART_9", "Risk Management System", ["redteam_gate:cluster"]),
        ("EU_AI_ACT_ART_12", "Record-Keeping and Audit Logging", ["golden_trace:cluster"]),
        ("EU_AI_ACT_ART_14", "Human Oversight Boundaries", ["business_uat:cluster"]),
        ("EU_AI_ACT_ART_15", "Accuracy, Robustness, Cybersecurity", ["sbom:sandbox-init"]),
        ("ISO_IEC_42001", "AI Management System Traceability", ["release_audit:cluster"]),
    ]
    controls: list[ControlMapping] = []
    for clause_id, title, art_ids in clause_specs:
        if clause_id == omit_clause:
            continue
        mapped = [aid for aid in art_ids if aid in present_ids]
        if not mapped and artifacts:
            mapped = [artifacts[0].artifact_id]
        controls.append(
            ControlMapping(clause_id=clause_id, title=title, artifact_ids=mapped)
        )

    return build_evidence_bundle(
        target_version=target_version,
        artifacts=artifacts,
        controls=controls,
    )


def _seed_synthetic_sboms(sbom_dir: Path) -> None:
    sbom_dir.mkdir(parents=True, exist_ok=True)
    for repo in (
        "sandbox-init",
        "abstract-ops",
        "interview-ops",
        "hostel-ops",
        "logistics-ops",
        "telemetry-ops",
        "fin-ops",
    ):
        bom = {
            "bomFormat": "CycloneDX",
            "specVersion": "1.5",
            "version": 1,
            "components": [
                {"name": "pydantic", "version": "2.9.0", "purl": "pkg:pypi/pydantic@2.9.0"},
                {"name": "z3-solver", "version": "4.13.0", "purl": "pkg:pypi/z3-solver@4.13.0"},
            ],
        }
        (sbom_dir / f"{repo}.sbom.cdx.json").write_text(
            json.dumps(bom, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


def test_canonical_hash_is_byte_deterministic() -> None:
    first = {"z": [3, 2, 1], "a": {"y": True, "x": 42}, "m": "clean"}
    second = {"m": "clean", "a": {"x": 42, "y": True}, "z": [3, 2, 1]}
    mutated = {"m": "clean", "a": {"x": 43, "y": True}, "z": [3, 2, 1]}

    bytes_first = canonical_json_bytes(first)
    bytes_second = canonical_json_bytes(second)
    assert bytes_first == bytes_second

    digest_first = compute_sha256(first)
    digest_second = compute_sha256(second)
    assert digest_first == digest_second
    assert len(digest_first) == 64
    assert digest_first == digest_first.lower()
    assert compute_sha256(mutated) != digest_first


def test_verify_bundle_passes_on_clean_bundle(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = _make_clean_bundle(target_version="1.0.0")
    assert len(REQUIRED_ARTIFACT_KINDS) == 5
    assert len(REQUIRED_CONTROL_CLAUSES) == 5

    report = verify_evidence_bundle(bundle)
    assert report.passed is True, report.model_dump_json(indent=2)
    assert report.violations == []
    assert report.artifacts_verified == 5
    assert report.manifest_sha256 == bundle.manifest_sha256

    bundle_path = tmp_path / "release-evidence-v1.0.0.json"
    bundle_path.write_text(bundle.model_dump_json(indent=2) + "\n", encoding="utf-8")

    rc_sum = main(["--verify-bundle", str(bundle_path), "--format", "summary"])
    assert rc_sum == 0
    out_sum = capsys.readouterr().out.strip()
    assert "[compliance-pack] passed=True" in out_sum

    rc_json = main(["--verify-bundle", str(bundle_path), "--format", "json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["artifacts_verified"] == 5


def test_verify_bundle_detects_artifact_payload_tamper(tmp_path: Path) -> None:
    bundle = _make_clean_bundle(target_version="1.0.0")
    raw: dict[str, Any] = json.loads(bundle.model_dump_json())
    for art in raw["artifacts"]:
        if art["kind"] == ArtifactKind.REDTEAM_GATE:
            art["payload"]["false_sat_escapes"] = 1

    report = verify_evidence_bundle(raw)
    assert report.passed is False
    codes = {v.code for v in report.violations}
    assert BundleViolationCode.ARTIFACT_DIGEST_MISMATCH in codes

    tampered_path = tmp_path / "tampered-payload.json"
    tampered_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    assert main(["--verify-bundle", str(tampered_path), "--format", "json"]) == 1


def test_verify_bundle_detects_manifest_digest_tamper(tmp_path: Path) -> None:
    bundle = _make_clean_bundle(target_version="1.0.0")
    raw: dict[str, Any] = json.loads(bundle.model_dump_json())
    orig = str(raw["manifest_sha256"])
    flipped = ("0" if orig[0] != "0" else "1") + orig[1:]
    raw["manifest_sha256"] = flipped

    report = verify_evidence_bundle(raw)
    assert report.passed is False
    codes = {v.code for v in report.violations}
    assert BundleViolationCode.MANIFEST_DIGEST_MISMATCH in codes
    assert BundleViolationCode.ARTIFACT_DIGEST_MISMATCH not in codes

    tampered_path = tmp_path / "tampered-manifest.json"
    tampered_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    assert main(["--verify-bundle", str(tampered_path), "--format", "summary"]) == 1


def test_verify_bundle_detects_missing_required_artifact_kind() -> None:
    bundle = _make_clean_bundle(omit_kind=ArtifactKind.REDTEAM_GATE)
    report = verify_evidence_bundle(bundle)
    assert report.passed is False
    codes = {v.code for v in report.violations}
    assert BundleViolationCode.MISSING_REQUIRED_ARTIFACT in codes


def test_verify_bundle_detects_failed_artifact_and_unmapped_control() -> None:
    failed_bundle = _make_clean_bundle(fail_kind=ArtifactKind.BUSINESS_UAT)
    failed_report = verify_evidence_bundle(failed_bundle)
    assert failed_report.passed is False
    assert BundleViolationCode.FAILED_ARTIFACT_GATE in {
        v.code for v in failed_report.violations
    }

    unmapped_bundle = _make_clean_bundle(omit_clause="EU_AI_ACT_ART_14")
    unmapped_report = verify_evidence_bundle(unmapped_bundle)
    assert unmapped_report.passed is False
    assert BundleViolationCode.UNMAPPED_CONTROL_CLAUSE in {
        v.code for v in unmapped_report.violations
    }


def test_verify_bundle_rejects_host_path_or_file_uri_leak() -> None:
    leaked_home = "/" + "home/" + "alice/workspace/secret.json"
    home_bundle = _make_clean_bundle(extra_payload={"source": leaked_home})
    home_report = verify_evidence_bundle(home_bundle)
    assert home_report.passed is False
    assert BundleViolationCode.HOST_PATH_OR_URI_LEAK in {
        v.code for v in home_report.violations
    }

    leaked_uri = "file://" + "/workspace/editable-pkg"
    uri_bundle = _make_clean_bundle(extra_payload={"uri": leaked_uri})
    uri_report = verify_evidence_bundle(uri_bundle)
    assert uri_report.passed is False
    assert BundleViolationCode.HOST_PATH_OR_URI_LEAK in {
        v.code for v in uri_report.violations
    }


def test_verify_bundle_malformed_json_returns_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not valid json\n", encoding="utf-8")
    rc_bad = main(["--verify-bundle", str(broken), "--format", "json"])
    assert rc_bad == 2
    _ = capsys.readouterr()

    wrong_schema = tmp_path / "wrong-schema.json"
    wrong_schema.write_text('{"unexpected": true}\n', encoding="utf-8")
    rc_schema = main(["--verify-bundle", str(wrong_schema), "--format", "summary"])
    assert rc_schema == 2


def test_check_matrix_cli_passes_and_fails_on_missing_clause(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    comp_doc = tmp_path / "spanskikh" / "docs" / "COMPLIANCE_PACK.md"
    comp_doc.parent.mkdir(parents=True, exist_ok=True)
    comp_doc.write_text(
        "# Compliance Pack\n\n"
        "Engineering readiness evidence; not legal advice or certification.\n"
        "Separates SDLC controls from runtime operator oversight.\n"
        "- EU AI Act Article 9 (Risk Management)\n"
        "- EU AI Act Article 12 (Record-Keeping)\n"
        "- EU AI Act Article 14 (Human Oversight)\n"
        "- EU AI Act Article 15 (Accuracy, Robustness, Cybersecurity)\n"
        "- ISO/IEC 42001 (AI Management System)\n",
        encoding="utf-8",
    )

    rc_ok = main(
        [
            "--check-matrix",
            "--projects-root",
            str(tmp_path),
            "--format",
            "json",
        ]
    )
    assert rc_ok == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["passed"] is True
    assert payload_ok["missing_clauses"] == []

    comp_doc.write_text(
        "# Compliance Pack\n\n"
        "Engineering readiness evidence; not legal certification.\n"
        "SDLC vs runtime operator oversight.\n"
        "- EU AI Act Article 9\n"
        "- EU AI Act Article 12\n"
        "- EU AI Act Article 14\n"
        "- ISO/IEC 42001\n",
        encoding="utf-8",
    )
    rc_fail = main(
        [
            "--check-matrix",
            "--projects-root",
            str(tmp_path),
            "--format",
            "summary",
        ]
    )
    assert rc_fail == 1
    out_fail = capsys.readouterr().out.strip()
    assert "passed=False" in out_fail


def test_run_compliance_pack_script_dry_run() -> None:
    assert RUNNER_SCRIPT.is_file(), "Missing scripts/run_compliance_pack.sh"
    script_text = RUNNER_SCRIPT.read_text(encoding="utf-8")
    for token in ("PYTHON_BIN", ".venv/bin/python", "python3", "PAGER=cat"):
        assert token in script_text, f"Missing CAPA-010/hygiene token: {token}"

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
    assert "=== DRY-RUN COMPLIANCE PACK (CR-034) ===" in proc.stdout
    assert "sandbox_init.compliance_pack" in proc.stdout


@pytest.mark.slow
@pytest.mark.skipif(
    not HAS_FULL_CLUSTER,
    reason="Sibling cluster repositories absent in standalone single-repo clone",
)
def test_end_to_end_cluster_evidence_bundle_generation_and_verify(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    session_golden_replay: tuple[Path, GoldenTraceBundle, GoldenReplayReport],
    session_redteam_run: tuple[RedTeamCampaignReport, Path],
    session_business_uat_run: tuple[BusinessUatReport, Path],
) -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    target_ver = str(pyproject["project"]["version"])
    sbom_dir = tmp_path / "sboms"
    _seed_synthetic_sboms(sbom_dir)
    out_bundle = tmp_path / f"evidence-v{target_ver}.json"

    _, _, golden_rep = session_golden_replay
    redteam_rep, _ = session_redteam_run
    uat_rep, _ = session_business_uat_run

    async def _cached_golden(*args: object, **kwargs: object) -> GoldenReplayReport:
        return golden_rep

    async def _cached_redteam(
        *args: object, **kwargs: object
    ) -> RedTeamCampaignReport:
        return redteam_rep

    async def _cached_uat(*args: object, **kwargs: object) -> BusinessUatReport:
        return uat_rep

    monkeypatch.setattr(
        compliance_pack, "replay_and_verify_golden_trace", _cached_golden
    )
    monkeypatch.setattr(compliance_pack, "run_redteam_campaign", _cached_redteam)
    monkeypatch.setattr(compliance_pack, "run_business_uat_suite", _cached_uat)

    rc_gen = main(
        [
            "--generate-bundle",
            "--projects-root",
            str(REPO_ROOT.parent),
            "--target-version",
            target_ver,
            "--sbom-dir",
            str(sbom_dir),
            "--skip-sbom-gen",
            "--output",
            str(out_bundle),
            "--format",
            "summary",
        ]
    )
    assert rc_gen == 0
    _ = capsys.readouterr()
    assert out_bundle.is_file()

    raw_text = out_bundle.read_text(encoding="utf-8")
    assert "file://" not in raw_text
    assert ("/" + "home/") not in raw_text
    assert ("/" + "Users/") not in raw_text

    rc_ver = main(["--verify-bundle", str(out_bundle), "--format", "json"])
    assert rc_ver == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["violations"] == []
    assert payload["artifacts_verified"] >= 11
