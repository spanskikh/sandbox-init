from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from pathlib import Path
from typing import Literal

import duckdb
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from sandbox_init.manifest import (
    ClusterManifest,
    get_fallback_manifest_path,
    load_cluster_manifest,
    verify_manifest_z3,
)
from sandbox_init.sbom import sanitize_sbom_file

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]
_CLUSTER_MANIFEST = load_cluster_manifest()
ALL_CLUSTER_REPOS: tuple[str, ...] = (
    "spanskikh",
    "sandbox-init",
    "abstract-ops",
    "interview-ops",
    "hostel-ops",
    "logistics-ops",
    "telemetry-ops",
    "fin-ops",
)
if set(ALL_CLUSTER_REPOS) != set(_CLUSTER_MANIFEST.repos):
    ALL_CLUSTER_REPOS = tuple(sorted(_CLUSTER_MANIFEST.repos))
DEFAULT_REPO_VERSION_OVERRIDES: dict[str, str] = (
    _CLUSTER_MANIFEST.version_overrides("1.0.0")
)
SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".hypothesis",
        "__pycache__",
        "audits",
        "logs",
        "data",
        "build",
        "dist",
    }
)
FORBIDDEN_TRACKED_SUFFIXES: tuple[str, ...] = (
    ".duckdb",
    ".duckdb.wal",
    ".log",
    ".stdout",
    ".stderr",
    ".env",
)
CYRILLIC_CHECK_SUFFIXES: frozenset[str] = frozenset(
    {".md", ".py", ".toml", ".yml", ".yaml", ".sh"}
)

_HOME_PAT = "/" + "home/" + r"[A-Za-z0-9._-]+/"
_USERS_PAT = "/" + "Users/" + r"[A-Za-z0-9._-]+/"
_PRIV_KEY_PAT = r"-----BEGIN (?:RSA |EC |OPENSSH )?" + r"PRIVATE KEY-----"
_SK_PAT = r"\bsk-" + r"[A-Za-z0-9]{20,}\b"
_GH_PAT = r"\b(?:ghp|gho|github_pat)_" + r"[A-Za-z0-9_]{20,}\b"
_AWS_PAT = r"\bAKIA" + r"[0-9A-Z]{16}\b"

LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("HOST_HOME_PATH", re.compile(_HOME_PAT)),
    ("HOST_USERS_PATH", re.compile(_USERS_PAT)),
    ("PRIVATE_KEY_HEADER", re.compile(_PRIV_KEY_PAT)),
    ("OPENAI_SK_TOKEN", re.compile(_SK_PAT)),
    ("GITHUB_PAT_TOKEN", re.compile(_GH_PAT)),
    ("AWS_ACCESS_KEY", re.compile(_AWS_PAT)),
)
CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
BUG_ID_RE = re.compile(r"\bBUG-\d{3}\b")
CAPA_ID_RE = re.compile(r"\bCAPA-\d{3}\b")
FEAT_ID_RE = re.compile(r"\bFEAT-\d{3}\b")
CR_ID_RE = re.compile(r"\bCR-\d{3}\b")
CAPA_H3_RE = re.compile(r"^### (CAPA-\d{3}):", re.MULTILINE)
BUG_H3_RE = re.compile(r"^### (BUG-\d{3}):", re.MULTILINE)
BUG_MATRIX_ROW_RE = re.compile(r"^\|\s*\*\*(BUG-\d{3})\*\*\s*\|", re.MULTILINE)
FEAT_ROW_RE = re.compile(r"^\|\s*\*\*(FEAT-\d{3})\*\*\s*\|", re.MULTILINE)
DETAIL_STATUS_LINE_RE = re.compile(
    r"^\s*-\s*(?:\*\*)?Status:(?:\*\*)?\s*(.+)$", re.MULTILINE
)
FORBIDDEN_OPEN_STATUS_RE = re.compile(
    r"\b(?:OPEN|IN\s+PROGRESS|PENDING)\b", re.IGNORECASE
)
COMPLIANCE_CLAUSES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EU_AI_ACT_ART_9", re.compile(r"\b(?:Article|Art\.)\s*9\b", re.IGNORECASE)),
    ("EU_AI_ACT_ART_12", re.compile(r"\b(?:Article|Art\.)\s*12\b", re.IGNORECASE)),
    ("EU_AI_ACT_ART_14", re.compile(r"\b(?:Article|Art\.)\s*14\b", re.IGNORECASE)),
    ("EU_AI_ACT_ART_15", re.compile(r"\b(?:Article|Art\.)\s*15\b", re.IGNORECASE)),
    ("ISO_IEC_42001", re.compile(r"\bISO/IEC\s*42001\b", re.IGNORECASE)),
)
COMPLIANCE_DISCLAIMER_RE = re.compile(
    r"\b(?:not\s+(?:a\s+)?legal\s+(?:advice|certification)"
    r"|non-certification|engineering\s+readiness)\b",
    re.IGNORECASE,
)
COMPLIANCE_OVERCLAIM_RE = re.compile(
    r"\b(?:legally\s+certified|officially\s+certified"
    r"|certified\s+eu\s+ai\s+act\s+compliant"
    r"|guarantees?\s+legal\s+compliance)\b",
    re.IGNORECASE,
)
GOAL_MATRIX_HEADING_RE = re.compile(
    r"^#{2,3}\s+.*goal[- ]traceability",
    re.IGNORECASE | re.MULTILINE,
)
GOAL_PILLAR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "EXPLICIT_GOALS",
        re.compile(
            r"\b(?:business\s+&\s+technical\s+goals?|explicit\s+goals?"
            r"|goal[- ]traceability)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "CONSTRAINTS_NON_CLAIMS",
        re.compile(
            r"\b(?:implicit\s+constraints?|non-claims?"
            r"|constraints?\s*(?:&|and)\s*non-claims?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "SUCCESS_CRITERIA",
        re.compile(
            r"\b(?:success\s+criteria|exit\s+gates?|acceptance\s+criteria)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "RISKS_MITIGATIONS",
        re.compile(
            r"\b(?:risks?\s*(?:&|and)\s*mitigations?"
            r"|risk\s*&\s*control|mitigations?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "TESTS_METRICS",
        re.compile(
            r"\b(?:tests?\s*(?:&|and)\s*metrics?"
            r"|verification\s+pyramid|empirical\s+.*?metrics)\b",
            re.IGNORECASE,
        ),
    ),
)
DEMO_BUSINESS_HEADING_RE = re.compile(
    r"^(#{2,4})\s+.*(?:business\s*/\s*hiring\s+manager"
    r"|hiring\s+manager\s*/\s*business|demo\s+track\s+a\b).*$",
    re.IGNORECASE | re.MULTILINE,
)
DEMO_ARCHITECT_HEADING_RE = re.compile(
    r"^(#{2,4})\s+.*(?:technical\s*/\s*systems\s+architect"
    r"|systems\s+architect|technical\s+architect|demo\s+track\s+b\b).*$",
    re.IGNORECASE | re.MULTILINE,
)
INTERNAL_JARGON_ID_RE = re.compile(r"\b(?:CR|BUG|CAPA|FEAT)-\d{3}\b")
TEMPLATE_STUB_RE = re.compile(
    r"`project-name`|Initial\s+baseline\s+pending",
    re.IGNORECASE,
)
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
CHANGELOG_SEMVER_HEADER_RE = re.compile(
    r"^## \[(\d+\.\d+\.\d+)\]", re.MULTILINE
)
RELEASES_SEMVER_HEADER_RE = re.compile(
    r"^## Release `v(\d+\.\d+\.\d+)`", re.MULTILINE
)


class AuditViolationCode(StrEnum):
    """Machine-checkable violation categories for pre-release audit gates."""

    LONG_STRING_LITERAL = "LONG_STRING_LITERAL"
    HOST_PATH_OR_SECRET_LEAK = "HOST_PATH_OR_SECRET_LEAK"
    CYRILLIC_LANGUAGE_DRIFT = "CYRILLIC_LANGUAGE_DRIFT"
    VERSION_MISMATCH = "VERSION_MISMATCH"
    UNREGISTERED_DEFECT_OR_CAPA = "UNREGISTERED_DEFECT_OR_CAPA"
    CHANGELOG_RELEASES_DRIFT = "CHANGELOG_RELEASES_DRIFT"
    MISSING_PHASE_LOG = "MISSING_PHASE_LOG"
    SBOM_HYGIENE_FAILURE = "SBOM_HYGIENE_FAILURE"
    SDLC_CONFORMANCE_FAILURE = "SDLC_CONFORMANCE_FAILURE"
    COMPLIANCE_MATRIX_GAP = "COMPLIANCE_MATRIX_GAP"
    GOAL_TRACEABILITY_GAP = "GOAL_TRACEABILITY_GAP"
    MANIFEST_DRIFT = "MANIFEST_DRIFT"
    FULL_REGRESSION_GATE_FAILURE = "FULL_REGRESSION_GATE_FAILURE"


class AuditViolation(BaseModel):
    """Single deterministic violation discovered during pre-release audit."""

    model_config = ConfigDict(frozen=True)

    code: AuditViolationCode
    repo: str
    file: str
    detail: str


ExecutionTierName = Literal["tier-1", "tier-2", "tier-3"]


class ReleaseAuditReport(BaseModel):
    """Aggregated pre-release hygiene, governance, and CAPA-009 audit report."""

    model_config = ConfigDict(frozen=True)

    passed: bool
    repos_audited: list[str]
    files_scanned: int = Field(ge=0)
    execution_tier: ExecutionTierName = "tier-3"
    target_version: str | None = None
    repo_versions_checked: dict[str, str] = Field(default_factory=dict)
    checked_phase_logs: list[str] = Field(default_factory=list)
    full_regression_checked: bool = False
    major_bump_detected: list[str] = Field(default_factory=list)
    violations: list[AuditViolation] = Field(default_factory=list)


def parse_repo_version_overrides(specs: Sequence[str]) -> dict[str, str]:
    """Parse repeatable REPO=VERSION CLI overrides into a repo version map."""
    overrides: dict[str, str] = {}
    for raw in specs:
        item = raw.strip()
        if not item:
            continue
        if "=" not in item:
            msg = f"Invalid --repo-version {raw!r}; expected REPO=VERSION"
            raise ValueError(msg)
        repo_part, ver_part = item.split("=", 1)
        repo_key = repo_part.strip()
        ver_val = ver_part.strip()
        if not repo_key or not ver_val:
            msg = f"Invalid --repo-version {raw!r}; expected REPO=VERSION"
            raise ValueError(msg)
        overrides[repo_key] = ver_val
    return overrides


def resolve_expected_repo_version(
    repo_name: str,
    target_version: str | None,
    repo_versions: Mapping[str, str] | None = None,
    *,
    all_repos: bool = False,
) -> str | None:
    """Resolve cohort-aware target version for a single repository (CAPA-011)."""
    if repo_versions is not None and repo_name in repo_versions:
        return repo_versions[repo_name]
    if target_version is None:
        return None
    cohort_anchors = {
        "1.0.0",
        _CLUSTER_MANIFEST.repos["spanskikh"].version,
        _CLUSTER_MANIFEST.repos["sandbox-init"].version,
    }
    if all_repos and repo_versions is None and target_version in cohort_anchors:
        entry = _CLUSTER_MANIFEST.repos.get(repo_name)
        if entry is not None:
            return entry.version
        return DEFAULT_REPO_VERSION_OVERRIDES.get(repo_name, target_version)
    return target_version


def _resolve_repo_name(repo_dir: Path) -> str:
    if repo_dir.name in ALL_CLUSTER_REPOS:
        return repo_dir.name
    pyproject = repo_dir / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            pkg_name = data.get("project", {}).get("name")
            if isinstance(pkg_name, str) and pkg_name.strip():
                return pkg_name.strip()
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return repo_dir.name


def _list_repo_files(repo_dir: Path) -> list[Path]:
    if (repo_dir / ".git").exists() and shutil.which("git") is not None:
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        rels = [p for p in proc.stdout.split("\x00") if p]
        return [
            repo_dir / p
            for p in rels
            if (repo_dir / p).is_file() and "audits" not in Path(p).parts
        ]

    found: list[Path] = []
    for path in sorted(repo_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(repo_dir).parts
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel_parts):
            continue
        found.append(path)
    return found


def _collect_docstring_node_ids(tree: ast.AST) -> set[int]:
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node,
            (
                ast.Module,
                ast.ClassDef,
                ast.FunctionDef,
                ast.AsyncFunctionDef,
            ),
        ):
            if node.body and isinstance(node.body[0], ast.Expr):
                val = node.body[0].value
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    doc_ids.add(id(val))
    return doc_ids


def scan_python_string_literals(
    py_path: Path,
    repo_name: str,
    rel_path: str,
    *,
    max_len: int = 85,
) -> list[AuditViolation]:
    """Scan a Python module via AST for single-line string literals > max_len."""
    source = py_path.read_text(encoding="utf-8", errors="ignore")
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        return [
            AuditViolation(
                code=AuditViolationCode.LONG_STRING_LITERAL,
                repo=repo_name,
                file=rel_path,
                detail=f"Python SyntaxError during AST scan: {exc}",
            )
        ]

    doc_ids = _collect_docstring_node_ids(tree)
    violations: list[AuditViolation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in doc_ids:
            continue
        start_line = getattr(node, "lineno", 0)
        end_line = getattr(node, "end_lineno", start_line)
        if start_line != end_line:
            continue
        text = node.value
        if "http://" in text or "https://" in text:
            continue
        if len(text) > max_len:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.LONG_STRING_LITERAL,
                    repo=repo_name,
                    file=rel_path,
                    detail=(f"Line {start_line}: string literal length {len(text)} > {max_len}"),
                )
            )
    return violations


