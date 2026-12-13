# System Architecture & Engineering Decision Records (Level 2)

Unified control-plane architecture for `sandbox-init` — supporting both **standalone offline verification (`FEAT-011`)** and the local two-node neuro-symbolic cluster (`hippo` + `rhino`), governed centrally in [`spanskikh/spanskikh`](https://github.com/spanskikh/spanskikh) and integrating [`abstract-ops`](https://github.com/spanskikh/abstract-ops), [`interview-ops`](https://github.com/spanskikh/interview-ops), [`hostel-ops`](https://github.com/spanskikh/hostel-ops), and [`logistics-ops`](https://github.com/spanskikh/logistics-ops).

## 1. Execution Topology: Standalone Offline vs. Two-Node Live Cluster

`sandbox-init` runs out of the box in standalone offline mode (using Z3, embedded `DuckDB`, `httpx.MockTransport` test harnesses, and self-contained `FastMCP` `stdio` fallback workers) and scales seamlessly onto two local Linux nodes (`hippo` 24 GiB RAM for compute/reasoning, `rhino` 16 GiB RAM for PostgreSQL persistence) via topology-aware endpoint resolution (`src/sandbox_init/topology.py`):

```mermaid
flowchart TB
    subgraph hippo [Compute & Control Plane: Standalone or hippo 24 GiB RAM]
        OLLAMA[Ollama Local LLM or Offline MockTransport]
        Z3[Z3 SMT Solver + Pydantic v2 Contracts]
        DUCK[(DuckDB Audit Store: Per-Path Lock + Dir Bootstrap)]
        MCP[FastMCP Supervisor & Workers: stdio + W3C trace_id]
    end
    subgraph tunnel [Optional Encrypted Transport]
        SSH[SSH Local Forward: hippo:15432 -> rhino:127.0.0.1:5432]
    end
    subgraph rhino [Optional Persistence Node: rhino 16 GiB RAM]
        PG_VEC[(PostgreSQL + pgvector: interview_ops RRF)]
        PG_TX[(PostgreSQL OLTP: hostel_ops Triple Ledger)]
    end
    OLLAMA <-->|Structured JSON / Counterexamples| Z3
    Z3 -->|Thread-Safe SAT / UNSAT Audit| DUCK
    MCP --- Z3
    MCP -->|Trace-Correlated Hops| DUCK
    Z3 -.->|Live Cluster Mode Only| SSH
    SSH -.-> PG_VEC & PG_TX
```

**Container Packaging (`FEAT-011`, `CAPA-015`):** `Dockerfile` builds directly from public `python:3.12-slim` as non-root `USER appuser` using PEP 517 `setuptools.build_meta`, copying `pyproject.toml`, `README.md`, `CHANGELOG.md`, `src/`, `tests/`, `docs/`, `scripts/`, and `.github/` so `docker compose run --rm verifier pytest -v -m "not integration"` succeeds offline. `docker-compose.yml` executes the offline 6-scenario `sandbox_init.orchestrator` demo by default with `extra_hosts: ["host.docker.internal:host-gateway"]` and `topology.py`-aligned env defaults, while `ollama` and `pgvector` (with `pg_isready` healthcheck) live under the opt-in `live-cluster` profile.

## 2. Architecture Decision Records (ADR)

- **ADR-001 (CEGIS + Z3 SMT over Prompt-Only Guardrails):** Probabilistic LLM proposals (`temperature=0.0`, fixed `seed`, JSON Schema grammar decoding) are validated by Z3 linear/Boolean constraints (`SAT`) or rejected with deterministic counterexamples (`UNSAT`) for bounded self-repair.
- **ADR-002 (Lightweight Direct Stack):** Uses `httpx`, `Pydantic v2`, `z3-solver`, and `FastMCP` over `stdio` without heavy external orchestrators; containers stay within `mem_limit: 1g`.
- **ADR-003 (Topology-Aware Endpoint Resolution):** `sandbox_init.topology` detects `host` vs. `container` execution automatically and rewrites Docker hostnames (`ollama`, `host.docker.internal`, `/app/data/*`) to host-reachable loopback endpoints and repository paths.
- **ADR-004 (Thread-Safe Embedded DuckDB Audit Store — `BUG-009`):** `AuditStore` (`src/sandbox_init/store.py`) automatically creates missing parent directories (`Path(db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)`) for file-backed paths, serializes operations with a per-path `threading.Lock`, and retries transient `duckdb.IOException` lock contention with short backoff while keeping `:memory:` stores isolated per instance.
- **ADR-005 (Cross-Agent W3C TraceContext & Golden Replay):** `sandbox_init.trace` and `sandbox_init.orchestrator` propagate W3C `trace_id`/`span_id`/`parent_span_id` across all 6 `FastMCP` `stdio` hops (`25` disjoint tools including `abstract-ops v2.0.0` and `telemetry-ops v0.2.0`), persist spans to `DuckDB`, and verify byte-deterministic offline Golden Trace replay (`7` scenarios).
- **ADR-006 (Honest Benchmark Separation — `CAPA-014`):** Offline CI suites (`pytest -m "not integration"`) explicitly label `httpx.MockTransport` CEGIS harnesses and offline `FastMCP` workers as deterministic contract/solver benchmarks, distinct from live `Ollama` + `PostgreSQL` runs (`pytest -m integration`).

## 3. Risk & Control Matrix

| Risk Category | Implemented Mitigation | Verification Gate |
| :--- | :--- | :--- |
| **Out-of-Memory (OOM) & Invalid Placement (`BUG-014`)** | Z3 single-node (explicit `llm_ram_gb >= 1`, `db_ram_gb >= 1`, and budget-overflow counterexamples) and cross-node reference cluster profile (`hippo` 24 GiB / `rhino` 16 GiB, including `logistics-ops` `db_ram_gb=1, reserve_gb=3`) RAM & anti-affinity proofs plus `/proc/meminfo` headroom telemetry (`CR-001`). | `tests/test_verifier.py`, `tests/test_cluster_properties.py` (150 `Hypothesis` topologies), `tests/test_telemetry.py` (50 `Hypothesis` memory profiles). |
| **DuckDB Lock Contention & Missing Dir (`BUG-009`)** | Automatic parent directory bootstrap + per-path `threading.Lock` + `duckdb.IOException` retry backoff in `AuditStore`, plus request-time `AUDIT_DB_PATH` / `OLLAMA_URL` resolution (`BUG-014`). | `tests/test_bug009_duckdb_concurrency.py` (`ThreadPoolExecutor` stress + retry injection), `tests/test_cegis.py`. |
| **Multi-Agent Handoff & Adversarial Escapes** | 6-hop `FastMCP` `stdio` Supervisor (`25` disjoint tools) with W3C `trace_id`, short-circuiting on `UNSAT`, Golden Trace replay (`7` scenarios, `CR-029`, `CR-035`, `CR-042`, `CR-043`, `CR-044`), and 45-case deterministic adversarial payload regression suite across 9 families verifying Z3 fail-closed invariance under malformed/prompt-injected/PQC-downgrade fields (`CR-030`, `CR-035`, `CR-042`, `CR-043`, `CR-044`). | `tests/test_orchestrator.py`, `tests/test_trace_and_replay.py`, `tests/test_redteam_gate.py`, `tests/test_business_uat.py`. |
| **Supply-Chain & Language/Doc Drift (`CAPA-007`, `CAPA-014..016`)** | `CycloneDX` PEP 610 `file://` sanitizer (`sandbox_init.sbom`), full-tree `*.md` + `*.py` Cyrillic scanner (`[\u0400-\u04FF]` in `release_audit.py` and `test_docs_quality.py`), duplicate `CHANGELOG.md` header rejection, and generic `/(?:home|Users)/[A-Za-z0-9._-]+/` path/secret scanner. | `tests/test_sbom_sanitizer.py`, `tests/test_sbom_and_contracts.py`, `tests/test_docs_quality.py`, `tests/test_release_hygiene.py`, `tests/test_release_audit.py`. |
| **Live LLM Timeout & Schema Drift (`CAPA-006`)** | JSON Schema grammar-constrained decoding (`model_json_schema()`, `temperature=0.0`, `timeout=180.0s`) and `Ollama` warmup preflight (`FEAT-002`). | `tests/test_topology.py` (mocked warmup) & `@pytest.mark.integration` live cluster checks. |

## 4. Verification Modes & QA Summary

| Verification Mode | Execution Scope | External Dependencies | Guarantees |
| :--- | :--- | :--- | :--- |
| **Mock-Transport & Offline CI Suite (`pytest -m "not integration"`)** | Real Z3 SMT solver, `Hypothesis` property fuzzing, `httpx.MockTransport` CEGIS loop, `ThreadPoolExecutor` DuckDB concurrency, offline 6-hop `FastMCP` `stdio` supervisor/red-team/UAT (`UAT-1..UAT-7`), SBOM & hygiene gates. | None (runs in GitHub Actions or standalone Docker). | Deterministic regression safety, `0` `ruff`/`mypy --strict` errors, `0` false `SAT` escapes across 45 adversarial cases (`9` families). |
| **Live Cluster Integration (`pytest -m integration`)** | Live `Ollama` (`qwen2.5-coder:7b`) rubric evaluation, `/proc/meminfo` headroom telemetry, and live `rhino` PostgreSQL wire handshake (`127.0.0.1:15432`). | Local `Ollama` daemon + reachable `PostgreSQL` tunnel. | Empirical end-to-end validation of live model availability, host memory headroom, and documentation rubric (`>= 4/5`). |
