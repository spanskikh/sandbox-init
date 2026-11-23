# Target: src/sandbox_init/release_audit.py
"""CR-028 dev-log artifact: pre-release audit CLI, CAPA-009 gate & Ollama warmup."""

from __future__ import annotations

CR_ID = "CR-028"
FEATURES = ("FEAT-001", "FEAT-002")
CAPA_CONTROLS = ("CAPA-007", "CAPA-009", "CAPA-010", "CAPA-011", "CAPA-012")
DELIVERED_ARTIFACTS = (
    "src/sandbox_init/release_audit.py",
    "scripts/run_release_audit.sh",
    "src/sandbox_init/topology.py",
    "scripts/run_integration.sh",
    "scripts/run_supervisor_chain.sh",
    "scripts/sanitize_sbom.sh",
    "tests/test_release_audit.py",
    "tests/test_topology.py",
)