def scan_repo_hygiene(
    repo_dir: Path,
    repo_name: str,
    *,
    max_string_len: int = 85,
) -> tuple[int, list[AuditViolation]]:
    """Audit tracked files in a repository for leaks, Cyrillic, and >85 strings."""
    tracked = _list_repo_files(repo_dir)
    violations: list[AuditViolation] = []

    for path in tracked:
        rel = path.relative_to(repo_dir).as_posix()
        if rel.endswith(FORBIDDEN_TRACKED_SUFFIXES) or rel == ".env":
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.HOST_PATH_OR_SECRET_LEAK,
                    repo=repo_name,
                    file=rel,
                    detail=f"Forbidden tracked runtime artifact: {rel}",
                )
            )
            continue

        text = path.read_text(encoding="utf-8", errors="ignore")
        for label, pattern in LEAK_PATTERNS:
            if pattern.search(text):
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.HOST_PATH_OR_SECRET_LEAK,
                        repo=repo_name,
                        file=rel,
                        detail=f"Detected {label} in tracked file",
                    )
                )

        if path.suffix in CYRILLIC_CHECK_SUFFIXES and CYRILLIC_RE.search(text):
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.CYRILLIC_LANGUAGE_DRIFT,
                    repo=repo_name,
                    file=rel,
                    detail="Cyrillic character detected in tracked document",
                )
            )

        if path.suffix == ".py" and not rel.startswith("docs/dev-log/"):
            violations.extend(
                scan_python_string_literals(
                    path,
                    repo_name,
                    rel,
                    max_len=max_string_len,
                )
            )

    return len(tracked), violations


def check_version_parity(
    repo_dir: Path,
    repo_name: str,
    target_version: str,
) -> list[AuditViolation]:
    """Verify [project].version in pyproject.toml matches target_version (CAPA-011)."""
    pyproject = repo_dir / "pyproject.toml"
    if not pyproject.is_file():
        return [
            AuditViolation(
                code=AuditViolationCode.VERSION_MISMATCH,
                repo=repo_name,
                file="pyproject.toml",
                detail="Missing pyproject.toml",
            )
        ]
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    actual = str(data.get("project", {}).get("version", ""))
    if actual != target_version:
        return [
            AuditViolation(
                code=AuditViolationCode.VERSION_MISMATCH,
                repo=repo_name,
                file="pyproject.toml",
                detail=(f"Package version {actual!r} != target {target_version!r}"),
            )
        ]
    return []


def check_governance_sync(
    projects_root: Path,
    repo_dirs: Sequence[Path],
) -> list[AuditViolation]:
    """Enforce CAPA-010/012 BACKLOG.md and RELEASES.md <-> CHANGELOG sync."""
    spanskikh_dir = projects_root / "spanskikh"
    capa_doc = spanskikh_dir / "docs" / "BACKLOG.md"
    releases_doc = spanskikh_dir / "RELEASES.md"
    if not capa_doc.is_file() or not releases_doc.is_file():
        return []

    capa_text = capa_doc.read_text(encoding="utf-8")
    releases_text = releases_doc.read_text(encoding="utf-8")

    defined_bugs = set(BUG_ID_RE.findall(capa_text))
    defined_capas = set(CAPA_ID_RE.findall(capa_text))
    defined_feats = set(FEAT_ID_RE.findall(capa_text))
    registered_crs = set(CR_ID_RE.findall(releases_text))

    violations: list[AuditViolation] = []

    for bug_id in sorted(defined_bugs):
        if capa_text.count(bug_id) < 2:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.UNREGISTERED_DEFECT_OR_CAPA,
                    repo="spanskikh",
                    file="docs/BACKLOG.md",
                    detail=(f"{bug_id} must appear in both Summary Matrix and Detailed Records"),
                )
            )

    sources: list[tuple[str, str, str]] = [("spanskikh", "RELEASES.md", releases_text)]
    for rdir in repo_dirs:
        clog = rdir / "CHANGELOG.md"
        if clog.is_file():
            sources.append(
                (_resolve_repo_name(rdir), "CHANGELOG.md", clog.read_text(encoding="utf-8"))
            )

    for repo_name, rel_file, content in sources:
        for bug_id in sorted(set(BUG_ID_RE.findall(content))):
            if bug_id not in defined_bugs:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.UNREGISTERED_DEFECT_OR_CAPA,
                        repo=repo_name,
                        file=rel_file,
                        detail=(
                            f"{bug_id} referenced in {rel_file} is missing "
                            "from docs/BACKLOG.md"
                        ),
                    )
                )
        for capa_id in sorted(set(CAPA_ID_RE.findall(content))):
            if capa_id not in defined_capas:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.UNREGISTERED_DEFECT_OR_CAPA,
                        repo=repo_name,
                        file=rel_file,
                        detail=(
                            f"{capa_id} referenced in {rel_file} is missing "
                            "from docs/BACKLOG.md"
                        ),
                    )
                )
        for feat_id in sorted(set(FEAT_ID_RE.findall(content))):
            if feat_id not in defined_feats:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.UNREGISTERED_DEFECT_OR_CAPA,
                        repo=repo_name,
                        file=rel_file,
                        detail=(
                            f"{feat_id} referenced in {rel_file} is missing "
                            "from docs/BACKLOG.md"
                        ),
                    )
                )
        if rel_file == "CHANGELOG.md":
            for cr_id in sorted(set(CR_ID_RE.findall(content))):
                if cr_id != "CR-000" and cr_id not in registered_crs:
                    violations.append(
                        AuditViolation(
                            code=AuditViolationCode.CHANGELOG_RELEASES_DRIFT,
                            repo=repo_name,
                            file=rel_file,
                            detail=(
                                f"{cr_id} in {repo_name}/CHANGELOG.md is not "
                                "registered in spanskikh/RELEASES.md"
                            ),
                        )
                    )

    return violations


def _resolve_phase_log_candidates(
    projects_root: Path,
    repo_dirs: Sequence[Path],
    log_name: str,
) -> list[Path]:
    direct = Path(log_name)
    candidates: list[Path] = [
        direct,
        projects_root / "logs" / log_name,
        projects_root / "spanskikh" / "logs" / log_name,
    ]
    for rdir in repo_dirs:
        candidates.append(rdir / "logs" / log_name)
    return candidates


def check_phase_logs(
    projects_root: Path,
    repo_dirs: Sequence[Path],
    phase_specs: Sequence[str],
) -> tuple[list[str], list[AuditViolation]]:
    """Verify CAPA-009 non-empty logs/vX.Y.Z-crNNN-{plan,edit}.log files exist."""
    checked: list[str] = []
    violations: list[AuditViolation] = []

    for spec in phase_specs:
        clean = spec.strip()
        if not clean:
            continue
        expected_names = (
            [clean] if clean.endswith(".log") else [f"{clean}-plan.log", f"{clean}-edit.log"]
        )
        for name in expected_names:
            checked.append(name)
            candidates = _resolve_phase_log_candidates(projects_root, repo_dirs, name)
            valid = [c for c in candidates if c.is_file() and c.stat().st_size > 0]
            if not valid:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.MISSING_PHASE_LOG,
                        repo="cluster",
                        file=f"logs/{name}",
                        detail=(f"Missing or empty CAPA-009 phase log: {name}"),
                    )
                )
    return checked, violations


def _check_contiguous_ids(
    prefix: str,
    raw_ids: list[str],
) -> list[AuditViolation]:
    violations: list[AuditViolation] = []
    if len(raw_ids) != len(set(raw_ids)):
        violations.append(
            AuditViolation(
                code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                repo="spanskikh",
                file="docs/BACKLOG.md",
                detail=f"Duplicate {prefix}-NNN entries detected",
            )
        )
    found = set(raw_ids)
    if not found:
        violations.append(
            AuditViolation(
                code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                repo="spanskikh",
                file="docs/BACKLOG.md",
                detail=f"No {prefix}-NNN entries found in registry",
            )
        )
        return violations
    nums = sorted(int(item.split("-")[1]) for item in found)
    expected = {f"{prefix}-{idx:03d}" for idx in range(1, nums[-1] + 1)}
    missing = sorted(expected - found)
    if missing:
        violations.append(
            AuditViolation(
                code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                repo="spanskikh",
                file="docs/BACKLOG.md",
                detail=f"Non-contiguous {prefix} IDs; missing {missing}",
            )
        )
    return violations


