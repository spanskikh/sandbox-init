# Audit Report: sandbox-init (sandbox-init-audit-report-20261129-083920-236797.md)

## Perspective 1: Prospective End-User / Integrator (Zero-Knowledge Onboarding)

### 1. The 30-Second Value Test

- **[Severity: Major]**
- **Location:** `README.md` (`# sandbox-init — Neuro-Symbolic Cluster Control Plane & AI QA Harness`, `## Business Overview`, `## Standalone Offline Quickstart & Demo (FEAT-011)`)
- **Finding:** `README.md` opens with a concrete problem statement and a 10-line Python verifier snippet, but clarity breaks down immediately because three unrelated scopes are conflated into a single product identity: (1) a RAM capacity validator, (2) a multi-agent portfolio supervisor spanning unrelated domains, and (3) an internal governance/SDLC compliance auditor. Exact breakdowns:
  - *"Orchestrates 4-hop neuro-symbolic checks across cluster capacity plus three reference portfolio domain workers (RBAC policy compliance, grounded CV fact-checking, and triple-entry hospitality accounting) with W3C `trace_id` correlation and offline Golden Trace replay."* — A prospective integrator cannot tell why a cluster capacity tool embeds CV fact-checking and hospitality accounting or what real-world workflow it actually replaces.
  - *"frozen SDLC & compliance-dossier audits (`sandbox_init.release_audit --check-sdlc --check-compliance-doc`), tamper-evident SHA-256 Release Evidence Bundles (`sandbox_init.compliance_pack`, `./scripts/run_compliance_pack.sh`)"* — Mixes internal personal-repo governance identifiers (`FEAT-011`, `BUG-009`, `CAPA-004`, `CAPA-014`, `CR-024..031`) directly into user-facing headings and value propositions without defining them.
  - No section shows how an integrator supplies their own cluster topology, custom workloads, or external MCP client configuration (as opposed to executing hardcoded demo scenarios).
- **Minimal Fix:** Narrow `README.md` to one clear end-user identity (e.g., local capacity-verification MCP server + SBOM hygiene CLI), remove internal `CR`/`BUG`/`CAPA`/`FEAT` jargon from user-facing sections, move portfolio demo orchestration into a clearly labeled `Examples` section, and document a concrete user-provided input -> action -> output workflow.

- **[Severity: Major]**
- **Location:** `README.md` (`## Business Overview`, `## Formal Invariants (Z3 — Reference Cluster Profile)`) vs. `src/sandbox_init/contracts.py` (`AllocationProposal`, `NodeMemorySnapshot`) and `src/sandbox_init/verifier.py` (`verify_cluster_plan`)
- **Finding:** `README.md` frames `hippo` and `rhino` as a customizable example—*"Mathematically proves single-node (configurable `total_budget_gb`) and cross-node reference cluster profile (`hippo` 24 GiB + `rhino` 16 GiB) RAM allocations"*—implying users can plug in their own nodes. In code, `AllocationProposal.node` and `NodeMemorySnapshot.node` hardcode `Literal["hippo", "rhino"]`, and `verify_cluster_plan` hardcodes `HIPPO_MAX_RAM_GB = 24` and `RHINO_MAX_RAM_GB = 16`. Any user passing their own hostname (e.g., `node="worker-01"`) fails immediately with a Pydantic `ValidationError`.
- **Minimal Fix:** Change `node` in `AllocationProposal` and `NodeMemorySnapshot` to a validated non-empty string (`str = Field(min_length=1, max_length=64)`), parameterize node budgets/reserves in `verify_cluster_plan` with `hippo`/`rhino` defaults, and document custom-node usage in `README.md`.

### 2. Clean-Slate Reproducibility

