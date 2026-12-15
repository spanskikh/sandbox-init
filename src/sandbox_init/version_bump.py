"""Automated 6-surface CAPA-025 SemVer version bump CLI (FEAT-039)."""

from __future__ import annotations

import argparse
import ast
import datetime
import json
import os
import re
import tempfile
import tomllib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Literal

import z3
from pydantic import BaseModel, ConfigDict, Field

SurfaceName = Literal[
    "pyproject",
    "init_version",
    "changelog",
    "cluster_manifest",
    "fallback_manifest",
    "releases_md",
]

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_SECTION_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_PYPROJECT_VER_RE = re.compile(
    r'^(\s*version\s*=\s*)(["\'])([^"\']+)(\2)(\s*(?:#.*)?)$'
)
_INIT_VER_RE = re.compile(
    r'^(\s*__version__(?:\s*:\s*str)?\s*=\s*)(["\'])([^"\']+)(\2)(\s*(?:#.*)?)$'
)
_CHANGELOG_HDR_RE = re.compile(r"^## \[(\d+\.\d+\.\d+)\]", re.MULTILINE)
_RELEASES_HDR_RE = re.compile(
    r"^## Release `v(\d+\.\d+\.\d+)`", re.MULTILINE
)


class VersionBumpError(RuntimeError):
    """Fail-closed error raised after atomic rollback on any bump fault."""


class SurfaceChange(BaseModel):
    """Planned or applied version update for a single CAPA-025 surface."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo: str = Field(min_length=1)
    surface: SurfaceName
    rel_path: str = Field(min_length=1)
    old_version: str | None
    new_version: str = Field(min_length=1)
    applied: bool
    skipped: bool = False
    reason: str = ""


class SemverZ3Result(BaseModel):
    """Formal Z3 proof verdict for monotonic SemVer and surface parity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    z3_status: Literal["SAT", "UNSAT"]
    unsat_core: list[str] = Field(default_factory=list)
    violations: list[str] = Field(default_factory=list)