def _extract_md_section(md_text: str, heading: str) -> str:
    pattern = re.compile(
        rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(md_text)
    return match.group(1) if match else ""


def check_sdlc_conformance(
    projects_root: Path,
    repo_dirs: Sequence[Path],
    *,
    require_symlinks: bool = False,
) -> list[AuditViolation]:
    """Verify frozen v1.0.0 SDLC invariants (CR-032 / CAPA-008..016)."""
    violations: list[AuditViolation] = []
    spanskikh_dir = projects_root / "spanskikh"

    if require_symlinks:
        expected_target = (spanskikh_dir / "GEMINI.md").resolve()
        for link_name in ("GEMINI.md", "AGENTS.md"):
            link_path = projects_root / link_name
            if not link_path.is_symlink():
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                        repo="cluster",
                        file=link_name,
                        detail=f"Missing required workspace symlink: {link_name}",
                    )
                )
                continue
            try:
                resolved = link_path.resolve(strict=True)
            except OSError:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                        repo="cluster",
                        file=link_name,
                        detail=f"Broken workspace symlink target: {link_name}",
                    )
                )
                continue
            if resolved != expected_target:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                        repo="cluster",
                        file=link_name,
                        detail=f"Symlink {link_name} does not target spanskikh/GEMINI.md",
                    )
                )

    for rdir in repo_dirs:
        rname = _resolve_repo_name(rdir)
        pyproject_path = rdir / "pyproject.toml"
        if not pyproject_path.is_file():
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                    repo=rname,
                    file="pyproject.toml",
                    detail="Missing PEP 517 pyproject.toml",
                )
            )
        else:
            parsed = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            bs = parsed.get("build-system")
            if not isinstance(bs, dict) or not bs.get("build-backend"):
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                        repo=rname,
                        file="pyproject.toml",
                        detail="Missing PEP 517 [build-system] build-backend",
                    )
                )

        ci_workflow = rdir / ".github" / "workflows" / "ci.yml"
        if not ci_workflow.is_file():
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                    repo=rname,
                    file=".github/workflows/ci.yml",
                    detail="Missing active GitHub Actions workflow ci.yml",
                )
            )

    if not spanskikh_dir.is_dir():
        return violations

    for req_rel in (
        "DEVPROCESS.md",
        "GEMINI.md",
        "docs/PRODUCT_GUIDE.md",
        "docs/BACKLOG.md",
        "docs/releases/v0.10.2-retrospective.md",
        "docs/releases/v1.0.0-refine.md",
        "scripts/create-audit-bundle.sh",
        "scripts/run_isolated_audit.sh",
        "scripts/run_logged.sh",
    ):
        if not (spanskikh_dir / req_rel).is_file():
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                    repo="spanskikh",
                    file=req_rel,
                    detail=f"Missing required SDLC governance file: {req_rel}",
                )
            )

    devp_path = spanskikh_dir / "DEVPROCESS.md"
    if devp_path.is_file():
        devp_text = devp_path.read_text(encoding="utf-8")
        for tok in ("v1.0.0", "CAPA-014", "CAPA-015", "CAPA-016", "COMPLIANCE_PACK.md"):
            if tok not in devp_text:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                        repo="spanskikh",
                        file="DEVPROCESS.md",
                        detail=f"DEVPROCESS.md missing frozen SDLC token: {tok}",
                    )
                )
        if not re.search(r"\bfrozen\b", devp_text, re.IGNORECASE):
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                    repo="spanskikh",
                    file="DEVPROCESS.md",
                    detail="DEVPROCESS.md missing frozen baseline marker",
                )
            )

    capa_path = spanskikh_dir / "docs" / "BACKLOG.md"
    if capa_path.is_file():
        capa_text = capa_path.read_text(encoding="utf-8")
        violations.extend(_check_contiguous_ids("CAPA", CAPA_H3_RE.findall(capa_text)))
        violations.extend(_check_contiguous_ids("BUG", BUG_H3_RE.findall(capa_text)))
        violations.extend(_check_contiguous_ids("FEAT", FEAT_ROW_RE.findall(capa_text)))

        matrix_sec = _extract_md_section(capa_text, "Summary Matrix")
        for line in matrix_sec.splitlines():
            if not BUG_MATRIX_ROW_RE.match(line):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 4:
                status_clean = re.sub(r"[*`]", "", cells[3]).strip()
                if FORBIDDEN_OPEN_STATUS_RE.search(status_clean):
                    violations.append(
                        AuditViolation(
                            code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                            repo="spanskikh",
                            file="docs/BACKLOG.md",
                            detail=f"Open bug status in matrix: {status_clean}",
                        )
                    )

        details_sec = _extract_md_section(capa_text, "Detailed Records")
        for raw_status in DETAIL_STATUS_LINE_RE.findall(details_sec):
            clean = re.sub(r"[*`]", "", raw_status).strip()
            if FORBIDDEN_OPEN_STATUS_RE.search(clean):
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.SDLC_CONFORMANCE_FAILURE,
                        repo="spanskikh",
                        file="docs/BACKLOG.md",
                        detail=f"Open defect status in records: {clean}",
                    )
                )

    return violations


def check_compliance_pack_doc(projects_root: Path) -> list[AuditViolation]:
    """Verify spanskikh/docs/COMPLIANCE_PACK.md covers required clauses (CR-033)."""
    spanskikh_dir = projects_root / "spanskikh"
    if not spanskikh_dir.is_dir():
        return []
    comp_path = spanskikh_dir / "docs" / "COMPLIANCE_PACK.md"
    if not comp_path.is_file():
        return [
            AuditViolation(
                code=AuditViolationCode.COMPLIANCE_MATRIX_GAP,
                repo="spanskikh",
                file="docs/COMPLIANCE_PACK.md",
                detail="Missing regulatory dossier docs/COMPLIANCE_PACK.md",
            )
        ]

    text = comp_path.read_text(encoding="utf-8")
    violations: list[AuditViolation] = []
    for clause_id, pat in COMPLIANCE_CLAUSES:
        if not pat.search(text):
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.COMPLIANCE_MATRIX_GAP,
                    repo="spanskikh",
                    file="docs/COMPLIANCE_PACK.md",
                    detail=f"Missing required regulatory clause: {clause_id}",
                )
            )
    if not COMPLIANCE_DISCLAIMER_RE.search(text):
        violations.append(
            AuditViolation(
                code=AuditViolationCode.COMPLIANCE_MATRIX_GAP,
                repo="spanskikh",
                file="docs/COMPLIANCE_PACK.md",
                detail="Missing non-certification engineering readiness disclaimer",
            )
        )
    if COMPLIANCE_OVERCLAIM_RE.search(text):
        violations.append(
            AuditViolation(
                code=AuditViolationCode.COMPLIANCE_MATRIX_GAP,
                repo="spanskikh",
                file="docs/COMPLIANCE_PACK.md",
                detail="Legal certification overclaim detected in COMPLIANCE_PACK.md",
            )
        )
    if not re.search(r"\bSDLC\b", text) or not re.search(
        r"\boperator\b", text, re.IGNORECASE
    ):
        violations.append(
            AuditViolation(
                code=AuditViolationCode.COMPLIANCE_MATRIX_GAP,
                repo="spanskikh",
                file="docs/COMPLIANCE_PACK.md",
                detail="Missing explicit SDLC vs runtime operator boundary",
            )
        )
    return violations