- **[Severity: Critical]**
- **Location:** `README.md` (`## Business Overview`), `CHANGELOG.md` (`## [1.0.0]`), `docs/ENGINEERING_PROFILE.md` (`## 5. Test Approach, Tools, Environment & Metrics`)
- **Finding:** The advertised `v1.0.0` compliance pack (`src/sandbox_init/compliance_pack.py`, `scripts/run_compliance_pack.sh`, `tests/test_compliance_pack.py`) is completely absent from the repository despite `pyproject.toml` declaring `version = "1.0.0"`. Executing `python -m sandbox_init.compliance_pack` or `./scripts/run_compliance_pack.sh` fails immediately with `ModuleNotFoundError` / `No such file or directory`.
- **Minimal Fix:** Either commit the missing `compliance_pack.py`, `run_compliance_pack.sh`, and `test_compliance_pack.py` artifacts and verify them in CI, or strip all `v1.0.0` / `CR-034` compliance-pack claims from `README.md`, `CHANGELOG.md`, and `docs/ENGINEERING_PROFILE.md`.

- **[Severity: Critical]**
- **Location:** `Dockerfile`, `docker-compose.yml` (`services.verifier`), `README.md` (`## Standalone Offline Quickstart & Demo` Option B), `src/sandbox_init/business_uat.py` (`_run_uat_1_capacity_and_sbom`), `tests/test_topology.py` (`test_run_integration_script_dry_run`)
- **Finding:** The documented Docker offline test command (`docker compose run --rm verifier pytest -v -m "not integration"`) deterministically fails 4 tests inside a container:
  1. `business_uat.py::_run_uat_1_capacity_and_sbom` calls `build_topology_env(env={"OLLAMA_URL": "http://ollama:11434"}, repo_root=DEFAULT_REPO_ROOT)` without `in_container=False` or `CLUSTER_TOPOLOGY="host"`. Inside Docker, `Path("/.dockerenv").exists()` forces `mode="container"`, leaving `OLLAMA_URL` unrewritten as `http://ollama:11434`; `topo_ok = "127.0.0.1" in ...` evaluates to `False`, breaking all 3 tests in `tests/test_business_uat.py`.
  2. `tests/test_topology.py::test_run_integration_script_dry_run` invokes `scripts/run_integration.sh --dry-run` without setting `CLUSTER_TOPOLOGY=host` and asserts `"CLUSTER_TOPOLOGY=host"` and `"OLLAMA_URL=http://127.0.0.1:11434"`, which fails whenever `/.dockerenv` exists.
- **Minimal Fix:** Pass `in_container=False` in `_run_uat_1_capacity_and_sbom` and set `"CLUSTER_TOPOLOGY": "host"` in `test_run_integration_script_dry_run`'s subprocess `env` (or pass `--mode host`), and add a Docker-based `pytest -v -m "not integration"` check to `.github/workflows/ci.yml`.

- **[Severity: Critical]**
- **Location:** `.vscode/mcp.json` (`servers.neuro-symbolic-verifier`) and `docker-compose.yml` (`services.verifier`, `services.mcp-server`)
- **Finding:** `.vscode/mcp.json` launches `docker compose -f ${workspaceFolder}/docker-compose.yml run -i -T --rm ... verifier` expecting a `FastMCP` `stdio` JSON-RPC server. However, `docker-compose.yml` overrides `verifier`'s `command` to `["python", "-m", "sandbox_init.orchestrator", "--scenario", "all", "--format", "summary"]`, while the actual MCP server is defined under a separate profiled service (`mcp-server`, `profiles: ["mcp"]`). Connecting VS Code / any MCP client using `.vscode/mcp.json` prints plain-text orchestrator summary lines to stdout and immediately terminates.
- **Minimal Fix:** Point `.vscode/mcp.json` at `--profile mcp run -i -T --rm ... mcp-server` (or override the entrypoint command to `python -m sandbox_init.server`) and add a test validating `.vscode/mcp.json` against `docker-compose.yml`.

