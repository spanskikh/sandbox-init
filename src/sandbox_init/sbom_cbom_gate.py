"""Cross-repo CycloneDX SBOM & PQC CBOM verification gate (FEAT-040)."""

from __future__ import annotations

import argparse
import ast
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sandbox_init.manifest import load_cluster_manifest
from sandbox_init.sbom import (
    DEFAULT_REQUIRED_PACKAGES,
    extract_component_fingerprints,
    sanitize_sbom_file,
)

_HOME_TOKEN = "/" + "home/"
_USERS_TOKEN = "/" + "Users/"
_HOST_PATH_TOKENS: tuple[str, ...] = (_HOME_TOKEN, _USERS_TOKEN)

_HASHLIB_SPECS: dict[str, tuple[str, str, int, int]] = {
    "md5": ("MD5", "MD5", 0, 0),
    "sha1": ("SHA-1", "SHA-1", 0, 0),
    "sha256": ("SHA-256", "256", 256, 1),
    "sha384": ("SHA-384", "384", 384, 1),
    "sha512": ("SHA-512", "512", 512, 1),
    "sha3_256": ("SHA3-256", "256", 256, 1),
    "sha3_384": ("SHA3-384", "384", 384, 1),
    "sha3_512": ("SHA3-512", "512", 512, 1),
    "blake2b": ("BLAKE2b", "512", 256, 1),
    "blake2s": ("BLAKE2s", "256", 256, 1),
}

_CRYPTO_HASH_SPECS: dict[str, tuple[str, str, int, int]] = {
    "MD5": ("MD5", "MD5", 0, 0),
    "SHA1": ("SHA-1", "SHA-1", 0, 0),
    "SHA256": ("SHA-256", "256", 256, 1),
    "SHA384": ("SHA-384", "384", 384, 1),
    "SHA512": ("SHA-512", "512", 512, 1),
}

_CIPHER_SPECS: dict[str, tuple[str, str, str, int, int]] = {
    "TripleDES": ("3DES", "block-cipher", "3DES", 0, 0),
    "DES3": ("3DES", "block-cipher", "3DES", 0, 0),
    "DES": ("DES", "block-cipher", "DES", 0, 0),
    "ARC4": ("RC4", "stream-cipher", "RC4", 0, 0),
    "AES": ("AES-256", "block-cipher", "256", 256, 1),
}

_ABSTRACT_IPC_SNIPPET = (
    "import json, sys; "
    "from abstract_ops.cbom_contracts import CbomDocument; "
    "from abstract_ops.pqc_verifier import verify_cbom_pqc_readiness; "
    "raw = json.loads(sys.stdin.read()); "
    "doc = CbomDocument.model_validate(raw); "
    "verdict = verify_cbom_pqc_readiness(doc); "
    "sys.stdout.write(verdict.model_dump_json())"
)


class RepoSbomResult(BaseModel):
    """Per-repository CAPA-007 PEP 610 SBOM hygiene verdict."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo: str = Field(min_length=1)
    passed: bool
    component_count: int = Field(ge=0)
    removed_file_refs: int = Field(ge=0)
    violations: list[str] = Field(default_factory=list)


class RepoCbomResult(BaseModel):
    """Per-repository Z3 PQC CBOM verification verdict via abstract-ops."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo: str = Field(min_length=1)
    passed: bool
    z3_status: Literal["SAT", "UNSAT", "ERROR"]
    component_count: int = Field(ge=0)
    unsat_cores: list[list[str]] = Field(default_factory=list)
    counterexample: dict[str, Any] | None = None
    violations: list[str] = Field(default_factory=list)