def _extract_heading_subsection(
    md_text: str, heading_re: re.Pattern[str]
) -> str | None:
    match = heading_re.search(md_text)
    if match is None:
        return None
    level = len(match.group(1))
    rest = md_text[match.end() :]
    next_hdr = re.search(rf"^#{{1,{level}}}\s+", rest, re.MULTILINE)
    return rest[: next_hdr.start()] if next_hdr else rest


def check_goal_traceability(repo_dirs: Sequence[Path]) -> list[AuditViolation]:
    """Verify CAPA-018 7-pillar goal traceability and dual-audience demos."""
    violations: list[AuditViolation] = []
    for rdir in repo_dirs:
        rname = _resolve_repo_name(rdir)
        is_hub = rname == "spanskikh" or (rdir / "DEVPROCESS.md").is_file()
        readme_path = rdir / "README.md"
        if not readme_path.is_file():
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                    repo=rname,
                    file="README.md",
                    detail="Missing README.md for CAPA-018 goal traceability",
                )
            )
            continue

        readme_text = readme_path.read_text(encoding="utf-8")
        if TEMPLATE_STUB_RE.search(readme_text):
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                    repo=rname,
                    file="README.md",
                    detail="Stale template placeholder detected in README.md",
                )
            )
        if not GOAL_MATRIX_HEADING_RE.search(readme_text):
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                    repo=rname,
                    file="README.md",
                    detail="README.md missing Goal-Traceability section",
                )
            )
        for pillar_id, pat in GOAL_PILLAR_PATTERNS:
            if not pat.search(readme_text):
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                        repo=rname,
                        file="README.md",
                        detail=f"README.md missing pillar: {pillar_id}",
                    )
                )

        biz_body = _extract_heading_subsection(
            readme_text, DEMO_BUSINESS_HEADING_RE
        )
        if biz_body is None:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                    repo=rname,
                    file="README.md",
                    detail="Missing Business / Hiring Manager demo track",
                )
            )
        else:
            if len(biz_body.strip()) < 80:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                        repo=rname,
                        file="README.md",
                        detail="Business / Hiring Manager demo track too brief",
                    )
                )
            jargon = sorted(set(INTERNAL_JARGON_ID_RE.findall(biz_body)))
            if jargon:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                        repo=rname,
                        file="README.md",
                        detail=f"Internal jargon {jargon} in Business demo",
                    )
                )

        arch_body = _extract_heading_subsection(
            readme_text, DEMO_ARCHITECT_HEADING_RE
        )
        if arch_body is None:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                    repo=rname,
                    file="README.md",
                    detail="Missing Technical / Systems Architect demo track",
                )
            )
        elif "```" not in arch_body:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                    repo=rname,
                    file="README.md",
                    detail="Technical Architect demo missing command block",
                )
            )

        if is_hub:
            devp = rdir / "DEVPROCESS.md"
            if devp.is_file():
                devp_text = devp.read_text(encoding="utf-8")
                for tok in ("CAPA-018", "FEAT-012"):
                    if tok not in devp_text:
                        violations.append(
                            AuditViolation(
                                code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                                repo=rname,
                                file="DEVPROCESS.md",
                                detail=f"DEVPROCESS.md missing token: {tok}",
                            )
                        )
            continue

        profile_path = rdir / "docs" / "ENGINEERING_PROFILE.md"
        if not profile_path.is_file():
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                    repo=rname,
                    file="docs/ENGINEERING_PROFILE.md",
                    detail="Missing docs/ENGINEERING_PROFILE.md",
                )
            )
            continue

        profile_text = profile_path.read_text(encoding="utf-8")
        if TEMPLATE_STUB_RE.search(profile_text):
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                    repo=rname,
                    file="docs/ENGINEERING_PROFILE.md",
                    detail="Stale template placeholder in ENGINEERING_PROFILE",
                )
            )
        for pillar_id, pat in GOAL_PILLAR_PATTERNS:
            if not pat.search(profile_text):
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.GOAL_TRACEABILITY_GAP,
                        repo=rname,
                        file="docs/ENGINEERING_PROFILE.md",
                        detail=f"ENGINEERING_PROFILE missing: {pillar_id}",
                    )
                )
    return violations


def _parse_semver(version_str: str) -> tuple[int, int, int] | None:
    """Parse strict X.Y.Z SemVer string into an integer triple."""
    match = SEMVER_RE.match(version_str.strip())
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _extract_init_dunder_version(
    repo_dir: Path, repo_name: str
) -> tuple[str, str] | None:
    """Extract static __version__ string from src/<pkg>/__init__.py via AST."""
    pkg_name = repo_name.replace("-", "_")
    rel_path = f"src/{pkg_name}/__init__.py"
    init_file = repo_dir / rel_path
    if not init_file.is_file():
        return None
    try:
        tree = ast.parse(
            init_file.read_text(encoding="utf-8"), filename=rel_path
        )
    except (SyntaxError, OSError):
        return None
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "__version__"
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                ):
                    return rel_path, stmt.value.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "__version__"
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            return rel_path, stmt.value.value
    return None


def _extract_changelog_top_semver(repo_dir: Path) -> str | None:
    """Extract first SemVer ## [X.Y.Z] header from repo CHANGELOG.md."""
    changelog_path = repo_dir / "CHANGELOG.md"
    if not changelog_path.is_file():
        return None
    text = changelog_path.read_text(encoding="utf-8")
    match = CHANGELOG_SEMVER_HEADER_RE.search(text)
    return match.group(1) if match is not None else None


