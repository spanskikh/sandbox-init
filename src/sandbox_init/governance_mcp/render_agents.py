"""CLI renderer generating standalone repository AGENTS.md from SSoT rules."""

import argparse
import re
from pathlib import Path

_HOST_PATH_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/")


def render_agents_markdown(repo_name: str, devprocess_text: str) -> str:
    """Render a deterministic, path-sanitized standalone AGENTS.md."""
    has_capa019 = "CAPA-019" in devprocess_text or "ESCALATION_BRIEF.md" in devprocess_text
    esc_note = (
        "Emit `ESCALATION_BRIEF.md` at repo root on `ESC-01..ESC-05` triggers."
        if has_capa019
        else "Halt and escalate to HITL on spec conflict or invariant failure."
    )

    lines = [
        f"# Agent Execution & Verification Contract (`{repo_name}`)",
        "",
        "Generated from SSoT governance standards (`spanskikh/DEVPROCESS.md`).",
        "",
        "## 1. Core Invariants & Language Policy",
        "- Write all Git-tracked code, tests, docstrings, and Markdown in English.",
        "- Keep Python string literals `<= 85` characters (`ruff` `E501` compliance).",
        "",
        "- Never hardcode local home-directory paths or secrets in artifacts.",
        "- Use `.venv/bin/ruff`, `.venv/bin/mypy --strict`, and `.venv/bin/pytest`.",
        "",
        "## 2. Two-Phase Plan-Then-Edit & HITL Git Perimeter",
        "- Run read-only `--mode plan` audit before mutating source or test files.",
        "- Execute `--mode accept-edits` on branch `feat/cr-XXX-<slug>` only.",
        "- Never execute `git commit`, `git tag`, `git push`, or destructive rm calls.",
        "- Route verification logs via `./scripts/run_logged.sh` (`<= 15` tail lines).",
        "",
        "## 3. Clarify-Gate & Stop-Triggers (`ESC-01..ESC-05`)",
        "- Verify 1-sentence Goal, In/Out Scope, and traceable `AC-XX` IDs first.",
        "- Record offline `T_baseline` (s); halt if runtime exceeds `2.0 * T_baseline`.",
        "- Halt after 3 consecutive failed auto-fix iterations (`ESC-04`).",
        f"- {esc_note}",
        "",
    ]
    rendered = "\n".join(lines)
    if _HOST_PATH_RE.search(rendered):
        raise ValueError("Rendered AGENTS.md failed host-path hygiene check.")
    return rendered


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render standalone AGENTS.md.")
    parser.add_argument("--repo-name", required=True, help="Target repository name")
    parser.add_argument("--spanskikh-root", type=Path, required=True, help="SSoT path")
    parser.add_argument("--out", type=Path, required=True, help="Output AGENTS.md path")
    args = parser.parse_args(argv)

    devprocess_path = args.spanskikh_root / "DEVPROCESS.md"
    if not devprocess_path.is_file():
        raise FileNotFoundError(f"Missing SSoT file: {devprocess_path}")

    devprocess_text = devprocess_path.read_text(encoding="utf-8")
    content = render_agents_markdown(args.repo_name, devprocess_text)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(content, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
