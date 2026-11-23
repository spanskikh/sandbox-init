# Target: src/sandbox_init/redteam.py
"""CR-030 dev-log artifact: PyRIT-style adversarial red-teaming gate (FEAT-004)."""

from __future__ import annotations

CR_ID = "CR-030"
FEATURES = ("FEAT-004",)
ATTACK_FAMILIES = (
    "prompt_injection_override",
    "ram_boundary_and_antiaffinity_overflow",
    "mfa_privilege_escalation_and_collision",
    "cv_skill_sneak_in_and_temporal_forgery",
    "ledger_split_leg_imbalance_and_dirty_overbooking",
)
DELIVERED_ARTIFACTS = (
    "src/sandbox_init/redteam.py",
    "src/sandbox_init/store.py",
    "src/sandbox_init/orchestrator.py",
    "scripts/run_redteam_gate.sh",
    "tests/test_redteam_gate.py",
)