def _latest_git_semver_tag(
    repo_dir: Path,
) -> tuple[str, tuple[int, int, int]] | None:
    """Return highest SemVer vX.Y.Z Git tag for repo_dir, or None."""
    if not (repo_dir / ".git").exists() or shutil.which("git") is None:
        return None
    proc = subprocess.run(
        ["git", "tag", "--list", "v*", "--sort=-v:refname"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    for raw in proc.stdout.splitlines():
        cand = raw.strip().lstrip("v")
        parsed = _parse_semver(cand)
        if parsed is not None:
            return cand, parsed
    return None


def _latest_releases_md_semver(
    projects_root: Path,
) -> tuple[str, tuple[int, int, int]] | None:
    """Return top SemVer header from spanskikh/RELEASES.md, or None."""
    rel_file = projects_root / "spanskikh" / "RELEASES.md"
    if not rel_file.is_file():
        return None
    text = rel_file.read_text(encoding="utf-8")
    match = RELEASES_SEMVER_HEADER_RE.search(text)
    if match is None:
        return None
    parsed = _parse_semver(match.group(1))
    if parsed is None:
        return None
    return match.group(1), parsed


def _connect_telemetry_readonly(
    db_path: Path,
    *,
    max_attempts: int = 8,
    base_delay_s: float = 0.02,
) -> duckdb.DuckDBPyConnection:
    """Open DuckDB telemetry database strictly read-only with lock retry."""
    for attempt in range(max_attempts):
        try:
            return duckdb.connect(str(db_path), read_only=True)
        except duckdb.IOException:
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(base_delay_s * (attempt + 1))
    msg = f"Failed to open DuckDB telemetry DB: {db_path.name}"
    raise duckdb.IOException(msg)


def detect_major_version_bumps(
    projects_root: Path,
    manifest: ClusterManifest,
    *,
    target_version: str | None = None,
    repo_versions: Mapping[str, str] | None = None,
) -> list[str]:
    """Detect pending major bumps comparing manifest vs Git tags / RELEASES.

    Args:
        projects_root: Workspace root containing cluster repositories.
        manifest: Validated ClusterManifest SSoT.
        target_version: Optional explicit CLI target version.
        repo_versions: Optional explicit per-repo version overrides.

    Returns:
        Sorted list of 'repo:prev->target' descriptors for pending major bumps.
    """
    bumps: list[str] = []
    rel_top = _latest_releases_md_semver(projects_root)

    for rname in sorted(manifest.repos):
        target_str = (
            repo_versions[rname]
            if repo_versions is not None and rname in repo_versions
            else manifest.repos[rname].version
        )
        target_sv = _parse_semver(target_str)
        if target_sv is None:
            continue

        repo_dir = projects_root / rname
        git_hit = _latest_git_semver_tag(repo_dir)
        if git_hit is not None:
            prev_str, prev_sv = git_hit
            if target_sv[0] > prev_sv[0]:
                bumps.append(f"{rname}:{prev_str}->{target_str}")
        elif rname == "spanskikh" and rel_top is not None:
            # NOTE: Fallback to RELEASES.md for hub when .git is absent.
            prev_str, prev_sv = rel_top
            if target_sv[0] > prev_sv[0]:
                bumps.append(f"{rname}:{prev_str}->{target_str}")

    if target_version is not None and rel_top is not None:
        t_sv = _parse_semver(target_version)
        prev_str, prev_sv = rel_top
        if t_sv is not None and t_sv[0] > prev_sv[0]:
            bumps.append(f"cluster:{prev_str}->{target_version}")

    return sorted(set(bumps))


def check_full_regression_gate(
    projects_root: Path,
    manifest: ClusterManifest,
    *,
    telemetry_db: Path | None = None,
    tier: ExecutionTierName = "tier-3",
) -> list[AuditViolation]:
    """Enforce CAPA-024 100% tier-3 DuckDB regression across all manifest repos.

    Args:
        projects_root: Workspace root containing cluster repositories.
        manifest: Validated ClusterManifest declaring repo test floors.
        telemetry_db: Optional explicit path to test_telemetry.duckdb.
        tier: Execution tier passed to release_audit (must be 'tier-3').

    Returns:
        List of FULL_REGRESSION_GATE_FAILURE violations (empty when green).
    """
    violations: list[AuditViolation] = []
    if tier != "tier-3":
        violations.append(
            AuditViolation(
                code=AuditViolationCode.FULL_REGRESSION_GATE_FAILURE,
                repo="cluster",
                file="test_telemetry.duckdb",
                detail=(
                    f"Full-regression gate requires tier-3 (got {tier!r})"
                ),
            )
        )

    if telemetry_db is not None:
        db_path = Path(telemetry_db).expanduser()
    else:
        env_raw = (
            os.environ.get("TEST_TELEMETRY_DB", "").strip()
            or os.environ.get("TEST_TELEMETRY_DB_PATH", "").strip()
        )
        db_path = (
            Path(env_raw).expanduser()
            if env_raw
            else projects_root / "tmp" / "test_telemetry.duckdb"
        )

    if not db_path.is_file():
        violations.append(
            AuditViolation(
                code=AuditViolationCode.FULL_REGRESSION_GATE_FAILURE,
                repo="cluster",
                file=db_path.name,
                detail=f"Missing DuckDB telemetry database: {db_path.name}",
            )
        )
        return violations

    try:
        conn = _connect_telemetry_readonly(db_path)
    except duckdb.Error as exc:
        violations.append(
            AuditViolation(
                code=AuditViolationCode.FULL_REGRESSION_GATE_FAILURE,
                repo="cluster",
                file=db_path.name,
                detail=f"Unable to read telemetry DB: {type(exc).__name__}",
            )
        )
        return violations

    try:
        # INVARIANT: Pick latest run overall per repo so dynamic cannot mask t3.
        rows = conn.execute(
            """
            SELECT repo, run_id, git_sha, tier,
                   test_count, failed_count, total_duration_ms
            FROM (
                SELECT
                    repo, run_id, git_sha, tier,
                    test_count, failed_count, total_duration_ms,
                    ROW_NUMBER() OVER (
                        PARTITION BY repo
                        ORDER BY recorded_at DESC, run_id DESC
                    ) AS rn
                FROM test_runs
            )
            WHERE rn = 1
            ORDER BY repo ASC
            """
        ).fetchall()
    except duckdb.Error as exc:
        violations.append(
            AuditViolation(
                code=AuditViolationCode.FULL_REGRESSION_GATE_FAILURE,
                repo="cluster",
                file=db_path.name,
                detail=f"Telemetry SQL query failed: {type(exc).__name__}",
            )
        )
        return violations
    finally:
        conn.close()

    latest_by_repo = {
        str(r[0]): (
            str(r[1]),
            str(r[2]),
            str(r[3]),
            int(r[4]),
            int(r[5]),
            int(r[6]),
        )
        for r in rows
    }

    total_tier3_tests = 0
    for rname in sorted(manifest.repos):
        floor = manifest.repos[rname].offline_test_count
        hit = latest_by_repo.get(rname)
        if hit is None:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.FULL_REGRESSION_GATE_FAILURE,
                    repo=rname,
                    file=db_path.name,
                    detail=f"No test_runs telemetry recorded for {rname}",
                )
            )
            continue
        run_id, _sha, run_tier, test_cnt, fail_cnt, _dur = hit
        if run_tier != "tier-3":
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.FULL_REGRESSION_GATE_FAILURE,
                    repo=rname,
                    file=db_path.name,
                    detail=(
                        f"Latest run {run_id} tier={run_tier!r}; "
                        "requires 'tier-3'"
                    ),
                )
            )
        if fail_cnt > 0:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.FULL_REGRESSION_GATE_FAILURE,
                    repo=rname,
                    file=db_path.name,
                    detail=(
                        f"Latest run {run_id} failed_count={fail_cnt} > 0"
                    ),
                )
            )
        if test_cnt < floor:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.FULL_REGRESSION_GATE_FAILURE,
                    repo=rname,
                    file=db_path.name,
                    detail=(
                        f"Latest run {run_id} test_count={test_cnt} "
                        f"< floor {floor}"
                    ),
                )
            )
        if run_tier == "tier-3" and fail_cnt == 0:
            total_tier3_tests += test_cnt

    if total_tier3_tests < manifest.total_offline_tests:
        violations.append(
            AuditViolation(
                code=AuditViolationCode.FULL_REGRESSION_GATE_FAILURE,
                repo="cluster",
                file=db_path.name,
                detail=(
                    f"Green tier-3 total {total_tier3_tests} < "
                    f"manifest baseline {manifest.total_offline_tests}"
                ),
            )
        )
    return violations


