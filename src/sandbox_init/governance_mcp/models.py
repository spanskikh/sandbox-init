"""Pydantic v2 contracts and Markdown parser for HITL escalation briefs."""

import re
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, model_validator

FORBIDDEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+"),
    re.compile(r"(?i)(api_key|secret|token|password)\s*[:=]\s*\S+"),
)

_HEADER_RE = re.compile(r"^#\s+ESCALATION BRIEF:\s*(CR-\d{3,})\s*\|\s*([A-Za-z0-9._-]+)")
_META_RE = re.compile(r"^-\s+\*\*(.+?):\*\*\s*`([^`]*)`")
_OPT_RE = re.compile(r"^\*\s+\*\*Option\s+([ABC])(?:\s*\(Recommended\))?:\*\*\s*(.+)$")
_SUB_RE = re.compile(r"^\s+\*\s+\*(Impact|Risk):\*\s*(.+)$")


class TriggerCode(StrEnum):
    UNSAT_CONFLICT = "ESC-01"
    CONTRACT_BREAK = "ESC-02"
    BUDGET_BREACH = "ESC-03"
    DEADLOCK_LOOP = "ESC-04"
    SECURITY_COMPLIANCE = "ESC-05"


class HatRole(StrEnum):
    ARCHITECT = "Architect"
    SDET = "SDET"
    IMPLEMENTER = "Implementer"


class OptionTradeOff(BaseModel):
    option_id: Literal["A", "B", "C"]
    title: str = Field(..., min_length=3, max_length=80)
    impact: str = Field(..., min_length=3, max_length=200)
    risk: str = Field(..., min_length=3, max_length=150)


class HitlResolution(BaseModel):
    selected_option: Literal["A", "B", "C", "CUSTOM"]
    directive: str = Field(..., min_length=5, max_length=300)
    promote_to_adr: bool = False


class PreflightReport(BaseModel):
    repo_path: str
    branch: str
    branch_valid: bool
    working_tree_clean: bool
    no_pending_brief: bool
    passed: bool
    reasons: list[str]


class EscalationBrief(BaseModel):
    cr_id: str = Field(..., pattern=r"^CR-\d{3,}$")
    repo: str = Field(..., min_length=2, max_length=64)
    hat: HatRole
    trigger: TriggerCode
    baseline_test_sec: float | None = Field(default=None, gt=0)
    observed_test_sec: float | None = Field(default=None, gt=0)
    blocker_summary: str = Field(..., min_length=5, max_length=300)
    evidence: str = Field(..., min_length=3, max_length=500)
    options: list[OptionTradeOff] = Field(..., min_length=2, max_length=3)
    recommended_option: Literal["A", "B", "C"]
    hitl_question: str = Field(..., min_length=5, max_length=200)
    resolution: HitlResolution | None = None

    @model_validator(mode="after")
    def check_invariants(self) -> "EscalationBrief":
        option_ids = {opt.option_id for opt in self.options}
        if len(option_ids) != len(self.options):
            raise ValueError("Option IDs must be unique.")
        if self.recommended_option not in option_ids:
            raise ValueError("recommended_option must exist in options.")

        if self.baseline_test_sec is not None and self.observed_test_sec is not None:
            limit = 2.0 * self.baseline_test_sec
            if self.trigger == TriggerCode.BUDGET_BREACH and self.observed_test_sec <= limit:
                raise ValueError("ESC-03 requires observed_test_sec > 2.0 * baseline.")

        blob = "\n".join([self.blocker_summary, self.evidence, self.hitl_question])
        if self.resolution is not None:
            blob = f"{blob}\n{self.resolution.directive}"
        for pat in FORBIDDEN_PATTERNS:
            if pat.search(blob):
                raise ValueError(f"Sanitization failed: {pat.pattern}")
        return self


def _parse_times(raw: str) -> tuple[float | None, float | None]:
    parts = [p.strip().rstrip("s") for p in raw.split("/")]
    if len(parts) != 2:
        return None, None
    try:
        return float(parts[0]), float(parts[1])
    except ValueError:
        return None, None


def parse_escalation_markdown(md_text: str) -> EscalationBrief:
    """Parse ESCALATION_BRIEF.md content into a validated EscalationBrief."""
    lines = [line.rstrip() for line in md_text.strip().splitlines()]
    if not lines:
        raise ValueError("Empty escalation brief.")

    header_m = _HEADER_RE.match(lines[0])
    if not header_m:
        raise ValueError("Invalid ESCALATION BRIEF header line.")
    cr_id, repo = header_m.group(1), header_m.group(2)

    meta: dict[str, str] = {}
    sections: dict[str, list[str]] = {}
    current_sec = ""
    in_fence = False

    for line in lines[1:]:
        if line.startswith("```") or line.startswith("~~~"):
            in_fence = not in_fence
            if current_sec:
                sections.setdefault(current_sec, []).append(line)
            continue
        if not in_fence and line.startswith("## "):
            current_sec = line[3:].strip()
            sections.setdefault(current_sec, [])
            continue
        if not current_sec:
            m_meta = _META_RE.match(line)
            if m_meta:
                meta[m_meta.group(1)] = m_meta.group(2).strip()
        else:
            sections[current_sec].append(line)

    base_sec, obs_sec = _parse_times(meta.get("Baseline / Observed Test Time", ""))

    summary = "\n".join(sections.get("1. Blocker Summary", [])).strip()
    ev_lines = [
        ln for ln in sections.get("2. Evidence", [])
        if not (ln.startswith("```") or ln.startswith("~~~"))
    ]
    evidence = "\n".join(ev_lines).strip()
    question = "\n".join(sections.get("4. HITL Question", [])).strip()

    options: list[OptionTradeOff] = []
    rec_opt: str = "A"
    cur_opt: dict[str, str] | None = None

    for line in sections.get("3. Options & Trade-Offs", []):
        m_opt = _OPT_RE.match(line)
        if m_opt:
            if cur_opt is not None:
                options.append(OptionTradeOff(**cur_opt))  # type: ignore[arg-type]
            opt_id, title = m_opt.group(1), m_opt.group(2).strip()
            if "(Recommended)" in line:
                rec_opt = opt_id
            cur_opt = {"option_id": opt_id, "title": title, "impact": "", "risk": ""}
            continue
        m_sub = _SUB_RE.match(line)
        if m_sub and cur_opt is not None:
            cur_opt[m_sub.group(1).lower()] = m_sub.group(2).strip()

    if cur_opt is not None:
        options.append(OptionTradeOff(**cur_opt))  # type: ignore[arg-type]

    res_meta: dict[str, str] = {}
    for line in sections.get("5. HITL Resolution", []):
        m_res = _META_RE.match(line)
        if m_res:
            res_meta[m_res.group(1)] = m_res.group(2).strip()

    resolution: HitlResolution | None = None
    sel = res_meta.get("Selected Option", "")
    if sel and not sel.startswith("<"):
        promo_raw = res_meta.get("Promote to ADR", "false").lower()
        resolution = HitlResolution(
            selected_option=sel,  # type: ignore[arg-type]
            directive=res_meta.get("Directive", ""),
            promote_to_adr=(promo_raw == "true"),
        )

    return EscalationBrief(
        cr_id=cr_id,
        repo=repo,
        hat=HatRole(meta.get("Hat", "")),
        trigger=TriggerCode(meta.get("Trigger", "")),
        baseline_test_sec=base_sec,
        observed_test_sec=obs_sec,
        blocker_summary=summary,
        evidence=evidence,
        options=options,
        recommended_option=rec_opt,  # type: ignore[arg-type]
        hitl_question=question,
        resolution=resolution,
    )