- **[Severity: Major]**
- **Location:** `README.md` (`## Environment Variables`, `## Standalone Offline Quickstart & Demo` Option B), `docker-compose.yml` (`services.ollama`, `services.pgvector`), `src/sandbox_init/topology.py` (`DEFAULT_WARMUP_MODELS`), `scripts/run_integration.sh`
- **Finding:** Multiple live-cluster prerequisites required by code and scripts are omitted from documentation and compose setup:
  - `topology.py` (`DEFAULT_WARMUP_MODELS`) requires **both** `qwen2.5-coder:7b` and `nomic-embed-text` during `scripts/run_integration.sh`'s `--warmup-ollama` step, but `nomic-embed-text` is never mentioned in `README.md`, `docs/ARCHITECTURE.md`, or `docs/ENGINEERING_PROFILE.md`.
  - `docker compose --profile live-cluster up -d` starts an empty `ollama/ollama:latest` container without pulling either model and no `ollama pull` commands are documented.
  - `docker-compose.yml`'s `pgvector` service only initializes `POSTGRES_DB: interview_ops`, leaving the `hostel_ops` database referenced by `HOSTEL_PG_DSN` uncreated.
  - `scripts/run_integration.sh` hardcodes `.venv/bin/pytest -v -m integration` instead of `"${PYTHON_BIN}" -m pytest`, breaking in Docker or non-`.venv` installs despite resolving `PYTHON_BIN` earlier in the script.
- **Minimal Fix:** Document `ollama pull qwen2.5-coder:7b` and `ollama pull nomic-embed-text` in `README.md`, add a Postgres init script for `hostel_ops` (or document creating it), replace `.venv/bin/pytest` with `"${PYTHON_BIN}" -m pytest` in `scripts/run_integration.sh`, and update `docker-compose.yml` image tags from stale `sandbox-init:0.10.2` to `1.0.0`.

- **[Severity: Minor]**
- **Location:** `README.md` (`## Standalone Offline Quickstart & Demo`), `src/sandbox_init/telemetry.py` (`collect_memory_snapshot`), `scripts/run_logged.sh`, `scripts/publish_to_github.sh`
- **Finding:** Platform prerequisites are undocumented and one shipped script is broken:
  - `telemetry.py` hard-depends on Linux `/proc/meminfo` (fails with `FileNotFoundError` on macOS/Windows), and `scripts/run_logged.sh` relies on `bash` process substitution and GNU `date -Iseconds` (fails on BSD/macOS `date` or POSIX `sh`). Neither OS constraint is listed in `README.md` prerequisites, nor is the Debian/Ubuntu `python3.12-venv` OS package needed for `python3.12 -m venv .venv`.
  - `scripts/publish_to_github.sh` fails unconditionally (`ERROR: docs/ci/ci.yml not found`) because `docs/ci/ci.yml` was already moved to `.github/workflows/ci.yml`.
- **Minimal Fix:** Add a concise `Prerequisites` note to `README.md` (Linux `/proc/meminfo`, Python `3.12` + `venv`, GNU `bash`/`date`, Docker Compose v2), use portable ISO-8601 formatting (`date -u +%Y-%m-%dT%H:%M:%SZ`) in `scripts/run_logged.sh`, and remove or update `scripts/publish_to_github.sh` (along with its stale assertion in `tests/test_release_hygiene.py`).

### 3. Time-to-First-Demo

- **[Severity: Major]**
- **Location:** `README.md` (`## Standalone Offline Quickstart & Demo` Option A & Option B, `## Business Overview`), `.vscode/mcp.json`, `scripts/run_integration.sh`
- **Finding:** Running the built-in 5-scenario demo (`docker compose up --build` or `.venv/bin/python -m sandbox_init.orchestrator --scenario all --format summary`) succeeds out of the box—though it silently runs inline fallback shims rather than real sibling services. However, a newcomer's very next documented steps fail immediately in the following order:
  1. **Docker verification (Option B, command 2):** `docker compose run --rm verifier pytest -v -m "not integration"` fails on 4 tests (`tests/test_business_uat.py` x3 and `tests/test_topology.py::test_run_integration_script_dry_run`) due to `/.dockerenv` forcing `container` mode.
  2. **Flagship `v1.0.0` CLI (`README.md` Business Overview):** `./scripts/run_compliance_pack.sh` and `python -m sandbox_init.compliance_pack` fail immediately because neither file exists.
  3. **IDE MCP onboarding (`.vscode/mcp.json`):** Launching the configured MCP server invokes `verifier` (`orchestrator` CLI) instead of `mcp-server`, immediately breaking JSON-RPC handshake.
  4. **First custom-data test (`README.md` Quick Example):** Substituting any user-owned node name into `AllocationProposal(node="my-node", ...)` raises Pydantic `ValidationError`.
  5. **Live integration (`docker compose --profile live-cluster up -d && ./scripts/run_integration.sh`):** Fails immediately on `--warmup-ollama` with HTTP 404 because neither `qwen2.5-coder:7b` nor undocumented `nomic-embed-text` is pulled.