class VersionBumpReport(BaseModel):
    """Structured report for a dry-run or committed 6-surface version bump."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cr_id: str = Field(min_length=1)
    dry_run: bool
    committed: bool
    rolled_back: bool
    changes: list[SurfaceChange]
    z3_verdict: SemverZ3Result
    errors: list[str] = Field(default_factory=list)


def parse_semver(version: str) -> tuple[int, int, int]:
    """Parse a strict X.Y.Z SemVer string into an integer triple.

    Args:
        version: Candidate semantic version string.

    Returns:
        Tuple of (major, minor, patch) non-negative integers.

    Raises:
        ValueError: If version does not match strict X.Y.Z SemVer syntax.
    """
    match = _SEMVER_RE.match(version.strip())
    if match is None:
        msg = f"Invalid SemVer string: {version!r}"
        raise ValueError(msg)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def bump_minor_semver(version: str) -> str:
    """Increment a strict SemVer version by one minor release (X.(Y+1).0).

    Args:
        version: Existing semantic version string.

    Returns:
        Bumped minor semantic version string with patch reset to zero.

    Raises:
        ValueError: If version is not valid X.Y.Z SemVer.
    """
    major, minor, _patch = parse_semver(version)
    return f"{major}.{minor + 1}.0"


def _slug(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", value).strip("_").lower()


def verify_version_bump_z3(
    old_versions: Mapping[str, str],
    surface_versions: Mapping[str, Mapping[str, str]],
    *,
    allow_major: bool = False,
) -> SemverZ3Result:
    """Prove monotonic SemVer progression and surface equality via Z3 SMT.

    Args:
        old_versions: Pre-bump SemVer string per repository name.
        surface_versions: Post-bump SemVer per repo and surface identifier.
        allow_major: When True, permits major version increments; otherwise
            enforces strict minor increments under CAPA-025.

    Returns:
        SemverZ3Result with SAT/UNSAT verdict, minimal unsat_core, and
        human-readable violations.
    """
    solver = z3.Solver()
    solver.set(unsat_core=True)
    reasons: dict[str, str] = {}

    extra_repos = sorted(set(surface_versions) - set(old_versions))
    for repo in extra_repos:
        label = f"inv_{_slug(repo)}_known_repo"
        reasons[label] = f"Unknown repo {repo!r} in surface_versions"
        solver.assert_and_track(z3.BoolVal(False), label)

    for repo in sorted(old_versions):
        slug = _slug(repo)
        try:
            old_maj, old_min, old_pat = parse_semver(old_versions[repo])
        except ValueError as exc:
            label = f"inv_{slug}_old_semver"
            reasons[label] = f"{repo}: {exc}"
            solver.assert_and_track(z3.BoolVal(False), label)
            continue

        surfaces = surface_versions.get(repo, {})
        if not surfaces:
            label = f"inv_{slug}_has_surfaces"
            reasons[label] = f"{repo}: no version surfaces provided"
            solver.assert_and_track(z3.BoolVal(False), label)
            continue

        parsed_surfaces: dict[str, tuple[int, int, int]] = {}
        invalid_found = False
        for surf_name in sorted(surfaces):
            raw_ver = surfaces[surf_name]
            try:
                parsed_surfaces[surf_name] = parse_semver(raw_ver)
            except ValueError as exc:
                invalid_found = True
                label = f"inv_{slug}_{surf_name}_semver"
                reasons[label] = f"{repo}/{surf_name}: {exc}"
                solver.assert_and_track(z3.BoolVal(False), label)
        if invalid_found:
            continue

        ref_surface = (
            "pyproject"
            if "pyproject" in parsed_surfaces
            else sorted(parsed_surfaces)[0]
        )
        ref_maj_val, ref_min_val, ref_pat_val = parsed_surfaces[ref_surface]
        ref_maj = z3.Int(f"{slug}_ref_maj")
        ref_min = z3.Int(f"{slug}_ref_min")
        ref_pat = z3.Int(f"{slug}_ref_pat")
        solver.add(
            ref_maj == z3.IntVal(ref_maj_val),
            ref_min == z3.IntVal(ref_min_val),
            ref_pat == z3.IntVal(ref_pat_val),
        )

        # INVARIANT: Every bumped version must strictly increase SemVer.
        mono_expr = z3.Or(
            ref_maj > z3.IntVal(old_maj),
            z3.And(
                ref_maj == z3.IntVal(old_maj),
                ref_min > z3.IntVal(old_min),
            ),
            z3.And(
                ref_maj == z3.IntVal(old_maj),
                ref_min == z3.IntVal(old_min),
                ref_pat > z3.IntVal(old_pat),
            ),
        )
        mono_label = f"inv_{slug}_monotonic"
        reasons[mono_label] = (
            f"{repo}: version {surfaces[ref_surface]} is not strictly greater "
            f"than {old_versions[repo]}"
        )
        solver.assert_and_track(mono_expr, mono_label)

        if not allow_major:
            # INVARIANT: CAPA-025 defaults to minor bump unless approved.
            minor_expr = z3.And(
                ref_maj == z3.IntVal(old_maj),
                ref_min == z3.IntVal(old_min + 1),
                ref_pat == z3.IntVal(0),
            )
            minor_label = f"inv_{slug}_minor_policy"
            reasons[minor_label] = (
                f"{repo}: version {surfaces[ref_surface]} violates minor-only "
                f"policy from {old_versions[repo]}"
            )
            solver.assert_and_track(minor_expr, minor_label)

        for surf_name, (s_maj, s_min, s_pat) in sorted(
            parsed_surfaces.items()
        ):
            v_maj = z3.Int(f"{slug}_{surf_name}_maj")
            v_min = z3.Int(f"{slug}_{surf_name}_min")
            v_pat = z3.Int(f"{slug}_{surf_name}_pat")
            solver.add(
                v_maj == z3.IntVal(s_maj),
                v_min == z3.IntVal(s_min),
                v_pat == z3.IntVal(s_pat),
            )
            eq_label = f"inv_{slug}_eq_{surf_name}"
            reasons[eq_label] = (
                f"{repo}: surface '{surf_name}'={surfaces[surf_name]} != "
                f"'{ref_surface}'={surfaces[ref_surface]}"
            )
            solver.assert_and_track(
                z3.And(v_maj == ref_maj, v_min == ref_min, v_pat == ref_pat),
                eq_label,
            )

    if solver.check() == z3.sat:
        return SemverZ3Result(
            passed=True,
            z3_status="SAT",
            unsat_core=[],
            violations=[],
        )

    core = sorted(str(item) for item in solver.unsat_core())
    violations = [reasons[lbl] for lbl in core if lbl in reasons]
    return SemverZ3Result(
        passed=False,
        z3_status="UNSAT",
        unsat_core=core,
        violations=violations,
    )


def _rewrite_pyproject_version(
    pyproject_text: str, new_version: str
) -> tuple[str, str]:
    """Update [project].version via stdlib tomllib check and scoped rewrite."""
    parsed = tomllib.loads(pyproject_text)
    project_tbl = parsed.get("project")
    if not isinstance(project_tbl, dict) or not isinstance(
        project_tbl.get("version"), str
    ):
        msg = "pyproject.toml missing [project].version string"
        raise VersionBumpError(msg)
    old_version = str(project_tbl["version"])

    lines = pyproject_text.splitlines(keepends=True)
    in_project = False
    replaced = False
    out_lines: list[str] = []

    for line in lines:
        sec_match = _SECTION_RE.match(line)
        if sec_match is not None:
            in_project = sec_match.group(1).strip() == "project"
            out_lines.append(line)
            continue

        if in_project and not replaced:
            stripped = line.rstrip("\r\n")
            newline = line[len(stripped) :]
            ver_match = _PYPROJECT_VER_RE.match(stripped)
            if ver_match is not None:
                new_line = (
                    f"{ver_match.group(1)}{ver_match.group(2)}"
                    f"{new_version}{ver_match.group(4)}"
                    f"{ver_match.group(5)}{newline}"
                )
                out_lines.append(new_line)
                replaced = True
                continue
        out_lines.append(line)

    if not replaced:
        msg = "Failed to locate [project].version line in pyproject.toml"
        raise VersionBumpError(msg)

    updated_text = "".join(out_lines)
    # INVARIANT: Re-parse with stdlib tomllib to guarantee valid TOML syntax.
    verified = tomllib.loads(updated_text)
    if verified.get("project", {}).get("version") != new_version:
        msg = "Post-rewrite tomllib verification failed for [project].version"
        raise VersionBumpError(msg)
    return old_version, updated_text


def _extract_init_version(init_text: str, rel_path: str) -> str | None:
    """Return top-level __version__ string from __init__.py via AST, or None."""
    tree = ast.parse(init_text, filename=rel_path)
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "__version__"
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                ):
                    return stmt.value.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "__version__"
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            return stmt.value.value
    return None


def _rewrite_init_version(
    init_text: str, rel_path: str, new_version: str
) -> tuple[str, str]:
    """Update top-level __version__ assignment in __init__.py and verify AST."""
    old_version = _extract_init_version(init_text, rel_path)
    if old_version is None:
        msg = f"Expected __version__ in {rel_path}"
        raise VersionBumpError(msg)

    lines = init_text.splitlines(keepends=True)
    replaced = False
    out_lines: list[str] = []
    for line in lines:
        if not replaced:
            stripped = line.rstrip("\r\n")
            newline = line[len(stripped) :]
            match = _INIT_VER_RE.match(stripped)
            if match is not None:
                new_line = (
                    f"{match.group(1)}{match.group(2)}{new_version}"
                    f"{match.group(4)}{match.group(5)}{newline}"
                )
                out_lines.append(new_line)
                replaced = True
                continue
        out_lines.append(line)

    if not replaced:
        msg = f"Unable to rewrite __version__ line in {rel_path}"
        raise VersionBumpError(msg)

    updated = "".join(out_lines)
    if _extract_init_version(updated, rel_path) != new_version:
        msg = f"Post-rewrite AST verification failed for {rel_path}"
        raise VersionBumpError(msg)
    return old_version, updated


def _prepend_changelog_entry(
    changelog_text: str,
    *,
    new_version: str,
    bump_date: str,
    cr_id: str,
    summary: str,
) -> tuple[str | None, str]:
    """Insert a new top ## [X.Y.Z] section into CHANGELOG.md."""
    existing_headers = _CHANGELOG_HDR_RE.findall(changelog_text)
    if new_version in existing_headers:
        msg = f"Duplicate CHANGELOG header [{new_version}] already exists"
        raise VersionBumpError(msg)

    old_top = existing_headers[0] if existing_headers else None
    entry = (
        f"## [{new_version}] - {bump_date} — {cr_id}: {summary}\n"
        f"### Objective & Risk Mitigated\n"
        f"- **Traceability:** Change Request `{cr_id}` (`CAPA-025`).\n"
        f"- **Summary:** {summary}\n\n"
    )
    first_match = _CHANGELOG_HDR_RE.search(changelog_text)
    if first_match is not None:
        idx = first_match.start()
        updated = changelog_text[:idx] + entry + changelog_text[idx:]
    else:
        sep = (
            "\n\n"
            if changelog_text and not changelog_text.endswith("\n\n")
            else ""
        )
        updated = changelog_text.rstrip("\n") + sep + entry

    top_after = _CHANGELOG_HDR_RE.search(updated)
    if top_after is None or top_after.group(1) != new_version:
        msg = f"Post-rewrite CHANGELOG header check failed for {new_version}"
        raise VersionBumpError(msg)
    return old_top, updated


