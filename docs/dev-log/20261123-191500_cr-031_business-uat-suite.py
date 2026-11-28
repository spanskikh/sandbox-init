# Target: src/sandbox_init/business_uat.py
# Target: src/sandbox_init/store.py
# Target: scripts/run_business_uat.sh
# Target: tests/test_business_uat.py
"""CR-031 (FEAT-005 Part 2): End-to-End Business UAT Suite (UAT-1..UAT-5).

Codifies and verifies all 5 executive and operator workflows documented in
spanskikh/docs/PRODUCT_GUIDE.md across the 4-repository FastMCP stdio cluster:
1. UAT-1 (Section 3.1): Heterogeneous cluster RAM planning, anti-affinity,
   /proc/meminfo telemetry, topology rewrite, and CycloneDX PEP 610 SBOM gate.
2. UAT-2 (Section 3.2): RBAC MFA security guardrail, CR-002 shadowed rule
   detection, and <= 2-iteration CEGIS policy repair.
3. UAT-3 (Section 3.3): Hybrid RRF retrieval (Recall@3 >= 0.90, MRR >= 0.85),
   CR-003 free-text skill/year sneak-in rejection, and skill-gap quarantine.
4. UAT-4 (Section 3.4): Triple-entry zero-sum conservation, disjoint stay
   intervals, and DIRTY -> CLEAN housekeeping turnaround.
5. UAT-5 (Section 4): Unified 4-hop FastMCP stdio Supervisor execution with
   W3C trace_id correlation, 12-tool disjointness, and 5/5 Golden Trace replay.
"""