class SbomCbomGateReport(BaseModel):
    """Aggregated 7-repository SBOM hygiene and CBOM PQC readiness report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    repos_checked: list[str]
    sbom_results: list[RepoSbomResult]
    cbom_results: list[RepoCbomResult]
    violations: list[str] = Field(default_factory=list)


def _default_required_packages(repo: str) -> tuple[str, ...]:
    if repo == "spanskikh":
        return ()
    return DEFAULT_REQUIRED_PACKAGES


def verify_sbom_payload(
    bom: Mapping[str, Any],
    *,
    repo: str,
    required_packages: Sequence[str] | None = None,
) -> RepoSbomResult:
    """Validate CycloneDX SBOM format, CAPA-007 path hygiene, and packages.

    Args:
        bom: Parsed CycloneDX SBOM JSON mapping.
        repo: Target repository name for diagnostics and default packages.
        required_packages: Optional sequence of mandatory package names;
            defaults to () for spanskikh and ('z3-solver', 'pydantic') else.

    Returns:
        RepoSbomResult with pass/fail status, component count, and violations.
    """
    req_pkgs = (
        _default_required_packages(repo)
        if required_packages is None
        else tuple(required_packages)
    )
    violations: list[str] = []

    bom_format = str(bom.get("bomFormat", ""))
    if bom_format != "CycloneDX":
        violations.append(
            f"Invalid bomFormat={bom_format!r}; expected 'CycloneDX'"
        )

    serialized = json.dumps(bom, sort_keys=True)
    if "file://" in serialized:
        violations.append(
            "CAPA-007 violation: forbidden 'file://' URI present in SBOM"
        )

    for token in _HOST_PATH_TOKENS:
        if token in serialized:
            violations.append(
                f"CAPA-007 violation: host path token {token!r} leaked in SBOM"
            )

    fingerprints = extract_component_fingerprints(bom)
    present_names = {fp[0] for fp in fingerprints}
    missing = sorted(set(req_pkgs) - present_names)
    if missing:
        violations.append(f"Missing required SBOM packages: {missing}")

    return RepoSbomResult(
        repo=repo,
        passed=not violations,
        component_count=len(fingerprints),
        removed_file_refs=0,
        violations=violations,
    )


def _resolve_cyclonedx_binary(projects_root: Path, repo_dir: Path) -> Path | None:
    """Locate cyclonedx-py preferring repo venv, then sandbox-init venv."""
    candidates = [
        repo_dir / ".venv" / "bin" / "cyclonedx-py",
        projects_root / "sandbox-init" / ".venv" / "bin" / "cyclonedx-py",
        Path(sys.executable).parent / "cyclonedx-py",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def scan_repo_sbom(
    projects_root: Path,
    repo: str,
    *,
    required_packages: Sequence[str] | None = None,
) -> RepoSbomResult:
    """Generate, sanitize, and verify a CycloneDX SBOM inside TemporaryDirectory.

    Args:
        projects_root: Workspace root containing cluster repositories.
        repo: Target repository name (e.g. 'spanskikh', 'telemetry-ops').
        required_packages: Optional sequence of required package names.

    Returns:
        RepoSbomResult reflecting PEP 610 sanitization and hygiene checks.
    """
    root = Path(projects_root).resolve()
    repo_dir = root / repo
    req_pkgs = (
        _default_required_packages(repo)
        if required_packages is None
        else tuple(required_packages)
    )
    if not repo_dir.is_dir():
        return RepoSbomResult(
            repo=repo,
            passed=False,
            component_count=0,
            removed_file_refs=0,
            violations=[f"Repository directory not found: {repo}"],
        )

    target_py = repo_dir / ".venv" / "bin" / "python"
    if repo == "spanskikh" and not target_py.is_file():
        pyproj = repo_dir / "pyproject.toml"
        deps: list[Any] = []
        if pyproj.is_file():
            meta = tomllib.loads(pyproj.read_text(encoding="utf-8"))
            raw_deps = meta.get("project", {}).get("dependencies", [])
            if isinstance(raw_deps, list):
                deps = raw_deps
        if deps:
            return RepoSbomResult(
                repo=repo,
                passed=False,
                component_count=0,
                removed_file_refs=0,
                violations=[
                    "spanskikh declares runtime dependencies without a .venv"
                ],
            )
        zero_dep_bom: dict[str, Any] = {
            "bomFormat": "CycloneDX",
            "specVersion": "1.5",
            "components": [],
        }
        return verify_sbom_payload(
            zero_dep_bom, repo=repo, required_packages=req_pkgs
        )

    cdx_bin = _resolve_cyclonedx_binary(root, repo_dir)
    if cdx_bin is None:
        return RepoSbomResult(
            repo=repo,
            passed=False,
            component_count=0,
            removed_file_refs=0,
            violations=["cyclonedx-py binary not found in repo or sandbox-init"],
        )

    if not target_py.is_file():
        return RepoSbomResult(
            repo=repo,
            passed=False,
            component_count=0,
            removed_file_refs=0,
            violations=[f"Target venv python not found for {repo}"],
        )

    # NOTE: Use TemporaryDirectory so zero user clutter remains in /tmp.
    with tempfile.TemporaryDirectory(prefix="sbom_gate_") as tmp_dir:
        out_path = Path(tmp_dir) / f"{repo}.sbom.json"
        cmd = [
            str(cdx_bin),
            "environment",
            "-o",
            str(out_path),
            str(target_py),
        ]
        proc = subprocess.run(
            cmd,
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not out_path.is_file():
            detail = (proc.stderr or proc.stdout).strip()[:200]
            return RepoSbomResult(
                repo=repo,
                passed=False,
                component_count=0,
                removed_file_refs=0,
                violations=[f"cyclonedx-py failed ({proc.returncode}): {detail}"],
            )

        san_report = sanitize_sbom_file(
            out_path,
            out_path,
            verify=False,
            required_packages=req_pkgs,
        )
        bom_data = json.loads(out_path.read_text(encoding="utf-8"))
        verdict = verify_sbom_payload(
            bom_data, repo=repo, required_packages=req_pkgs
        )
        return RepoSbomResult(
            repo=verdict.repo,
            passed=verdict.passed,
            component_count=verdict.component_count,
            removed_file_refs=san_report.removed_file_refs,
            violations=verdict.violations,
        )


def _make_cbom_component(
    *,
    bom_ref: str,
    name: str,
    primitive: str,
    param_set: str | None = None,
    classical_bits: int | None = None,
    nist_level: int | None = None,
) -> dict[str, Any]:
    alg_props: dict[str, Any] = {"primitive": primitive}
    if param_set is not None:
        alg_props["parameterSetIdentifier"] = param_set
    if classical_bits is not None:
        alg_props["classicalSecurityLevel"] = classical_bits
    if nist_level is not None:
        alg_props["nistQuantumSecurityLevel"] = nist_level
    return {
        "bom-ref": bom_ref[:128],
        "name": name[:128],
        "type": "cryptographic-asset",
        "cryptoProperties": {
            "assetType": "algorithm",
            "algorithmProperties": alg_props,
        },
    }


def _extract_int_arg(
    call: ast.Call, keyword: str, pos_index: int, default: int
) -> int:
    for kw in call.keywords:
        if (
            kw.arg == keyword
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, int)
            and not isinstance(kw.value.value, bool)
        ):
            return kw.value.value
    if len(call.args) > pos_index:
        arg = call.args[pos_index]
        if (
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, int)
            and not isinstance(arg.value, bool)
        ):
            return arg.value
    return default


def _rsa_classical_bits(key_size: int) -> int:
    if key_size <= 1024:
        return 80
    if key_size <= 2048:
        return 112
    if key_size <= 3072:
        return 128
    return 152


def _collect_imports(tree: ast.AST) -> tuple[dict[str, str], dict[str, str]]:
    """Map local aliases to module names and imported symbol qualified paths."""
    mod_aliases: dict[str, str] = {}
    sym_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                mod_aliases[local] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                local = alias.asname or alias.name
                sym_aliases[local] = f"{node.module}.{alias.name}"
    return mod_aliases, sym_aliases


def _resolve_call_target(
    func: ast.expr,
    mod_aliases: Mapping[str, str],
    sym_aliases: Mapping[str, str],
) -> tuple[str, str] | None:
    """Resolve an AST call target to (qualified_module_or_symbol, attr_name)."""
    if isinstance(func, ast.Name):
        qual = sym_aliases.get(func.id)
        if qual is not None:
            parts = qual.rsplit(".", 1)
            if len(parts) == 2:
                return parts[0], parts[1]
        return None
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        base = func.value.id
        if base in mod_aliases:
            return mod_aliases[base], func.attr
        if base in sym_aliases:
            return sym_aliases[base], func.attr
    return None


def _scan_python_file_crypto(
    py_file: Path,
    rel_posix: str,
    repo_name: str,
    used_refs: set[str],
) -> list[dict[str, Any]]:
    """Parse one Python source file AST and extract cryptographic components."""
    source = py_file.read_text(encoding="utf-8", errors="ignore")
    try:
        tree = ast.parse(source, filename=rel_posix)
    except SyntaxError:
        return []

    mod_aliases, sym_aliases = _collect_imports(tree)
    components: list[dict[str, Any]] = []

    def _unique_ref(lineno: int, alg_name: str) -> str:
        slug = re.sub(r"[^a-zA-Z0-9-]+", "-", alg_name).strip("-").lower()
        base = f"{repo_name}:{rel_posix}:{lineno}:{slug}"[:120]
        candidate = base
        suffix = 1
        while candidate in used_refs:
            candidate = f"{base}-{suffix}"[:128]
            suffix += 1
        used_refs.add(candidate)
        return candidate

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = _resolve_call_target(node.func, mod_aliases, sym_aliases)
        if target is None:
            continue
        owner, attr = target
        lineno = getattr(node, "lineno", 0)

        if owner == "hashlib":
            if attr == "new" and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(
                    arg0.value, str
                ):
                    norm = arg0.value.lower().replace("-", "")
                    if norm in _HASHLIB_SPECS:
                        name, param, c_bits, q_lvl = _HASHLIB_SPECS[norm]
                        components.append(
                            _make_cbom_component(
                                bom_ref=_unique_ref(lineno, name),
                                name=name,
                                primitive="hash",
                                param_set=param,
                                classical_bits=c_bits,
                                nist_level=q_lvl,
                            )
                        )
            elif attr in _HASHLIB_SPECS:
                name, param, c_bits, q_lvl = _HASHLIB_SPECS[attr]
                components.append(
                    _make_cbom_component(
                        bom_ref=_unique_ref(lineno, name),
                        name=name,
                        primitive="hash",
                        param_set=param,
                        classical_bits=c_bits,
                        nist_level=q_lvl,
                    )
                )

        elif owner.endswith("asymmetric.rsa") and attr == "generate_private_key":
            key_size = _extract_int_arg(node, "key_size", 1, 2048)
            alg_name = f"RSA-{key_size}"
            components.append(
                _make_cbom_component(
                    bom_ref=_unique_ref(lineno, alg_name),
                    name=alg_name,
                    primitive="pke",
                    param_set=alg_name,
                    classical_bits=_rsa_classical_bits(key_size),
                    nist_level=0,
                )
            )

        elif owner.endswith("asymmetric.ec") and attr == "generate_private_key":
            curve_name = "ECDSA-P-256"
            if node.args and isinstance(node.args[0], ast.Call):
                curve_fn = node.args[0].func
                if isinstance(curve_fn, ast.Attribute):
                    curve_name = f"ECDSA-{curve_fn.attr.upper()}"
                elif isinstance(curve_fn, ast.Name):
                    curve_name = f"ECDSA-{curve_fn.id.upper()}"
            components.append(
                _make_cbom_component(
                    bom_ref=_unique_ref(lineno, curve_name),
                    name=curve_name,
                    primitive="signature",
                    param_set=curve_name,
                    classical_bits=128,
                    nist_level=0,
                )
            )

        elif (
            owner.endswith("primitives.hashes") or owner.endswith(".Hash")
        ) and attr in _CRYPTO_HASH_SPECS:
            name, param, c_bits, q_lvl = _CRYPTO_HASH_SPECS[attr]
            components.append(
                _make_cbom_component(
                    bom_ref=_unique_ref(lineno, name),
                    name=name,
                    primitive="hash",
                    param_set=param,
                    classical_bits=c_bits,
                    nist_level=q_lvl,
                )
            )

        elif (
            owner.endswith("ciphers.algorithms") or owner.endswith(".Cipher")
        ) and attr in _CIPHER_SPECS:
            name, prim, param, c_bits, q_lvl = _CIPHER_SPECS[attr]
            components.append(
                _make_cbom_component(
                    bom_ref=_unique_ref(lineno, name),
                    name=name,
                    primitive=prim,
                    param_set=param,
                    classical_bits=c_bits,
                    nist_level=q_lvl,
                )
            )

    return components


def scan_repo_crypto_cbom(
    repo_dir: Path,
    repo_name: str,
    *,
    evaluation_date: str | None = None,
) -> dict[str, Any]:
    """Deterministically synthesize a CycloneDX 1.6 CBOM from Python AST.

    Args:
        repo_dir: Path to target repository root directory.
        repo_name: Logical repository identifier used in bom-ref prefixes.
        evaluation_date: Optional ISO date (YYYY-MM-DD); defaults to today.

    Returns:
        CycloneDX 1.6 CbomDocument-compatible JSON dictionary with at least
        one deterministic cryptographic component.
    """
    eval_date = (
        evaluation_date
        if evaluation_date is not None
        else datetime.date.today().isoformat()
    )
    src_root = Path(repo_dir).resolve() / "src"
    used_refs: set[str] = set()
    components: list[dict[str, Any]] = []

    if src_root.is_dir():
        for py_file in sorted(src_root.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            rel_posix = py_file.relative_to(Path(repo_dir).resolve()).as_posix()
            found = _scan_python_file_crypto(
                py_file, rel_posix, repo_name, used_refs
            )
            components.extend(found)
            if len(components) >= 128:
                components = components[:128]
                break

    if not components:
        # INVARIANT: CbomDocument requires min_length=1; emit baseline SHA-256.
        components.append(
            _make_cbom_component(
                bom_ref=f"{repo_name}:baseline:sha-256",
                name="SHA-256",
                primitive="hash",
                param_set="256",
                classical_bits=256,
                nist_level=1,
            )
        )

    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "evaluationDate": eval_date,
        "minNistQuantumLevel": 3,
        "components": components,
    }


def verify_cbom_via_abstract_ops(
    cbom_doc: Mapping[str, Any],
    *,
    projects_root: Path,
    repo: str,
) -> RepoCbomResult:
    """Verify a CycloneDX 1.6 CBOM using abstract-ops Z3 PQC-INV-01..05 IPC.

    Args:
        cbom_doc: CycloneDX 1.6 CbomDocument JSON payload.
        projects_root: Workspace root containing sibling abstract-ops venv.
        repo: Target repository name being audited.

    Returns:
        RepoCbomResult carrying SAT/UNSAT/ERROR status, unsat_cores, and
        concrete counterexample witness.
    """
    root = Path(projects_root).resolve()
    abs_py = root / "abstract-ops" / ".venv" / "bin" / "python"
    abs_src = root / "abstract-ops" / "src"
    raw_comps = cbom_doc.get("components", [])
    comp_cnt = len(raw_comps) if isinstance(raw_comps, list) else 0

    if not abs_py.is_file():
        return RepoCbomResult(
            repo=repo,
            passed=False,
            z3_status="ERROR",
            component_count=comp_cnt,
            unsat_cores=[],
            counterexample=None,
            violations=["abstract-ops/.venv/bin/python not found for PQC IPC"],
        )

    env = dict(os.environ)
    prev_pypath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{abs_src}{os.pathsep}{prev_pypath}" if prev_pypath else str(abs_src)
    )
    proc = subprocess.run(
        [str(abs_py), "-c", _ABSTRACT_IPC_SNIPPET],
        input=json.dumps(dict(cbom_doc), sort_keys=True),
        capture_output=True,
        text=True,
        check=False,
        timeout=30.0,
        env=env,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:200]
        return RepoCbomResult(
            repo=repo,
            passed=False,
            z3_status="ERROR",
            component_count=comp_cnt,
            unsat_cores=[],
            counterexample=None,
            violations=[f"abstract-ops PQC IPC failed: {detail}"],
        )

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return RepoCbomResult(
            repo=repo,
            passed=False,
            z3_status="ERROR",
            component_count=comp_cnt,
            unsat_cores=[],
            counterexample=None,
            violations=[f"Invalid JSON from abstract-ops PQC IPC: {exc}"],
        )

    status_raw = str(payload.get("status", "ERROR"))
    z3_status: Literal["SAT", "UNSAT", "ERROR"] = (
        "SAT"
        if status_raw == "SAT"
        else "UNSAT"
        if status_raw == "UNSAT"
        else "ERROR"
    )
    violations = [str(v) for v in payload.get("violations", [])]
    cores = [
        [str(lbl) for lbl in core]
        for core in payload.get("unsat_cores", [])
        if isinstance(core, list)
    ]
    counterexample = payload.get("counterexample")
    total_comps = int(payload.get("total_components", comp_cnt))
    return RepoCbomResult(
        repo=repo,
        passed=(z3_status == "SAT" and not violations),
        z3_status=z3_status,
        component_count=total_comps,
        unsat_cores=cores,
        counterexample=counterexample if isinstance(counterexample, dict) else None,
        violations=violations,
    )


def run_sbom_cbom_gate(
    projects_root: Path,
    *,
    repos: Sequence[str] | None = None,
    skip_sbom_generate: bool = False,
) -> SbomCbomGateReport:
    """Execute cluster-wide CAPA-007 SBOM and Z3 PQC CBOM verification gate.

    Args:
        projects_root: Workspace root containing cluster repositories.
        repos: Optional ordered subset of repository names; defaults to all
            repositories listed in cluster_manifest.json.
        skip_sbom_generate: When True, skips live cyclonedx-py generation and
            evaluates CBOM AST scanning + PQC verification only.

    Returns:
        SbomCbomGateReport summarizing per-repo SBOM and CBOM verdicts.
    """
    root = Path(projects_root).resolve()
    if repos is not None:
        target_repos = list(dict.fromkeys(r.strip() for r in repos if r.strip()))
    else:
        manifest_file = root / "spanskikh" / "cluster_manifest.json"
        manifest = (
            load_cluster_manifest(manifest_file, prefer_sibling=True)
            if manifest_file.is_file()
            else load_cluster_manifest()
        )
        target_repos = sorted(manifest.repos)

    sbom_results: list[RepoSbomResult] = []
    cbom_results: list[RepoCbomResult] = []
    violations: list[str] = []

    for repo in target_repos:
        if not skip_sbom_generate:
            sbom_res = scan_repo_sbom(root, repo)
            sbom_results.append(sbom_res)
            for item in sbom_res.violations:
                violations.append(f"[SBOM/{repo}] {item}")

        cbom_doc = scan_repo_crypto_cbom(root / repo, repo)
        cbom_res = verify_cbom_via_abstract_ops(
            cbom_doc, projects_root=root, repo=repo
        )
        cbom_results.append(cbom_res)
        for item in cbom_res.violations:
            violations.append(f"[CBOM/{repo}] {item}")

    passed = (
        not violations
        and all(r.passed for r in sbom_results)
        and all(r.passed for r in cbom_results)
    )
    return SbomCbomGateReport(
        passed=passed,
        repos_checked=target_repos,
        sbom_results=sbom_results,
        cbom_results=cbom_results,
        violations=violations,
    )


def render_markdown_report(report: SbomCbomGateReport) -> str:
    """Render a deterministic, host-path-free Markdown SBOM/CBOM summary.

    Args:
        report: Completed SbomCbomGateReport from run_sbom_cbom_gate.

    Returns:
        Markdown table report suitable for CI logs and compliance packs.
    """
    sbom_by_repo = {r.repo: r for r in report.sbom_results}
    cbom_by_repo = {r.repo: r for r in report.cbom_results}
    verdict = "PASSED" if report.passed else "FAILED"
    lines = [
        f"# Cluster SBOM & CBOM PQC Gate Report ({verdict})",
        "",
        "| Repository | SBOM Status | SBOM Comps | Removed `file://` | "
        "CBOM Z3 | CBOM Comps |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]
    for repo in report.repos_checked:
        s_res = sbom_by_repo.get(repo)
        c_res = cbom_by_repo.get(repo)
        s_status = (
            "SKIPPED"
            if s_res is None
            else ("PASS" if s_res.passed else "FAIL")
        )
        s_cnt = "-" if s_res is None else str(s_res.component_count)
        s_rem = "-" if s_res is None else str(s_res.removed_file_refs)
        c_status = "N/A" if c_res is None else c_res.z3_status
        c_cnt = "-" if c_res is None else str(c_res.component_count)
        lines.append(
            f"| `{repo}` | `{s_status}` | `{s_cnt}` | `{s_rem}` | "
            f"`{c_status}` | `{c_cnt}` |"
        )

    if report.violations:
        lines.extend(["", "## Violations"])
        for item in report.violations:
            sanitized = item
            for token in _HOST_PATH_TOKENS:
                sanitized = sanitized.replace(token, "<host-path>/")
            lines.append(f"- {sanitized}")

    return "\n".join(lines) + "\n"


def _format_summary(report: SbomCbomGateReport) -> str:
    return (
        f"[sbom_cbom_gate] passed={report.passed} "
        f"repos={len(report.repos_checked)} "
        f"sbom={len(report.sbom_results)} "
        f"cbom={len(report.cbom_results)} "
        f"violations={len(report.violations)}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for cluster-wide SBOM hygiene and CBOM PQC gating.

    Args:
        argv: Optional CLI arguments; defaults to sys.argv when None.

    Returns:
        Exit code 0 when all checked repositories pass, 1 otherwise.
    """
    parser = argparse.ArgumentParser(
        description="Run 7-repo CAPA-007 SBOM and Z3 PQC CBOM verification gate."
    )
    parser.add_argument(
        "--projects-root",
        type=Path,
        default=Path(__file__).resolve().parents[3],
        help="Workspace root containing cluster repositories.",
    )
    parser.add_argument(
        "--repos",
        default=None,
        help="Optional comma-separated repository subset to scan.",
    )
    parser.add_argument(
        "--skip-sbom-generate",
        action="store_true",
        help="Skip cyclonedx-py generation and run CBOM PQC checks only.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown", "summary"),
        default="json",
        help="Output format: 'json', 'markdown', or 'summary'.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    repo_list = (
        [r.strip() for r in str(args.repos).split(",") if r.strip()]
        if args.repos
        else None
    )

    report = run_sbom_cbom_gate(
        args.projects_root,
        repos=repo_list,
        skip_sbom_generate=bool(args.skip_sbom_generate),
    )
    if args.format == "markdown":
        print(render_markdown_report(report), end="")
    elif args.format == "summary":
        print(_format_summary(report))
    else:
        print(report.model_dump_json(indent=2))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