def _prepend_releases_entry(
    releases_text: str,
    *,
    hub_version: str,
    bump_date: str,
    cr_id: str,
    summary: str,
    bumped_versions: Mapping[str, str],
) -> tuple[str | None, str]:
    """Insert a new top ## Release `vX.Y.Z` section into RELEASES.md."""
    existing = _RELEASES_HDR_RE.findall(releases_text)
    if hub_version in existing:
        msg = f"Duplicate RELEASES.md header v{hub_version} already exists"
        raise VersionBumpError(msg)

    old_top = existing[0] if existing else None
    repo_list = ", ".join(
        f"`{repo}` (`{ver}`)" for repo, ver in sorted(bumped_versions.items())
    )
    section = (
        f"## Release `v{hub_version}` ({summary} — {bump_date})\n"
        f"- **Traceability:** `{cr_id}` (`CAPA-025`) — {repo_list}.\n"
        f"- **Governance & Evidence Links:** [`CHANGELOG.md`](CHANGELOG.md) | "
        f"[`docs/BACKLOG.md`](docs/BACKLOG.md) | "
        f"[`cluster_manifest.json`](cluster_manifest.json)\n\n"
        f"---\n\n"
    )

    first_match = _RELEASES_HDR_RE.search(releases_text)
    if first_match is not None:
        idx = first_match.start()
        updated = releases_text[:idx] + section + releases_text[idx:]
    else:
        sep = (
            "\n\n"
            if releases_text and not releases_text.endswith("\n\n")
            else ""
        )
        updated = releases_text.rstrip("\n") + sep + section

    top_after = _RELEASES_HDR_RE.search(updated)
    if top_after is None or top_after.group(1) != hub_version:
        msg = f"Post-rewrite RELEASES.md check failed for v{hub_version}"
        raise VersionBumpError(msg)
    return old_top, updated