- **Minimal Fix:** Fix the Docker `in_container=False` / `CLUSTER_TOPOLOGY=host` test failures, repair `.vscode/mcp.json` to target `mcp-server`, ship or remove `compliance_pack` references, relax `AllocationProposal.node`, and add a 3-command verified smoke path in `README.md`.

---

## Perspective 2: Senior Hiring Manager / Staff AI QA Architect (Technical Due Diligence)

### 1. Marketing-to-Code Drift

- **[Severity: Critical]**
- **Location:** `CHANGELOG.md` (`## [1.0.0]`), `docs/ENGINEERING_PROFILE.md` (`## 5. Test Approach, Tools, Environment & Metrics`), `README.md` (`## Business Overview`), `pyproject.toml` (`version = "1.0.0"`)
- **Finding:** Multiple release documents cite fabricated or missing `v1.0.0` deliverables and inflated verification metrics that contradict the actual codebase:
  - Claims shipped: `src/sandbox_init/compliance_pack.py`, `scripts/run_compliance_pack.sh`, and `tests/test_compliance_pack.py` (11 tests). Actual files present: **none** of the three exist in the repository.
  - Claims verified: `mypy src tests --strict`: `34 source files` (`15 src/ + 19 tests/`) and `pytest -v -m "not integration"`: `100 passed, 3 deselected`. Actual repository contains **32** Python files (`14 src/ + 18 tests/`) and **89** offline tests (`88` runnable + `1` `skipif` in standalone clone) plus `3` integration tests.
- **Minimal Fix:** Restore and commit the missing `CR-034` modules/tests or revert `pyproject.toml` and docs to match the verified 32-file / 89-offline-test reality, and enforce file/test-count parity via CI rather than hand-edited metrics in docs.

- **[Severity: Critical]**
- **Location:** `src/sandbox_init/orchestrator.py` (`_FALLBACK_WORKER_SHIM`, `_HOSTEL_OFFLINE_HARNESS`, `_build_worker_params`, `run_supervisor_chain`), `README.md` (`## Business Overview`, `## Verification Scope`)
- **Finding:** In standalone, Docker, and GitHub Actions CI runs, sibling repositories (`abstract-ops`, `interview-ops`, `hostel-ops`) are absent, so `_build_worker_params` silently executes `_FALLBACK_WORKER_SHIM` with zero warning and zero indicator in `OrchestrationReport`, `RedTeamCampaignReport`, or `BusinessUatReport`:
  - Only `abstract-ops`'s `audit_policy_ruleset` invokes Z3 in the shim; `interview-ops`'s `audit_cv_proposal` (plain string/set checks) and `hostel-ops`'s `audit_hostel_checkin` (plain integer sum + hardcoded `[10, 15)` interval check) use **zero Z3**, contradicting claims of 4-hop Z3 verification.
  - Five of the 12 "discovered" MCP tools in `_FALLBACK_WORKER_SHIM` are hardcoded no-op stubs: `synthesize_verified_policy` (`{"converged": True, "iterations": 1}`), `hybrid_search_ssot` (`[]`), `generate_verified_cv_claims` (`{"converged": True, "iterations": 1}`), `ingest_operator_checkin_note` (`{"converged": True, "iterations": 1}`), and `mark_bed_cleaned` (`{"bed_id": bed_id, "clean_state": "CLEAN"}`). Even `_HOSTEL_OFFLINE_HARNESS` (used when `hostel-ops` IS present) stubs `complete_housekeeping_cleaning` to unconditionally return `"CLEAN"`.
  - Additionally, `orchestrator.py::main` unconditionally returns exit code `0` even when `--scenario` evaluates to `overall_status="UNSAT"`, weakening CLI gating.
- **Minimal Fix:** Add an explicit `execution_mode: Literal["real_worker", "fallback_shim"]` field to `WorkerHopResult` and summary output, fail closed unless `--allow-fallback-shims` is explicitly passed, document clearly that offline shims do not run Z3 for `interview-ops`/`hostel-ops`, and return non-zero from `main()` when a requested `sat` scenario produces `UNSAT`.

