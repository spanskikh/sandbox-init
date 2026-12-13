# sandbox-init — Neuro-Symbolic Cluster Control Plane & AI QA Harness

> **Change Management:** See [`CHANGELOG.md`](CHANGELOG.md) for formal Change Requests (`CR`), defect fixes (`BUG`), preventive actions (`CAPA`), and verification evidence.

## Business Overview

Engineering teams running local LLMs, vector stores, and transactional databases on modest hardware face three recurring operational risks: out-of-memory (OOM) outages from invalid workload placement, unverified multi-agent handoffs that allow unsafe proposals to mutate state, and leaky supply-chain artifacts (`CycloneDX` SBOMs exposing local build paths).

`sandbox-init` solves these problems deterministically with **zero paid cloud API dependencies**:
- **Formal Capacity Governance (`Z3` + `Pydantic v2`):** Mathematically proves single-node (configurable `total_budget_gb`) and cross-node reference cluster profile (`hippo` 24 GiB + `rhino` 16 GiB) RAM allocations (`SAT` / `UNSAT` with counterexamples) before deployment.
- **Multi-Agent Verification Supervisor (`FastMCP` `stdio`):** Orchestrates 6-hop neuro-symbolic checks across cluster capacity plus five reference portfolio domain workers (RBAC & PQC CBOM policy compliance in `abstract-ops v2.0.0`, grounded CV fact-checking, triple-entry hospitality accounting, 3-node logistics slotting/customs/routing, and AIoT cold-chain telemetry — `25` disjoint FastMCP tools) with W3C `trace_id` correlation and offline Golden Trace replay (`7` scenarios).
- **Adversarial, Compliance Pack & Supply-Chain Readiness (`v1.0.0` + `CR-044`):** Executes a 45-case deterministic adversarial payload regression suite across 9 attack families (including Family 9 `pqc_downgrade_and_cbom_spoofing`) verifying Z3 fail-closed invariance under malformed/prompt-injected fields (`0` false `SAT` escapes), a 7-scenario Business UAT suite (`UAT-1..UAT-7`), version-aware SDLC, compliance-dossier, and 7-pillar goal-traceability audits (`sandbox_init.release_audit --check-sdlc --check-compliance-doc --check-goals`, `abstract-ops == 2.0.0`, `telemetry-ops == 0.2.0`), tamper-evident SHA-256 Release Evidence Bundles (`sandbox_init.compliance_pack`, `./scripts/run_compliance_pack.sh`), and deterministic `CycloneDX` PEP 610 `file://` SBOM sanitization across all 6 product repos.
- **Thread-Safe Local Telemetry (`DuckDB`):** Persists verification verdicts, host `/proc/meminfo` headroom snapshots, orchestration spans, and adversarial regression audits with automatic parent directory bootstrap and per-path locking (`BUG-009`).

## Goal-Traceability Matrix

| Explicit Business & Technical Goals | Implicit Constraints & Non-Claims | Success Criteria (Exit Gates) | Risks & Mitigations | Tests & Metrics |
| :--- | :--- | :--- | :--- | :--- |
| **Prevent OOM crashes & unsafe multi-agent state handoffs** for platform engineers and AI QA leads by proving node RAM + anti-affinity invariants (`Z3`) and gating 6-hop `FastMCP` orchestration (`25` disjoint tools). | **Local-first, zero paid cloud APIs at runtime;** `hippo` `24 GiB` (`>= 4 GiB` reserve) / `rhino` `16 GiB` (`>= 3 GiB` reserve), Docker `mem_limit: 1g`. **Non-Claims:** offline `MockTransport` verifies solver/plumbing (not live LLM accuracy); compliance bundles provide engineering readiness evidence, not legal certification. | `0` false `SAT` escapes across `45/45` adversarial payloads (`9` families); `7/7` Golden Trace replays (`0` mismatches); `7/7` Business UATs; `0` `ruff`/`mypy --strict`/release-audit violations across all 7 repos (`abstract-ops v2.0.0`, `telemetry-ops v0.2.0`); deterministic two-run `CycloneDX` SBOM with `0` `/home/` leaks. | **OOM / negative-overflow diagnostics** -> Z3 `< 1` & budget proofs; **DuckDB lock collisions** -> per-path `threading.Lock` + backoff; **Adversarial & PQC CBOM bypass** -> fail-closed 6-hop Z3 gate; **Evidence tampering** -> canonical SHA-256 bundle verifier. | `113` offline + `4` live tests (`tests/test_verifier.py`, `test_cluster_properties.py`, `test_orchestrator.py`, `test_redteam_gate.py`, `test_business_uat.py`, `test_release_audit.py`, `test_compliance_pack.py`), `200` `Hypothesis` cases, `0` escapes. |