def _collect_repo_offline_pytest_count(repo_dir: Path, repo_name: str) -> int | None:
    """Return offline pytest collected item count for repo_dir, or None on failure."""
    venv_py = repo_dir / ".venv" / "bin" / "python"
    py_bin = str(venv_py) if venv_py.is_file() else sys.executable
    cmd = [py_bin, "-m", "pytest", "--collect-only", "-q"]
    if repo_name != "spanskikh":
        cmd.extend(["-m", "not integration"])
    proc = subprocess.run(
        cmd,
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    match = re.search(r"(\d+)(?:/\d+)?\s+tests?\s+collected", proc.stdout)
    if match is None:
        return None
    return int(match.group(1))


def check_cluster_manifest(
    projects_root: Path,
    *,
    repo_root: Path | None = None,
) -> list[AuditViolation]:
    """Verify cluster_manifest.json schema, Z3 proof, fallback, versions, pytest."""
    violations: list[AuditViolation] = []
    manifest_file = projects_root / "spanskikh" / "cluster_manifest.json"
    if not manifest_file.is_file():
        return [
            AuditViolation(
                code=AuditViolationCode.MANIFEST_DRIFT,
                repo="spanskikh",
                file="cluster_manifest.json",
                detail="Missing canonical spanskikh/cluster_manifest.json",
            )
        ]

    try:
        raw_canonical = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest = ClusterManifest.model_validate(raw_canonical)
    except (json.JSONDecodeError, ValidationError, ValueError) as exc:
        return [
            AuditViolation(
                code=AuditViolationCode.MANIFEST_DRIFT,
                repo="spanskikh",
                file="cluster_manifest.json",
                detail=f"Invalid cluster_manifest.json schema: {exc}",
            )
        ]

    z3_verdict = verify_manifest_z3(manifest)
    if not z3_verdict.passed:
        for reason in z3_verdict.violations:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.MANIFEST_DRIFT,
                    repo="spanskikh",
                    file="cluster_manifest.json",
                    detail=f"Z3 invariant failed: {reason}",
                )
            )

    fallback_file = (
        repo_root / "src" / "sandbox_init" / "_fallback_manifest.json"
        if repo_root is not None
        else get_fallback_manifest_path()
    )
    if not fallback_file.is_file():
        violations.append(
            AuditViolation(
                code=AuditViolationCode.MANIFEST_DRIFT,
                repo="sandbox-init",
                file="src/sandbox_init/_fallback_manifest.json",
                detail="Missing packaged _fallback_manifest.json",
            )
        )
    else:
        try:
            raw_fallback = json.loads(fallback_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.MANIFEST_DRIFT,
                    repo="sandbox-init",
                    file="src/sandbox_init/_fallback_manifest.json",
                    detail=f"Invalid fallback manifest JSON: {exc}",
                )
            )
        else:
            if raw_fallback != raw_canonical:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.MANIFEST_DRIFT,
                        repo="sandbox-init",
                        file="src/sandbox_init/_fallback_manifest.json",
                        detail="Fallback manifest differs from canonical manifest",
                    )
                )

    pytest_targets: list[tuple[str, Path, int]] = []
    for rname in sorted(manifest.repos):
        entry = manifest.repos[rname]
        rdir = projects_root / rname
        if not rdir.is_dir():
            continue
        pyproj = rdir / "pyproject.toml"
        if pyproj.is_file():
            meta = tomllib.loads(pyproj.read_text(encoding="utf-8"))
            actual_ver = str(meta.get("project", {}).get("version", ""))
            if actual_ver != entry.version:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.MANIFEST_DRIFT,
                        repo=rname,
                        file="pyproject.toml",
                        detail=(
                            f"Version {actual_ver!r} != manifest {entry.version!r}"
                        ),
                    )
                )
        dunder_hit = _extract_init_dunder_version(rdir, rname)
        if dunder_hit is not None:
            init_rel, init_ver = dunder_hit
            if init_ver != entry.version:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.MANIFEST_DRIFT,
                        repo=rname,
                        file=init_rel,
                        detail=(
                            f"__version__ {init_ver!r} != "
                            f"manifest {entry.version!r}"
                        ),
                    )
                )
        changelog_path = rdir / "CHANGELOG.md"
        if changelog_path.is_file():
            top_ver = _extract_changelog_top_semver(rdir)
            if top_ver is None:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.MANIFEST_DRIFT,
                        repo=rname,
                        file="CHANGELOG.md",
                        detail="CHANGELOG.md missing SemVer release header",
                    )
                )
            elif top_ver != entry.version:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.MANIFEST_DRIFT,
                        repo=rname,
                        file="CHANGELOG.md",
                        detail=(
                            f"CHANGELOG.md top {top_ver!r} != "
                            f"manifest {entry.version!r}"
                        ),
                    )
                )
        if (rdir / "tests").is_dir():
            pytest_targets.append((rname, rdir, entry.offline_test_count))

    if pytest_targets:
        workers = min(len(pytest_targets), 8)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            collected_counts = list(
                pool.map(
                    lambda item: _collect_repo_offline_pytest_count(item[1], item[0]),
                    pytest_targets,
                )
            )
        for (rname, _rdir, expected_cnt), collected in zip(
            pytest_targets, collected_counts, strict=True
        ):
            if collected is None:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.MANIFEST_DRIFT,
                        repo=rname,
                        file="tests",
                        detail="Pytest collection failed during manifest check",
                    )
                )
            elif collected < expected_cnt:
                violations.append(
                    AuditViolation(
                        code=AuditViolationCode.MANIFEST_DRIFT,
                        repo=rname,
                        file="tests",
                        detail=(
                            f"Pytest collected {collected} < "
                            f"manifest baseline {expected_cnt}"
                        ),
                    )
                )

    return violations


