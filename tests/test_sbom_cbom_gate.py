"""Red-phase PyTest suites for sandbox_init.sbom_cbom_gate (CR-051)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sandbox_init.sbom_cbom_gate import (
    render_markdown_report,
    run_sbom_cbom_gate,
    scan_repo_crypto_cbom,
    scan_repo_sbom,
    verify_cbom_via_abstract_ops,
    verify_sbom_payload,
)

PROJECTS_ROOT = Path(__file__).resolve().parents[2]
HOME_TOKEN = "/" + "home/"
USERS_TOKEN = "/" + "Users/"


def _clean_bom(components: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a minimal valid CycloneDX SBOM dictionary for unit tests.

    Args:
        components: Component list to embed in the CycloneDX document.

    Returns:
        CycloneDX SBOM dictionary.
    """
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "components": components,
    }


@pytest.mark.ac("AC-04")
def test_poisoned_file_uri_and_host_home_path_rejected() -> None:
    """Verify CAPA-007 rejects poisoned file:// URIs and host path leaks."""
    poisoned_file_uri = _clean_bom(
        [
            {
                "name": "pydantic",
                "version": "2.9.0",
                "externalReferences": [
                    {
                        "type": "distribution",
                        "url": "file://" + HOME_TOKEN + "alice/wheels/p.whl",
                    }
                ],
            },
            {"name": "z3-solver", "version": "4.13.0"},
        ]
    )
    res_uri = verify_sbom_payload(poisoned_file_uri, repo="sandbox-init")
    assert res_uri.passed is False
    assert any("file://" in v for v in res_uri.violations)

    poisoned_home = _clean_bom(
        [
            {
                "name": "pydantic",
                "version": "2.9.0",
                "description": f"Built under {HOME_TOKEN}alice/src",
            },
            {"name": "z3-solver", "version": "4.13.0"},
        ]
    )
    res_home = verify_sbom_payload(poisoned_home, repo="sandbox-init")
    assert res_home.passed is False
    assert any(
        HOME_TOKEN in v or "host path" in v.lower()
        for v in res_home.violations
    )

    poisoned_users = _clean_bom(
        [
            {
                "name": "pydantic",
                "version": "2.9.0",
                "description": f"Built under {USERS_TOKEN}bob/src",
            },
            {"name": "z3-solver", "version": "4.13.0"},
        ]
    )
    res_users = verify_sbom_payload(poisoned_users, repo="sandbox-init")
    assert res_users.passed is False
    assert len(res_users.violations) >= 1


@pytest.mark.ac("AC-04")
def test_spanskikh_zero_dep_passes_and_telemetry_uses_sandbox_cdx() -> None:
    """Verify spanskikh passes zero-dep SBOM and telemetry-ops scans cleanly."""
    empty_hub_bom = _clean_bom([])
    res_hub = verify_sbom_payload(
        empty_hub_bom, repo="spanskikh", required_packages=()
    )
    assert res_hub.passed is True
    assert res_hub.violations == []

    if (PROJECTS_ROOT / "spanskikh").is_dir():
        live_hub = scan_repo_sbom(
            PROJECTS_ROOT, "spanskikh", required_packages=()
        )
        assert live_hub.passed is True
        assert live_hub.violations == []

    tel_dir = PROJECTS_ROOT / "telemetry-ops"
    tel_py = tel_dir / ".venv" / "bin" / "python"
    if not (tel_dir.is_dir() and tel_py.is_file()):
        pytest.skip("Sibling telemetry-ops venv unavailable in standalone CI")

    # NOTE: telemetry-ops lacks local cyclonedx-py; sandbox-init scans its venv.
    res_tel = scan_repo_sbom(PROJECTS_ROOT, "telemetry-ops")
    assert res_tel.passed is True
    assert res_tel.component_count >= 2
    assert res_tel.violations == []