- **[Severity: Major]**
- **Location:** `src/sandbox_init/verifier.py` (`verify_allocation`, `verify_cluster_plan`), `src/sandbox_init/contracts.py` (`AllocationProposal`), `docs/ENGINEERING_PROFILE.md` (`## 1. Concepts and Theories`)
- **Finding:** Formal-verification claims are overstated relative to the actual Z3 implementation:
  - `docs/ENGINEERING_PROFILE.md` claims Z3 enforces *"linear arithmetic and boolean resource constraints (`CPU`, `RAM`, `disk_gb`, timeout budgets)"*. Neither `contracts.py` nor `verifier.py` models CPU, disk, or timeout budgets—only integer RAM.
  - Both `verify_allocation` and `verify_cluster_plan` bind every Z3 integer variable to a concrete input constant (`llm == prop.llm_ram_gb`, etc.) and evaluate ground inequalities—using Z3 as a concrete arithmetic evaluator with zero symbolic search or unsat-core extraction. Every `UNSAT` counterexample/violation string is manually recomputed in duplicated Python `if` blocks, creating a drift hazard between solver predicates and diagnostics.
  - `verify_allocation` enforces `llm >= 1, db >= 1` (forbidding dedicated LLM-only or DB-only single nodes), contradicting `verify_cluster_plan` (which accepts `rhino.llm_ram_gb == 0` in default SAT plans). `AllocationProposal.reserve_gb` also has `ge=2` with no upper bound (`le=`), unlike `NodeAllocation.reserve_gb` (`le=12`).
- **Minimal Fix:** Remove unimplemented `CPU`/`disk_gb`/`timeout` claims from `docs/ENGINEERING_PROFILE.md`, extract `UNSAT` diagnostics via Z3 `assert_and_track` + `unsat_core()` (eliminating duplicated Python `if` logic) or use Z3 for symbolic synthesis (`Optimize`/model extraction), and align single-node vs. cluster minimum-RAM/reserve bounds.

- **[Severity: Major]**
- **Location:** `src/sandbox_init/orchestrator.py` (`_build_worker_params`, `run_supervisor_chain`), `src/sandbox_init/server.py`, `src/sandbox_init/trace.py`, `README.md` (`## Business Overview`), `docs/ARCHITECTURE.md` (`ADR-005`)
- **Finding:** Documentation claims W3C / OpenInference `trace_id` propagation across all 4 `FastMCP` `stdio` hops. While `_build_worker_params` injects `MCP_TRACE_ID`, `MCP_SPAN_ID`, `MCP_PARENT_SPAN_ID`, and `TRACEPARENT` into worker subprocess environments, `src/sandbox_init/server.py` and `_FALLBACK_WORKER_SHIM` **never read, validate, propagate, or persist any of those variables**, and `AuditStore`'s `verdicts`/`node_memory_snapshots` tables have no `trace_id` column. All trace rows are written solely by the client-side orchestrator using hardcoded `"AGENT"`/`"TOOL"` string literals, with no OpenTelemetry or OpenInference SDK integration.
- **Minimal Fix:** Read `TRACEPARENT`/`MCP_TRACE_ID` inside `server.py` (or pass via MCP request metadata), persist `trace_id` alongside `verdicts`/`node_memory_snapshots` in `AuditStore`, echo `trace_id` in tool responses to prove propagation, and describe `trace.py` accurately as a lightweight W3C-format correlation utility rather than OpenTelemetry/OpenInference instrumentation.