def _atomic_write_bytes(target_path: Path, payload: bytes) -> None:
    """Write bytes atomically using a staging temp file in target parent."""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_path.parent,
            prefix=".version_bump_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def apply_version_bump(
    projects_root: Path,
    repos: Sequence[str],
    *,
    cr_id: str,
    summary: str,
    dry_run: bool = False,
    bump_date: str | None = None,
    target_versions: Mapping[str, str] | None = None,
    allow_major: bool = False,
    fault_hook: Callable[[int, Path], None] | None = None,
) -> VersionBumpReport:
    """Plan or atomically apply a 6-surface CAPA-025 version bump.

    Args:
        projects_root: Workspace root containing cluster repositories.
        repos: Ordered repository names to bump in this CR.
        cr_id: Change Request identifier (e.g. 'CR-051').
        summary: Short human-readable release summary for changelogs.
        dry_run: When True, validate and return plan without modifying files.
        bump_date: Optional ISO date string (YYYY-MM-DD); defaults to today.
        target_versions: Optional explicit target SemVer per repo name.
        allow_major: When True, permits major SemVer increments in Z3 proof.
        fault_hook: Optional callback invoked as fault_hook(idx, target_path)
            during staged commit for deterministic rollback fault injection.

    Returns:
        VersionBumpReport detailing all 6 surfaces and the Z3 proof verdict.

    Raises:
        VersionBumpError: On invalid inputs, Z3 UNSAT in live mode, or any
            staging/commit fault (after full atomic rollback to pre-image).
    """
    root = Path(projects_root).resolve()
    ordered_repos = list(dict.fromkeys(r.strip() for r in repos if r.strip()))
    if not ordered_repos:
        msg = "At least one repository must be specified for version bump"
        raise VersionBumpError(msg)

    effective_date = (
        bump_date if bump_date is not None else datetime.date.today().isoformat()
    )

    manifest_path = root / "spanskikh" / "cluster_manifest.json"
    fallback_path = (
        root
        / "sandbox-init"
        / "src"
        / "sandbox_init"
        / "_fallback_manifest.json"
    )
    releases_path = root / "spanskikh" / "RELEASES.md"

    for req_path in (manifest_path, fallback_path, releases_path):
        if not req_path.is_file():
            msg = f"Missing required CAPA-025 surface file: {req_path.name}"
            raise VersionBumpError(msg)

    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_repos = manifest_data.get("repos", {})
    if not isinstance(manifest_repos, dict):
        msg = "cluster_manifest.json missing 'repos' mapping"
        raise VersionBumpError(msg)

    old_versions: dict[str, str] = {}
    new_versions: dict[str, str] = {}
    surface_versions: dict[str, dict[str, str]] = {}
    changes: list[SurfaceChange] = []
    planned_writes: list[tuple[Path, bytes]] = []

    for repo in ordered_repos:
        repo_dir = root / repo
        pyproj_path = repo_dir / "pyproject.toml"
        if not pyproj_path.is_file():
            msg = f"Missing pyproject.toml for repo {repo!r}"
            raise VersionBumpError(msg)

        pyproj_text = pyproj_path.read_text(encoding="utf-8")
        parsed_toml = tomllib.loads(pyproj_text)
        cur_ver = str(parsed_toml.get("project", {}).get("version", ""))
        parse_semver(cur_ver)
        old_versions[repo] = cur_ver

        next_ver = (
            target_versions[repo]
            if target_versions is not None and repo in target_versions
            else bump_minor_semver(cur_ver)
        )
        new_versions[repo] = next_ver
        surface_versions[repo] = {}

        # Surface 1: pyproject.toml
        old_py, new_py = _rewrite_pyproject_version(pyproj_text, next_ver)
        surface_versions[repo]["pyproject"] = next_ver
        planned_writes.append((pyproj_path, new_py.encode("utf-8")))
        changes.append(
            SurfaceChange(
                repo=repo,
                surface="pyproject",
                rel_path=f"{repo}/pyproject.toml",
                old_version=old_py,
                new_version=next_ver,
                applied=not dry_run,
            )
        )

        # Surface 2: src/<pkg>/__init__.py (skip cleanly if __version__ absent)
        pkg = repo.replace("-", "_")
        init_rel = f"{repo}/src/{pkg}/__init__.py"
        init_path = repo_dir / "src" / pkg / "__init__.py"
        if init_path.is_file():
            init_text = init_path.read_text(encoding="utf-8")
            dunder_ver = _extract_init_version(init_text, init_rel)
        else:
            init_text = ""
            dunder_ver = None

        if dunder_ver is not None:
            old_init, new_init = _rewrite_init_version(
                init_text, init_rel, next_ver
            )
            surface_versions[repo]["init_version"] = next_ver
            planned_writes.append((init_path, new_init.encode("utf-8")))
            changes.append(
                SurfaceChange(
                    repo=repo,
                    surface="init_version",
                    rel_path=init_rel,
                    old_version=old_init,
                    new_version=next_ver,
                    applied=not dry_run,
                )
            )
        else:
            changes.append(
                SurfaceChange(
                    repo=repo,
                    surface="init_version",
                    rel_path=init_rel,
                    old_version=None,
                    new_version=next_ver,
                    applied=False,
                    skipped=True,
                    reason="__version__ not defined in __init__.py",
                )
            )

        # Surface 3: CHANGELOG.md
        changelog_path = repo_dir / "CHANGELOG.md"
        if not changelog_path.is_file():
            msg = f"Missing CHANGELOG.md for repo {repo!r}"
            raise VersionBumpError(msg)
        changelog_text = changelog_path.read_text(encoding="utf-8")
        old_chg, new_chg = _prepend_changelog_entry(
            changelog_text,
            new_version=next_ver,
            bump_date=effective_date,
            cr_id=cr_id,
            summary=summary,
        )
        surface_versions[repo]["changelog"] = next_ver
        planned_writes.append((changelog_path, new_chg.encode("utf-8")))
        changes.append(
            SurfaceChange(
                repo=repo,
                surface="changelog",
                rel_path=f"{repo}/CHANGELOG.md",
                old_version=old_chg,
                new_version=next_ver,
                applied=not dry_run,
            )
        )

    # Surfaces 4 & 5: cluster_manifest.json and byte-identical fallback mirror
    old_manifest_versions: dict[str, str | None] = {}
    manifest_data["cluster_release"] = cr_id
    for repo in ordered_repos:
        if repo not in manifest_repos:
            msg = f"Repo {repo!r} missing from cluster_manifest.json"
            raise VersionBumpError(msg)
        old_manifest_versions[repo] = str(manifest_repos[repo].get("version"))
        manifest_repos[repo]["version"] = new_versions[repo]
        surface_versions[repo]["cluster_manifest"] = new_versions[repo]
        surface_versions[repo]["fallback_manifest"] = new_versions[repo]

    manifest_bytes = (
        json.dumps(manifest_data, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    planned_writes.append((manifest_path, manifest_bytes))
    planned_writes.append((fallback_path, manifest_bytes))

    for repo in ordered_repos:
        changes.append(
            SurfaceChange(
                repo=repo,
                surface="cluster_manifest",
                rel_path="spanskikh/cluster_manifest.json",
                old_version=old_manifest_versions[repo],
                new_version=new_versions[repo],
                applied=not dry_run,
            )
        )
        changes.append(
            SurfaceChange(
                repo=repo,
                surface="fallback_manifest",
                rel_path="sandbox-init/src/sandbox_init/_fallback_manifest.json",
                old_version=old_manifest_versions[repo],
                new_version=new_versions[repo],
                applied=not dry_run,
            )
        )

    # Surface 6: spanskikh/RELEASES.md
    hub_ver = new_versions.get(
        "spanskikh",
        str(manifest_repos.get("spanskikh", {}).get("version", "")),
    )
    releases_text = releases_path.read_text(encoding="utf-8")
    old_rel, new_rel = _prepend_releases_entry(
        releases_text,
        hub_version=hub_ver,
        bump_date=effective_date,
        cr_id=cr_id,
        summary=summary,
        bumped_versions=new_versions,
    )
    if "spanskikh" in surface_versions:
        surface_versions["spanskikh"]["releases_md"] = hub_ver
    planned_writes.append((releases_path, new_rel.encode("utf-8")))
    changes.append(
        SurfaceChange(
            repo="spanskikh",
            surface="releases_md",
            rel_path="spanskikh/RELEASES.md",
            old_version=old_rel,
            new_version=hub_ver,
            applied=not dry_run,
        )
    )

    z3_verdict = verify_version_bump_z3(
        old_versions,
        surface_versions,
        allow_major=allow_major,
    )
    if not z3_verdict.passed:
        if dry_run:
            return VersionBumpReport(
                cr_id=cr_id,
                dry_run=True,
                committed=False,
                rolled_back=False,
                changes=changes,
                z3_verdict=z3_verdict,
                errors=list(z3_verdict.violations),
            )
        joined = "; ".join(z3_verdict.violations)
        msg = f"Z3 SemVer verification failed (UNSAT): {joined}"
        raise VersionBumpError(msg)

    if dry_run:
        return VersionBumpReport(
            cr_id=cr_id,
            dry_run=True,
            committed=False,
            rolled_back=False,
            changes=changes,
            z3_verdict=z3_verdict,
            errors=[],
        )

    # INVARIANT: Snapshot pre-image bytes for every target before mutating disk.
    snapshots: dict[Path, bytes] = {
        path: path.read_bytes() for path, _ in planned_writes
    }
    committed_paths: list[Path] = []
    active_tmp: Path | None = None

    try:
        for idx, (target_path, payload) in enumerate(planned_writes):
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target_path.parent,
                prefix=".version_bump_",
                suffix=".tmp",
                delete=False,
            ) as handle:
                active_tmp = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if fault_hook is not None:
                fault_hook(idx, target_path)
            os.replace(active_tmp, target_path)
            active_tmp = None
            committed_paths.append(target_path)
    except Exception as exc:
        if active_tmp is not None:
            active_tmp.unlink(missing_ok=True)
        for prev_path in reversed(committed_paths):
            _atomic_write_bytes(prev_path, snapshots[prev_path])
        msg = f"Atomic version bump failed and rolled back: {exc}"
        raise VersionBumpError(msg) from exc

    return VersionBumpReport(
        cr_id=cr_id,
        dry_run=False,
        committed=True,
        rolled_back=False,
        changes=changes,
        z3_verdict=z3_verdict,
        errors=[],
    )


def _format_summary(report: VersionBumpReport) -> str:
    mode = "dry-run" if report.dry_run else "apply"
    applied_cnt = sum(1 for c in report.changes if c.applied)
    skipped_cnt = sum(1 for c in report.changes if c.skipped)
    return (
        f"[version_bump] cr={report.cr_id} mode={mode} "
        f"z3={report.z3_verdict.z3_status} committed={report.committed} "
        f"applied={applied_cnt} skipped={skipped_cnt}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for automated 6-surface CAPA-025 version bumps.

    Args:
        argv: Optional CLI argument list; defaults to sys.argv when None.

    Returns:
        Exit code 0 on verified plan/commit, 1 on error or Z3 UNSAT.
    """
    parser = argparse.ArgumentParser(
        description="Atomically synchronize 6 CAPA-025 version surfaces."
    )
    parser.add_argument(
        "--projects-root",
        type=Path,
        default=Path(__file__).resolve().parents[3],
        help="Workspace root containing cluster repositories.",
    )
    parser.add_argument(
        "--repos",
        required=True,
        help="Comma-separated repository names to bump.",
    )
    parser.add_argument(
        "--cr-id",
        required=True,
        help="Change Request identifier (e.g. CR-051).",
    )
    parser.add_argument(
        "--summary",
        required=True,
        help="Short release summary for CHANGELOG.md and RELEASES.md.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Plan and Z3-verify without modifying any files on disk.",
    )
    parser.add_argument(
        "--allow-major",
        action="store_true",
        help="Permit major SemVer increments in Z3 verification.",
    )
    parser.add_argument(
        "--bump-date",
        default=None,
        help="Optional ISO date (YYYY-MM-DD) for release headers.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "summary"),
        default="json",
        help="Output format: 'json' or one-line 'summary'.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    repo_list = [r.strip() for r in str(args.repos).split(",") if r.strip()]

    try:
        report = apply_version_bump(
            args.projects_root,
            repo_list,
            cr_id=str(args.cr_id),
            summary=str(args.summary),
            dry_run=bool(args.dry_run),
            bump_date=args.bump_date,
            allow_major=bool(args.allow_major),
        )
    except (VersionBumpError, ValueError) as exc:
        print(f"[version_bump] ERROR: {exc}")
        return 1

    if args.format == "summary":
        print(_format_summary(report))
    else:
        print(report.model_dump_json(indent=2))
    return 0 if report.z3_verdict.passed and not report.errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