## External Demo Scenarios

### Demo Track A: Business / Hiring Manager

**Goal (60–120 seconds, zero paid API keys):** Confirm that an AI-assisted infrastructure planner cannot trigger out-of-memory outages, allow unverified multi-agent proposals through a pipeline, or ship tampered compliance evidence.

1. **What fails without this gate:** An LLM deployment assistant suggests placing a `10 GiB` model and `4 GiB` database onto a `16 GiB` node (violating the `3 GiB` OS reserve) or lets a malicious downstream proposal skip verification, causing production downtime and audit failures.
2. **Run one self-contained offline check:** Execute `docker compose up --build` (or `.venv/bin/python -m sandbox_init.orchestrator --scenario all --format summary`).
3. **Inspect deterministic business evidence:** The runner prints `7/7` scenarios (`1` valid plan approved as `SAT`; `6` unsafe capacity, policy, hallucination, ledger, logistics, and cold-chain proposals blocked fail-closed as `UNSAT` with exact counterexamples and correlated trace IDs). Next, run `./scripts/run_business_uat.sh --scenario all --format summary` and `./scripts/run_redteam_gate.sh --format summary` to confirm `7/7` stakeholder workflows pass (including post-quantum crypto CBOM readiness) and `45/45` simulated attacks across `9` families are blocked with `0` escapes—delivering auditable risk reduction at zero cloud inference cost.

### Demo Track B: Technical / Systems Architect

Reproduce the full neuro-symbolic verification stack (`Z3`, `FastMCP` `stdio`, Golden Trace replay, adversarial corpus, pre-release SDLC/goal-traceability audit, and SHA-256 compliance bundle tamper check) offline:

```bash
# 1. Verify 6-hop FastMCP stdio orchestration (25 tools), W3C trace_id, and Golden Replay
PYTHONPATH=src .venv/bin/python -m sandbox_init.orchestrator --scenario all --strict-exit --format summary

# 2. Execute the 45-case deterministic adversarial suite (9 families) & 7-scenario Business UAT
./scripts/run_redteam_gate.sh --format summary
./scripts/run_business_uat.sh --scenario all --format summary

# 3. Run the cluster SDLC, compliance-dossier & 7-pillar goal-traceability audit
PYTHONPATH=src .venv/bin/python -m sandbox_init.release_audit \
  --all-repos --projects-root .. --target-version 1.0.0 \
  --check-sdlc --require-symlinks --check-compliance-doc --check-goals --format summary

# 4. Generate and verify a tamper-evident SHA-256 Release Evidence Bundle
PYTHONPATH=src .venv/bin/python -m sandbox_init.compliance_pack \
  --generate-bundle --projects-root .. --target-version 1.0.0 \
  --output logs/release-evidence-v1.0.0.json --format summary
PYTHONPATH=src .venv/bin/python -m sandbox_init.compliance_pack \
  --verify-bundle logs/release-evidence-v1.0.0.json --format summary
```

## Quick Input -> Output Example (`Z3` Verifier)

```python
from sandbox_init.contracts import AllocationProposal
from sandbox_init.verifier import verify_allocation

bad = AllocationProposal(node="rhino", llm_ram_gb=10, db_ram_gb=4, total_budget_gb=16)
print(verify_allocation(bad).model_dump(exclude={"proposal"}))
# {'status': 'UNSAT', 'slack_gb': None, 'counterexample': 'Budget exceeded by 2 GiB (limit=16 GiB)'}

ok = AllocationProposal(node="rhino", llm_ram_gb=8, db_ram_gb=4, total_budget_gb=16)
print(verify_allocation(ok).model_dump(exclude={"proposal"}))
# {'status': 'SAT', 'slack_gb': 0, 'counterexample': None}
```

## Standalone Offline Quickstart & Demo (`FEAT-011`)

Run the full 6-scenario neuro-symbolic verification demo immediately with **no paid API keys, no Ollama daemon, and no external PostgreSQL cluster**:

### Option A — Local Python Virtual Environment
```bash
# Install package and verification toolchain
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# Run standalone offline 5-hop FastMCP + Z3 demo (6 scenarios: 1 SAT + 5 UNSAT)
PYTHONPATH=src .venv/bin/python -m sandbox_init.orchestrator --scenario all --format summary

# Run offline QA verification gates (logged to logs/)
./scripts/run_logged.sh qa_ruff -- .venv/bin/ruff check src tests
./scripts/run_logged.sh qa_mypy -- .venv/bin/mypy src tests --strict
./scripts/run_logged.sh qa_pytest -- .venv/bin/pytest -v -m "not integration"
```