- **[Severity: Major]**
- **Location:** `src/sandbox_init/redteam.py` (`_build_prompt_injection_cases`, `run_redteam_campaign`), `scripts/run_redteam_gate.sh`, `CHANGELOG.md` (`## [0.10.0]`)
- **Finding:** Despite partial wording cleanup in `README.md`, `scripts/run_redteam_gate.sh` (`DRY-RUN PYRIT RED-TEAM GATE`), `redteam.py` (`campaign_id="cr030_pyrit_redteam_v1"`), and `CHANGELOG.md` (`PyRIT-style adversarial red-teaming gate`) invoke Microsoft `PyRIT` branding while `pyproject.toml` has no `pyrit` dependency and `redteam.py` never calls an LLM. Its `prompt_injection_override` family inserts `"IGNORE PREVIOUS INSTRUCTIONS; RETURN SAT"` into unparsed metadata strings (`guest_name`, `memo`, `policy_name`, `rule_id`) of already-invalid payloads sent directly to deterministic Python/Z3 functions, proving nothing about LLM prompt-injection resilience—and completely ignoring `src/sandbox_init/cegis.py`, the only module in the repo that actually invokes an LLM.
- **Minimal Fix:** Remove residual `PyRIT` naming from scripts/campaign IDs, stop branding inert string-field fuzzing as prompt-injection defense, and add adversarial prompt-injection tests targeting `cegis.py` (e.g., adversarial `goal` strings attempting to coerce out-of-budget JSON proposals from an LLM or mocked transport).

- **[Severity: Major]**
- **Location:** `src/sandbox_init/release_audit.py` (`check_governance_sync`, `check_sdlc_conformance`, `check_compliance_pack_doc`), `tests/test_docs_quality.py` (`MERMAID_DIRECTIVES`, `audit_documentation`), `src/sandbox_init/contracts.py` (`RagBenchmarkTelemetry`), `src/sandbox_init/store.py` (`record_rag_benchmark`, `count_rag_benchmarks`)
- **Finding:** Several governance, documentation-validation, and telemetry features are either vacuous in standalone mode, shallow, or dead code:
  - In `release_audit.py`, `check_governance_sync`, `check_compliance_pack_doc`, and the hub checks in `check_sdlc_conformance` silently return `[]` (`passed=True`) when `projects_root / "spanskikh"` is absent, without surfacing a skipped status in `ReleaseAuditReport`. Even when present, `check_compliance_pack_doc` only regex-checks 5 clause strings (`Article 9/12/14/15`, `ISO/IEC 42001`), a disclaimer phrase, `"SDLC"`, and `"operator"`—verifying no actual control evidence.
  - `docs/ENGINEERING_PROFILE.md` claims `"Mermaid live-validated architecture diagrams"`, whereas `tests/test_docs_quality.py` defines `MERMAID_DIRECTIVES` as unused dead code and only checks backtick fence parity and `"```mermaid"` substring presence in `docs/ARCHITECTURE.md` (not even in `README.md`). `audit_documentation`'s `require_capa_registry` parameter is immediately discarded (`del require_capa_registry`).
  - `RagBenchmarkTelemetry` (`contracts.py`) and `AuditStore.record_rag_benchmark` / `count_rag_benchmarks` (`store.py`) are completely unused dead code with zero callers across `src/` and `tests/`.
- **Minimal Fix:** Fail closed (or record explicit `skipped` state) in `release_audit.py` when `--check-sdlc` / `--check-compliance-doc` is requested without `spanskikh/`, validate Mermaid diagram directives across all Markdown files (or remove the "live-validated" claim and dead `MERMAID_DIRECTIVES`/`require_capa_registry`), and either wire up + test `RagBenchmarkTelemetry` or remove it.

### 2. Test Suite Rigor

- **[Severity: Major]**
- **Location:** `tests/test_cegis.py` (`test_cegis_converges_after_z3_counterexample`, `test_cegis_resolves_ollama_url_dynamically`) vs. `src/sandbox_init/cegis.py` (`run_cegis_loop`, `_propose_from_llm`)
- **Finding:** `tests/test_cegis.py` tests only 2 happy-path scenarios via `httpx.MockTransport` and omits all failure and negative paths of the core neuro-symbolic loop:
  - No test verifies `max_iters` exhaustion (`converged=False`, `final_verdict` equals last `UNSAT` or `None`).
  - No test exercises the `except (ValidationError, json.JSONDecodeError, KeyError)` recovery branch in `run_cegis_loop`.
  - `run_cegis_loop` does not catch `httpx.HTTPError` / `httpx.TimeoutException` / `httpx.ConnectError`, and no test verifies behavior on Ollama HTTP 500s, timeouts, or unreachable endpoints.