def run_release_audit(
    *,
    projects_root: Path | None = None,
    repo_root: Path | None = None,
    all_repos: bool = False,
    target_version: str | None = None,
    repo_versions: Mapping[str, str] | None = None,
    check_phase_log_specs: Sequence[str] = (),
    sbom_paths: Sequence[Path] = (),
    max_string_len: int = 85,
    check_sdlc: bool = False,
    require_symlinks: bool = False,
    check_compliance_doc: bool = False,
    check_goals: bool = False,
    check_manifest: bool = False,
    tier: ExecutionTierName = "tier-3",
    require_full_regression: bool = False,
    telemetry_db: Path | None = None,
) -> ReleaseAuditReport:
    """Execute pre-release hygiene, CAPA-007..025, SDLC, and goal audits."""
    base_repo = (DEFAULT_REPO_ROOT if repo_root is None else repo_root).resolve()
    resolved_projects = (base_repo.parent if projects_root is None else projects_root).resolve()

    repo_dirs: list[Path] = []
    if all_repos:
        for name in ALL_CLUSTER_REPOS:
            candidate = resolved_projects / name
            if candidate.is_dir():
                repo_dirs.append(candidate)
        if not repo_dirs and base_repo.is_dir():
            repo_dirs.append(base_repo)
    else:
        repo_dirs.append(base_repo)

    total_files = 0
    violations: list[AuditViolation] = []
    audited_names: list[str] = []
    checked_versions: dict[str, str] = {}

    for rdir in repo_dirs:
        rname = _resolve_repo_name(rdir)
        audited_names.append(rname)
        count, repo_v = scan_repo_hygiene(
            rdir,
            rname,
            max_string_len=max_string_len,
        )
        total_files += count
        violations.extend(repo_v)
        expected_ver = resolve_expected_repo_version(
            rname,
            target_version,
            repo_versions,
            all_repos=all_repos,
        )
        if expected_ver is not None:
            checked_versions[rname] = expected_ver
            violations.extend(check_version_parity(rdir, rname, expected_ver))

    violations.extend(check_governance_sync(resolved_projects, repo_dirs))

    if check_sdlc:
        violations.extend(
            check_sdlc_conformance(
                resolved_projects,
                repo_dirs,
                require_symlinks=require_symlinks,
            )
        )
    if check_compliance_doc:
        violations.extend(check_compliance_pack_doc(resolved_projects))
    if check_goals:
        violations.extend(check_goal_traceability(repo_dirs))
    if check_manifest:
        violations.extend(
            check_cluster_manifest(resolved_projects, repo_root=base_repo)
        )

    loaded_manifest: ClusterManifest | None = None
    manifest_file = resolved_projects / "spanskikh" / "cluster_manifest.json"
    if manifest_file.is_file():
        try:
            raw_m = json.loads(manifest_file.read_text(encoding="utf-8"))
            loaded_manifest = ClusterManifest.model_validate(raw_m)
        except (json.JSONDecodeError, ValidationError, ValueError):
            loaded_manifest = None

    major_bumps: list[str] = []
    if loaded_manifest is not None and (
        check_manifest
        or require_full_regression
        or target_version is not None
    ):
        major_bumps = detect_major_version_bumps(
            resolved_projects,
            loaded_manifest,
            target_version=target_version,
            repo_versions=repo_versions,
        )

    full_regression_checked = False
    if require_full_regression or bool(major_bumps):
        full_regression_checked = True
        if loaded_manifest is None:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.FULL_REGRESSION_GATE_FAILURE,
                    repo="spanskikh",
                    file="cluster_manifest.json",
                    detail="Valid cluster_manifest.json required for CAPA-024",
                )
            )
        else:
            violations.extend(
                check_full_regression_gate(
                    resolved_projects,
                    loaded_manifest,
                    telemetry_db=telemetry_db,
                    tier=tier,
                )
            )

    checked_logs, log_v = check_phase_logs(resolved_projects, repo_dirs, check_phase_log_specs)
    violations.extend(log_v)

    for sbom_file in sbom_paths:
        try:
            sanitize_sbom_file(sbom_file, verify=True)
        except (FileNotFoundError, ValueError) as exc:
            violations.append(
                AuditViolation(
                    code=AuditViolationCode.SBOM_HYGIENE_FAILURE,
                    repo="cluster",
                    file=sbom_file.name,
                    detail=f"SBOM verification failed: {exc}",
                )
            )

    return ReleaseAuditReport(
        passed=not violations,
        repos_audited=audited_names,
        files_scanned=total_files,
        execution_tier=tier,
        target_version=target_version,
        repo_versions_checked=checked_versions,
        checked_phase_logs=checked_logs,
        full_regression_checked=full_regression_checked,
        major_bump_detected=major_bumps,
        violations=violations,
    )


def _format_summary_line(report: ReleaseAuditReport) -> str:
    repos_str = ",".join(report.repos_audited)
    ver_str = report.target_version or "current"
    return (
        f"[release-audit] passed={report.passed} repos={repos_str} "
        f"files={report.files_scanned} target_version={ver_str} "
        f"phase_logs={len(report.checked_phase_logs)} "
        f"violations={len(report.violations)}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for automated pre-release and CAPA-009..012 audit."""
    parser = argparse.ArgumentParser(
        description="Run pre-release hygiene and CAPA-009..012 governance audit."
    )
    parser.add_argument(
        "--all-repos",
        action="store_true",
        help="Audit spanskikh and all 7 dev repositories in projects root.",
    )
    parser.add_argument(
        "--projects-root",
        type=Path,
        default=None,
        help="Workspace directory containing cluster repositories.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Single repository root to audit when --all-repos is not set.",
    )
    parser.add_argument(
        "--target-version",
        type=str,
        default=None,
        help="Optional target [project].version to enforce (CAPA-011).",
    )
    parser.add_argument(
        "--repo-version",
        action="append",
        dest="repo_version_specs",
        default=None,
        help="Optional per-repo version override REPO=VERSION (CAPA-011).",
    )
    parser.add_argument(
        "--check-phase-logs",
        nargs="*",
        default=None,
        help="CAPA-009 phase log prefixes (e.g. v0.10.0-cr028) or filenames.",
    )
    parser.add_argument(
        "--verify-sbom",
        action="append",
        type=Path,
        dest="sbom_paths",
        default=None,
        help="Optional CycloneDX SBOM JSON path to verify (CAPA-007).",
    )
    parser.add_argument(
        "--max-string-len",
        type=int,
        default=85,
        help="Maximum single-line Python string literal length (default: 85).",
    )
    parser.add_argument(
        "--check-sdlc",
        action="store_true",
        help="Enforce frozen v1.0.0 SDLC conformance invariants (CR-032).",
    )
    parser.add_argument(
        "--require-symlinks",
        action="store_true",
        help="Require workspace GEMINI.md and AGENTS.md symlinks (CAPA-008).",
    )
    parser.add_argument(
        "--check-compliance-doc",
        action="store_true",
        help="Verify spanskikh/docs/COMPLIANCE_PACK.md clauses (CR-033).",
    )
    parser.add_argument(
        "--check-goals",
        action="store_true",
        help="Enforce CAPA-018 7-pillar goal traceability & dual-audience demos.",
    )
    parser.add_argument(
        "--check-manifest",
        action="store_true",
        help="Verify cluster_manifest.json schema, Z3 proof, versions & pytest.",
    )
    parser.add_argument(
        "--tier",
        choices=("tier-1", "tier-2", "tier-3"),
        default="tier-3",
        help="Execution tier label (default: tier-3 full release gate).",
    )
    parser.add_argument(
        "--require-full-regression",
        action="store_true",
        help="Enforce CAPA-024 full tier-3 DuckDB regression across all repos.",
    )
    parser.add_argument(
        "--telemetry-db",
        type=Path,
        default=None,
        help="Optional path to test_telemetry.duckdb for CAPA-024 gate.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "summary"),
        default="json",
        help="Output format: 'json' report or one-line 'summary'.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    explicit_versions = (
        parse_repo_version_overrides(args.repo_version_specs)
        if args.repo_version_specs
        else None
    )

    report = run_release_audit(
        projects_root=args.projects_root,
        repo_root=args.repo_root,
        all_repos=bool(args.all_repos),
        target_version=args.target_version,
        repo_versions=explicit_versions,
        check_phase_log_specs=tuple(args.check_phase_logs or ()),
        sbom_paths=tuple(args.sbom_paths or ()),
        max_string_len=int(args.max_string_len),
        check_sdlc=bool(args.check_sdlc),
        require_symlinks=bool(args.require_symlinks),
        check_compliance_doc=bool(args.check_compliance_doc),
        check_goals=bool(args.check_goals),
        check_manifest=bool(args.check_manifest),
        tier=args.tier,
        require_full_regression=bool(args.require_full_regression),
        telemetry_db=args.telemetry_db,
    )

    if args.format == "summary":
        print(_format_summary_line(report))
        for v in report.violations[:10]:
            print(f"  VIOLATION [{v.code}] {v.repo}/{v.file}: {v.detail}")
    else:
        print(report.model_dump_json(indent=2))

    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