@pytest.mark.ac("AC-05")
def test_cbom_scanner_and_pqc_verifier_sat_on_clean_fixture(
    tmp_path: Path,
) -> None:
    """Verify clean AST crypto fixture produces CycloneDX 1.6 CBOM and SAT."""
    abs_py = PROJECTS_ROOT / "abstract-ops" / ".venv" / "bin" / "python"
    if not abs_py.is_file():
        pytest.skip("Sibling abstract-ops venv unavailable in standalone CI")

    repo_dir = tmp_path / "clean-repo"
    src_dir = repo_dir / "src" / "clean_pkg"
    src_dir.mkdir(parents=True)
    (src_dir / "integrity.py").write_text(
        "import hashlib\n\n"
        "def digest(data: bytes) -> str:\n"
        "    return hashlib.sha256(data).hexdigest()\n",
        encoding="utf-8",
    )

    cbom_doc = scan_repo_crypto_cbom(
        repo_dir, "clean-repo", evaluation_date="2026-12-15"
    )
    assert cbom_doc["bomFormat"] == "CycloneDX"
    assert cbom_doc["specVersion"] == "1.6"
    assert len(cbom_doc["components"]) >= 1

    verdict = verify_cbom_via_abstract_ops(
        cbom_doc, projects_root=PROJECTS_ROOT, repo="clean-repo"
    )
    assert verdict.passed is True
    assert verdict.z3_status == "SAT"
    assert verdict.unsat_cores == []
    assert verdict.counterexample is None

    # Verify deterministic offline report rendering with zero host-path leaks.
    gate_report = run_sbom_cbom_gate(
        PROJECTS_ROOT,
        repos=["spanskikh", "sandbox-init"],
        skip_sbom_generate=True,
    )
    assert gate_report.passed is True
    md_text = render_markdown_report(gate_report)
    assert "spanskikh" in md_text
    assert "sandbox-init" in md_text
    assert HOME_TOKEN not in md_text


@pytest.mark.ac("AC-05")
@pytest.mark.parametrize(
    ("fixture_name", "source_code", "expected_inv"),
    [
        (
            "weak-md5-repo",
            "import hashlib\n"
            "def legacy_hash(data: bytes) -> str:\n"
            "    return hashlib.md5(data).hexdigest()\n",
            "PQC-INV-01",
        ),
        (
            "weak-rsa1024-repo",
            "from cryptography.hazmat.primitives.asymmetric import rsa\n"
            "def gen_key() -> object:\n"
            "    return rsa.generate_private_key(\n"
            "        public_exponent=65537, key_size=1024\n"
            "    )\n",
            "PQC-INV-02",
        ),
    ],
)
def test_cbom_scanner_and_pqc_verifier_unsat_on_md5_and_rsa1024(
    tmp_path: Path,
    fixture_name: str,
    source_code: str,
    expected_inv: str,
) -> None:
    """Verify injected MD5 and RSA-1024 trigger PQC UNSAT counterexamples."""
    abs_py = PROJECTS_ROOT / "abstract-ops" / ".venv" / "bin" / "python"
    if not abs_py.is_file():
        pytest.skip("Sibling abstract-ops venv unavailable in standalone CI")

    repo_dir = tmp_path / fixture_name
    pkg = fixture_name.replace("-", "_")
    src_dir = repo_dir / "src" / pkg
    src_dir.mkdir(parents=True)
    (src_dir / "crypto_mod.py").write_text(source_code, encoding="utf-8")

    cbom_doc = scan_repo_crypto_cbom(
        repo_dir, fixture_name, evaluation_date="2026-12-15"
    )
    verdict = verify_cbom_via_abstract_ops(
        cbom_doc, projects_root=PROJECTS_ROOT, repo=fixture_name
    )

    assert verdict.passed is False
    assert verdict.z3_status == "UNSAT"
    assert len(verdict.unsat_cores) >= 1
    assert verdict.counterexample is not None
    assert any(expected_inv in item for item in verdict.violations)