### Option B — Standalone Docker Compose (`python:3.12-slim`, Non-Root `appuser`)
```bash
# Build and execute the self-contained offline 6-scenario Z3/FastMCP demo
docker compose up --build

# Run the offline unit, property, MCP contract, and hygiene test suite in Docker
docker compose run --rm verifier pytest -v -m "not integration"

# Optional: start local Ollama + pgvector containers for live cluster runs
docker compose --profile live-cluster up -d
```

## Environment Variables

| Variable | Default (Host / Container) | Required | Purpose |
| :--- | :--- | :--- | :--- |
| `AUDIT_DB_PATH` | `<repo>/data/audit.duckdb` / `/app/data/audit.duckdb` | Optional | File path (or `:memory:`) for the embedded `DuckDB` audit log; parent directories are created automatically (`BUG-009`). |
| `CLUSTER_TOPOLOGY` | Auto-detected (`host` or `container`) | Optional | Explicit topology override (`host` rewrites container hostnames like `ollama` and `/app/data/*` to host-local equivalents). |
| `OLLAMA_URL` / `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` / `http://ollama:11434` | Live LLM only | Local `Ollama` HTTP endpoint used by `synthesize_valid_allocation`, warmup preflight, and `@pytest.mark.integration` rubric checks. |
| `OLLAMA_MODEL` | `qwen2.5-coder:7b` | Live LLM only | Local `Ollama` model tag for CEGIS synthesis (`temperature=0.0`, JSON Schema grammar-constrained decoding). |
| `CLUSTER_PG_HOST` | `127.0.0.1` / `host.docker.internal` | Live cluster only | PostgreSQL host (or SSH tunnel endpoint) for live cluster wire-handshake smoke checks. |
| `CLUSTER_PG_PORT` | `15432` | Live cluster only | PostgreSQL port used by topology resolution and live integration tests. |
| `POSTGRES_DSN` | `postgresql://dev:devpass@<pg_host>:<pg_port>/interview_ops` | Live cluster only | Target PostgreSQL + `pgvector` DSN exported by `sandbox_init.topology`. |
| `HOSTEL_PG_DSN` | `postgresql://dev:devpass@<pg_host>:<pg_port>/hostel_ops` | Live cluster only | Target PostgreSQL OLTP DSN exported by `sandbox_init.topology`. |
| `MIN_HEADROOM_GB` | `4.0` | Optional | Minimum available host RAM headroom (GiB) enforced by `/proc/meminfo` live smoke checks. |
| `PYTHON_BIN` | `.venv/bin/python` -> `python3` -> `python` | Optional | Interpreter override for POSIX wrapper scripts (`scripts/run_*.sh`, `CAPA-010`). |

## Verification Scope: Mock-Transport CI Benchmarks vs. Live LLM Runs

To keep quality claims auditable (`CAPA-014`), `sandbox-init` strictly separates offline deterministic verification from live LLM/database integration runs:

| Suite / Mode | Command | LLM / Network Dependency | What Is Proven |
| :--- | :--- | :--- | :--- |
| **Offline CI & Unit/Contract Gate** | `.venv/bin/pytest -v -m "not integration"` | **None** (`httpx.MockTransport` for CEGIS tests; offline `FastMCP` `stdio` workers for supervisor/adversarial/UAT) | Real Z3 SMT proofs (`SAT`/`UNSAT`), 200 `Hypothesis` property cases (150 cluster topologies + 50 memory telemetry profiles), thread-safe `DuckDB` concurrency (`BUG-009`), JSON-RPC `FastMCP` schemas, Golden Trace determinism (`6/6`), 30/30 deterministic adversarial blocks, and `CycloneDX` SBOM hygiene. |
| **Live Cluster & LLM Integration Gate** | `./scripts/run_integration.sh` (`pytest -v -m integration`) | **Live local `Ollama` + `PostgreSQL`** (`hippo` + `rhino` tunnel) | Live PostgreSQL v3 wire handshake, live `Ollama` model availability and `/proc/meminfo` headroom persistence, and grammar-constrained live LLM-as-a-Judge documentation rubric (`>= 4/5`). Live latency and CEGIS convergence depend on host CPU/RAM. |

## Verification Loop Architecture