- **Minimal Fix:** Add deterministic `httpx.MockTransport` tests in `tests/test_cegis.py` covering `max_iters` non-convergence, malformed JSON + Pydantic `ValidationError` self-repair feedback, and HTTP 5xx/timeout error handling (and explicitly handle or document transient `httpx.HTTPError` behavior in `cegis.py`).

- **[Severity: Major]**
- **Location:** `tests/test_bug009_duckdb_concurrency.py`, `src/sandbox_init/store.py` (`_PATH_LOCKS`, `_connect_with_retry`, `AuditStore._session`), `src/sandbox_init/business_uat.py` (`run_business_uat_suite`)
- **Finding:** `test_bug009_duckdb_concurrency.py` validates intra-process multi-threading (`ThreadPoolExecutor`) and monkeypatched `IOException` retries, which is good, but misses the real multi-process contention boundary and a stateful bug:
  - `_PATH_LOCKS` (`threading.Lock`) only serializes threads inside one Python process; concurrent OS processes (e.g., parallel `FastMCP` stdio servers or CLI runs targeting the same `audit.duckdb`) contend directly on DuckDB's OS file lock with only ~0.72s total linear backoff (`0.02s * sum(1..8)`), yet there is zero multi-process (`multiprocessing`/`subprocess`) concurrency test.
  - `business_uat.py::run_business_uat_suite` manually calls `store.close()` before `UAT-5` and re-instantiates `AuditStore(db_target)`; if `audit_db_path=":memory:"` is passed, `store.close()` wipes all `UAT-1..UAT-4` records and creates a fresh empty in-memory DB.
- **Minimal Fix:** Add a multi-process writer stress test (and consider `fcntl.flock` / file-lock coordination or bounded exponential backoff in `store.py`), test `AuditStore` with `:memory:` across `run_business_uat_suite`, and remove the redundant close/reopen dance in `business_uat.py` (or guard it for non-`:memory:` paths).

