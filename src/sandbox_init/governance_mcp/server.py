"""Zero-port stdio FastMCP server exposing SSoT governance resources and tools."""

import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from pydantic import ValidationError

from sandbox_init.governance_mcp.models import (
    EscalationBrief,
    HatRole,
    PreflightReport,
    parse_escalation_markdown,
)
from sandbox_init.manifest import verify_cluster_manifest_file

# Enforce stdio JSON-RPC purity: route all logs strictly to stderr.
logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

_BRANCH_RE = re.compile(r"^feat/cr-\d{3,}-[a-z0-9-]+$")

HAT_PLAYBOOKS: dict[HatRole, str] = {
    HatRole.ARCHITECT: (
        "# Hat: Architect\n"
        "- Enforce 4-point Clarify-Gate: 1-sentence Goal, In/Out Scope, AC-XX IDs,\n"
        "  and 5-point Architecture Critic check before formal Z3/Pydantic specs.\n"
        "- Emit ESCALATION_BRIEF.md (ESC-01) if requirements conflict or lack AC-IDs.\n"
    ),
    HatRole.SDET: (
        "# Hat: SDET\n"
        "- Record pre-flight T_baseline (s) of green offline pytest suite.\n"
        "- Map every AC-XX to Z3 assertions, Hypothesis properties, and PyTest tests.\n"
        "- Never weaken test assertions/oracles to pass buggy code (ESC-04).\n"
    ),
    HatRole.IMPLEMENTER: (
        "# Hat: Implementer\n"
        "- Keep Python string literals <= 85 chars; enforce mypy --strict & ruff.\n"
        "- Halt if offline test runtime > 2.0 * T_baseline (ESC-03) or after 3 failed\n"
        "  auto-fix attempts (ESC-04). Respect HITL Git perimeter (no commit/push).\n"
    ),
}


def resolve_spanskikh_root() -> Path:
    env_root = os.environ.get("SPANSKIKH_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parents[4] / "spanskikh"


def _read_ssot_file(rel_path: str) -> str:
    root = resolve_spanskikh_root()
    target = (root / rel_path).resolve()
    if not target.is_file():
        raise FileNotFoundError(f"SSoT governance file not found: {rel_path}")
    return target.read_text(encoding="utf-8")


mcp = FastMCP("spanskikh-governance")


@mcp.resource("governance://process/devprocess")
def get_devprocess() -> str:
    """Return canonical DEVPROCESS.md from spanskikh SSoT hub."""
    return _read_ssot_file("DEVPROCESS.md")


@mcp.resource("governance://process/gemini-router")
def get_gemini_router() -> str:
    """Return canonical GEMINI.md context router from spanskikh SSoT hub."""
    return _read_ssot_file("GEMINI.md")


@mcp.resource("governance://templates/escalation-brief")
def get_escalation_template() -> str:
    """Return canonical ESCALATION_BRIEF.md template."""
    return _read_ssot_file("docs/templates/ESCALATION_BRIEF.md")


@mcp.resource("governance://hats/{role}")
def get_hat_playbook(role: str) -> str:
    """Return directive checklist for Architect, SDET, or Implementer hat."""
    normalized = role.strip().lower()
    mapping = {
        "architect": HatRole.ARCHITECT,
        "sdet": HatRole.SDET,
        "implementer": HatRole.IMPLEMENTER,
    }
    if normalized not in mapping:
        raise ValueError(f"Unknown hat role: {role}")
    return HAT_PLAYBOOKS[mapping[normalized]]


@mcp.tool()
def validate_escalation_brief(markdown_text: str) -> dict[str, Any]:
    """Validate ESCALATION_BRIEF.md schema, ESC-03 bounds, and path/secret hygiene."""
    try:
        brief: EscalationBrief = parse_escalation_markdown(markdown_text)
    except (ValidationError, ValueError) as exc:
        return {"valid": False, "error": str(exc), "brief": None}
    return {
        "valid": True,
        "error": None,
        "brief": brief.model_dump(mode="json"),
    }


def _run_git(repo_dir: Path, args: list[str]) -> str:
    env = {**os.environ, "GIT_PAGER": "cat", "PAGER": "cat"}
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return proc.stdout.strip()


@mcp.tool()
def check_cr_preflight(repo_path: str) -> dict[str, Any]:
    """Verify branch naming, clean git tree, and absence of unresolved brief."""
    repo_dir = Path(repo_path).expanduser().resolve()
    reasons: list[str] = []

    if not (repo_dir / ".git").exists():
        report = PreflightReport(
            repo_path=repo_dir.name,
            branch="",
            branch_valid=False,
            working_tree_clean=False,
            no_pending_brief=False,
            passed=False,
            reasons=["Target directory is not a Git repository."],
        )
        return report.model_dump(mode="json")

    branch = _run_git(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch_valid = bool(_BRANCH_RE.match(branch))
    if not branch_valid:
        reasons.append(f"Branch '{branch}' must match feat/cr-XXX-<slug>.")

    porcelain = _run_git(repo_dir, ["status", "--porcelain"])
    tree_clean = porcelain == ""
    if not tree_clean:
        reasons.append("Working tree has uncommitted changes.")

    no_brief = not (repo_dir / "ESCALATION_BRIEF.md").exists()
    if not no_brief:
        reasons.append("Unresolved ESCALATION_BRIEF.md present at repo root.")

    report = PreflightReport(
        repo_path=repo_dir.name,
        branch=branch,
        branch_valid=branch_valid,
        working_tree_clean=tree_clean,
        no_pending_brief=no_brief,
        passed=(branch_valid and tree_clean and no_brief),
        reasons=reasons,
    )
    return report.model_dump(mode="json")


@mcp.tool()
def verify_cluster_manifest(manifest_path: str | None = None) -> dict[str, Any]:
    """Validate cluster_manifest.json schema, Z3 invariants, and sibling alignment."""
    ssot_root = resolve_spanskikh_root()
    effective_path: Path | str | None = manifest_path
    if not effective_path:
        candidate = ssot_root / "cluster_manifest.json"
        if candidate.is_file():
            effective_path = candidate
    return verify_cluster_manifest_file(
        manifest_path=effective_path,
        projects_root=ssot_root.parent,
        check_siblings=True,
    )