```mermaid
flowchart LR
    LLM[Ollama / MockTransport Proposal] -->|JSON Schema Proposal| PYD[Pydantic v2 Contract]
    PYD -->|Linear & Boolean Constraints| Z3[Z3 SMT Solver]
    Z3 -->|SAT: Valid Plan| DUCK[(DuckDB Audit Log)]
    Z3 -->|UNSAT + Counterexample| LLM
    HYP[Hypothesis Property Tests] -.->|200 Property Cases| Z3
```

## Formal Invariants (Z3 — Reference Cluster Profile)

- **Node Memory Budgets (`hippo` / `rhino` reference profile):** `h_llm + h_db + h_res <= 24 GiB` (`h_res >= 4 GiB`) and `r_llm + r_db + r_res <= 16 GiB` (`r_res >= 3 GiB`).
- **Anti-Affinity on `rhino`:** `Implies(r_llm > 6, r_db <= 4)` — prevents OOM when co-locating database and model workloads.
- **Dev Headroom:** Guarantees at least one node retains `>= 4 GiB` free RAM for builds and test suites.

## MCP Tools (`FastMCP` / `stdio`)

- `check_cluster_allocation` — Validates single-node RAM allocation via Z3 and logs verdict to `DuckDB`.
- `check_cluster_plan` — Cross-node formal verification of the `hippo` + `rhino` reference cluster profile.
- `synthesize_valid_allocation` — Bounded CEGIS loop (`Ollama` + Z3) synthesizing a valid cluster placement.
- `record_node_memory_telemetry` — Parses `/proc/meminfo`, checks headroom budget, and logs snapshot to `DuckDB`.

## Additional Operational Scripts

```bash
# Host/Docker topology-aware live cluster integration runner (CR-024)
./scripts/run_integration.sh --dry-run

# Cross-repo FastMCP stdio Supervisor/Worker Z3 chain (CR-025)
./scripts/run_supervisor_chain.sh --scenario all --format summary

# 30-case deterministic adversarial payload regression suite (CR-030 / CR-035)
./scripts/run_redteam_gate.sh --format summary

# End-to-End Business UAT suite UAT-1..UAT-6 (CR-031 / CR-035)
./scripts/run_business_uat.sh --scenario all --format summary

# Shared CycloneDX PEP 610 file:// SBOM sanitizer CLI (CR-026 / CAPA-007)
./scripts/sanitize_sbom.sh --dry-run
```

## Cluster Repository Map & Governance (Single Source of Truth)

- **System Design & ADRs:** [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — Standalone & two-node reference topology, ADRs, risk matrix, and verification scope.
- **Engineering Profile Dossier:** [`docs/ENGINEERING_PROFILE.md`](docs/ENGINEERING_PROFILE.md) — Standardized 5-section competence, stack, process, and QA metrics specification.
- **Reference Domain 1 — Policy & Compliance Auditor:** [`spanskikh/abstract-ops`](https://github.com/spanskikh/abstract-ops) — Formal Z3 verification of RBAC/underwriting rule-sets via CEGIS.
- **Reference Domain 2 — Grounded Hybrid RAG & Fact-Checker:** [`spanskikh/interview-ops`](https://github.com/spanskikh/interview-ops) — `pgvector` + `tsvector` RRF search with Z3 SSOT anti-hallucination gate.
- **Reference Domain 3 — Triple-Entry Transactional Ledger:** [`spanskikh/hostel-ops`](https://github.com/spanskikh/hostel-ops) — Triple-entry accounting, anti-overbooking, and housekeeping state machine.
- **Reference Domain 4 — Cross-Border Logistics & Fulfillment Verifier:** [`spanskikh/logistics-ops`](https://github.com/spanskikh/logistics-ops) — Warehouse slotting, HS/TARIC customs compliance, 320-PUDO multi-carrier routing, and 14-state order FSM.

Cluster-wide engineering standards, release roadmaps, and CAPA records are maintained centrally in [`spanskikh/spanskikh`](https://github.com/spanskikh/spanskikh) (`CAPA-004` / `CR-020`):
- [Engineering & AI-Assisted Development Process (`DEVPROCESS.md`)](https://github.com/spanskikh/spanskikh/blob/main/DEVPROCESS.md)
- [Cluster Release Roadmap (`RELEASES.md`)](https://github.com/spanskikh/spanskikh/blob/main/RELEASES.md)
- [Defects & CAPA Registry (`docs/DEFECTS_AND_CAPA.md`)](https://github.com/spanskikh/spanskikh/blob/main/docs/DEFECTS_AND_CAPA.md)
- [Release Retrospectives & Refinements (`docs/releases/`)](https://github.com/spanskikh/spanskikh/tree/main/docs/releases)