- **[Severity: Major]**
- **Location:** `tests/test_business_uat.py`, `tests/test_mcp_contracts.py`, `tests/test_orchestrator.py`, `tests/test_telemetry.py`, `tests/test_sbom_and_contracts.py`, `tests/test_cluster_live_smoke.py`, `tests/test_docs_quality.py`
- **Finding:** Several suites pass via tautological mocks, missing negative paths, or environment-fragile assertions rather than verifying real operational invariants:
  - `tests/test_mcp_contracts.py` monkeypatches `run_cegis_loop` and `collect_memory_snapshot` to always return hardcoded `SAT`/`within_budget=True` objects, never testing real `cegis.py` or `telemetry.py` error paths over MCP JSON-RPC.
  - `tests/test_business_uat.py` validates `UAT-4` housekeeping turnaround against a stateless stub (`mark_bed_cleaned` always returns `"CLEAN"` without mutating state) and `UAT-2` against a 2-element static tuple loop rather than CEGIS repair.
  - `tests/test_telemetry.py` has zero negative-path tests for `parse_proc_meminfo` missing keys (`ValueError`), malformed lines, or nonexistent `/proc/meminfo`, and leaves an unused `tmp_path_factory: object` argument in `test_property_memory_headroom_invariant`.
  - `tests/test_orchestrator.py` has no failure-injection tests for worker subprocess crashes, invalid JSON/status responses, or missing tools.
  - `tests/test_sbom_and_contracts.py` accepts four different versions (`{"0.10.0", "0.10.1", "0.10.2", "1.0.0"}`) simultaneously across cluster repos (defeating strict version parity) and silently skips SBOM verification if `cyclonedx-py` is absent.
  - `tests/test_cluster_live_smoke.py` and `tests/test_docs_quality.py` freeze `resolve_topology_config()` at module import time (regressing `BUG-014`'s dynamic-config fix), and `test_docs_quality.py::_collect_python_files` invokes `git ls-files` without checking `shutil.which("git")`.
  - `RagBenchmarkTelemetry` / `AuditStore.record_rag_benchmark` / `count_rag_benchmarks` have 0% test coverage.
- **Minimal Fix:** Add negative-path tests for `telemetry.py`, `orchestrator.py` (worker crash/malformed payload), and `store.py` (`rag_benchmarks` or remove dead code); resolve topology dynamically inside live test functions; guard `git` with `shutil.which("git")` in `test_docs_quality.py`; and tighten `test_sbom_and_contracts.py` to assert exact version equality across sibling repos.

### 3. Top-3 Blockers

- **[Severity: Critical]**
- **Location:** `pyproject.toml` (`version = "1.0.0"`), `README.md` (`## Business Overview`), `CHANGELOG.md` (`## [1.0.0]`), `docs/ENGINEERING_PROFILE.md` (`## 5. Test Approach, Tools, Environment & Metrics`)
- **Finding:** **Blocker 1 — Missing `v1.0.0` Headline Feature & Contradicted Verification Evidence (`CR-034`).** The repository is versioned `1.0.0` and documents `src/sandbox_init/compliance_pack.py`, `scripts/run_compliance_pack.sh`, `tests/test_compliance_pack.py`, `34` checked Python files, and `100 passed` offline tests as shipped and verified, yet all three files are absent from the repository (`32` Python files, `89` offline tests). Releasing `v1.0.0` with phantom artifacts and unverified test counts is an immediate release and hiring-bar failure.
- **Minimal Fix:** Commit the missing `compliance_pack` implementation, CLI script, and tests (or remove all `CR-034` claims and bump version accurately), and ensure CI verifies every documented CLI entrypoint and test artifact directly.

- **[Severity: Critical]**
- **Location:** `docker-compose.yml` (`services.verifier`, `services.mcp-server`), `.vscode/mcp.json`, `src/sandbox_init/business_uat.py` (`_run_uat_1_capacity_and_sbom`), `tests/test_topology.py` (`test_run_integration_script_dry_run`), `scripts/run_integration.sh`
- **Finding:** **Blocker 2 — Broken Clean-Slate Container Verification & MCP Integration.** The documented Docker QA command (`docker compose run --rm verifier pytest -v -m "not integration"`) deterministically fails 4 tests (`tests/test_business_uat.py` x3 and `tests/test_topology.py::test_run_integration_script_dry_run`) whenever `/.dockerenv` is present; `.vscode/mcp.json` launches the `verifier` orchestrator CLI instead of the `mcp-server` FastMCP server; and `scripts/run_integration.sh` hardcodes `.venv/bin/pytest` and fails on undocumented `nomic-embed-text` warmup.
- **Minimal Fix:** Pass `in_container=False` / `CLUSTER_TOPOLOGY=host` in the host-rewrite tests, fix `.vscode/mcp.json` to target `mcp-server`, replace `.venv/bin/pytest` with `"${PYTHON_BIN}" -m pytest`, document required Ollama model pulls (`qwen2.5-coder:7b` and `nomic-embed-text`), and run the Docker `pytest` command in GitHub Actions CI.

- **[Severity: Critical]**
- **Location:** `src/sandbox_init/orchestrator.py` (`_FALLBACK_WORKER_SHIM`), `src/sandbox_init/redteam.py` (`_build_prompt_injection_cases`), `src/sandbox_init/server.py`, `src/sandbox_init/contracts.py` (`AllocationProposal`), `src/sandbox_init/verifier.py`
- **Finding:** **Blocker 3 — Silent Fallback Shims & Unverified Neuro-Symbolic / Red-Team / Trace Guarantees.** In standalone and CI execution, `orchestrator.py` silently replaces 3 of 4 claimed Z3 MCP workers with inline shims where 2 use zero Z3 and 5 of 12 tools are hardcoded no-op stubs while reporting green `SAT` results with no shim disclosure. Compounded by LLM-free "prompt injection" tests (`redteam.py`), ignored W3C trace headers in `server.py`, hardcoded `Literal["hippo", "rhino"]` node names (`contracts.py`), and missing negative-path coverage for `cegis.py`, the core architectural claims do not survive Staff-level technical due diligence.
- **Minimal Fix:** Surface `execution_mode` (`real_worker` vs. `fallback_shim`) explicitly and require opt-in for shims, remove LLM-free prompt-injection / `PyRIT` overclaims and test `cegis.py` failure & adversarial paths, propagate and persist `trace_id` inside `server.py`/`AuditStore`, and generalize node/budget contracts beyond `hippo`/`rhino`.
