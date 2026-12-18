# Changelog

All notable changes and formal Change Requests (CRs) for `sandbox-init` are documented in this file.

## [1.7.0] - 2026-12-18 — FEAT-027: Runtime Anti-Fabrication, Canary Tamper Guard & AST/Diff Scope Scorer
### Objective & Risk Mitigated
- **Closed Residual Risk:** Closes runtime agent fabrication, holdout/canary tampering, and out-of-scope diff drift deterministically offline with zero new dependencies (`ESC-03`) while locking all `32` disjoint product + `3` governance FastMCP tools unchanged.
- **Traceability:** `FEAT-027`, `CAPA-025`, `CAPA-016`, `CAPA-022`.

### Added & Changed
- `src/sandbox_init/anti_fabrication.py` & `tests/test_anti_fabrication.py` (`AC-01`, `AC-05`): Strict Pydantic v2 `Claim-to-Log` verifier (`FABRICATION_DETECTED`), `parse_run_logged_event()` adapter, relative POSIX path hygiene, and `--format json` CLI (`9` tests).
- `src/sandbox_init/canary_guard.py` & `tests/test_canary_guard.py` (`AC-02`, `AC-05`): Self-hashed SHA-256 `CanarySnapshot` capture/verify guard emitting `ENVIRONMENT_TAMPERING` on digest mismatch, deletion, unexpected file creation, symlink substitution (`is_symlink()` pre-read), or mode drift (`7` tests).
- `src/sandbox_init/scope_scorer.py` & `tests/test_scope_scorer.py` (`AC-03`, `AC-05`): Deterministic stdlib `ast` (`def`/`async def`/`class`/`Class.method`) + unified-diff scope scorer with fail-closed `SyntaxError` and line-cap handling (`6` tests).
- `pyproject.toml`, `src/sandbox_init/__init__.py`, `src/sandbox_init/_fallback_manifest.json`, & `CHANGELOG.md`: Synchronized `CAPA-025` minor bump `1.6.0 -> 1.7.0` and mirrored `spanskikh/cluster_manifest.json` (`322` `sandbox-init` / `1325` cluster offline tests).

### Verification Evidence
- `.venv/bin/ruff check src tests`: `All checks passed!` (`EXIT_CODE: 0`).
- `.venv/bin/mypy --strict src tests`: `Success: no issues found in 66 source files` (`EXIT_CODE: 0`).
- `.venv/bin/pytest -q -m "not integration"`: `322 passed, 4 deselected` (`EXIT_CODE: 0`).

## [1.6.0] - 2026-12-15 — CR-052: Unified State-Chart + RBAC engine, zero-CDN Starlette UI, read-only DuckDB reporting & lock-free hub executive rollup (FEAT-033)
### Objective & Risk Mitigated
- **Closed Residual Risk:** Delivered Z3-verified declarative State-Chart + RBAC invariants (`WF-INV-01..03`) with deterministic SHA-256 Mermaid drift detection, fail-closed `403` zero-CDN Starlette ASGI UI (`< 250 MB` RSS), and read-only DuckDB SDLC telemetry reporting (`ClusterDomainReport` v1.0.0) with zero new dependencies (`ESC-03`).
- **Traceability:** Change Request `CR-052` (`FEAT-033`, `CAPA-025`, `CAPA-019`, `CAPA-022`).

### Added & Changed
- `src/sandbox_init/workflow_rbac.py` & `tests/test_workflow_rbac.py` (`AC-01..AC-03`): Strict Pydantic v2 `WorkflowRbacSpec` (`extra="forbid"`, YAML/JSON loader with stdlib fallback), Z3 `unsat_core=True` peeling verifier, and deterministic `<= 85`-char Mermaid compiler/drift detector.
- `src/sandbox_init/workflow_ui.py` & `tests/test_workflow_ui.py` (`AC-05`): Thin zero-CDN Starlette ASGI app exposing `/health`, `/actions`, `/transition` (`403` fail-closed Z3 RBAC), `/rbac-matrix`, and `/master-data` (`< 250 MB` isolated RSS).
- `src/sandbox_init/reporting.py` & `tests/test_reporting.py` (`AC-04`): `ClusterDomainReport` v1.0.0 and `export_sdlc_report()` opening `test_telemetry.duckdb` strictly with `read_only=True`.
- `pyproject.toml`, `src/sandbox_init/__init__.py`, `src/sandbox_init/_fallback_manifest.json`, & `CHANGELOG.md`: Synchronized `CAPA-025` minor bump `1.5.0 -> 1.6.0` and `total_offline_tests = 950`.

### Verification Evidence
- `./scripts/run_logged.sh cr052_ruff -- .venv/bin/ruff check src tests`: `All checks passed!` (`EXIT_CODE: 0`).
- `./scripts/run_logged.sh cr052_mypy -- .venv/bin/mypy src tests --strict`: `Success: no issues found in 58 source files` (`EXIT_CODE: 0`).
- `.venv/bin/pytest -v -m "not integration"`: `177 passed, 4 deselected` (`EXIT_CODE: 0`).

## [1.5.0] - 2026-12-15 — CR-051: Automated 6-Surface Version Bump, Cross-Repo SBOM/CBOM & Live FastMCP Parity Gates
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminates manual 6-surface `CAPA-025` version-bump errors with atomic staging/rollback and Z3 SemVer proofs (`FEAT-039`), enforces `CAPA-007` PEP 610 SBOM hygiene and `abstract-ops` Z3 `PQC-INV-01..05` CBOM readiness across all 7 cluster repositories (`FEAT-040`), and verifies live `stdio` FastMCP runtime tool parity and Z3 pairwise disjointness across all 28 product tools plus the 3-tool `spanskikh-governance` server (`FEAT-041`).
- **Traceability:** Change Request `CR-051` (`FEAT-039`, `FEAT-040`, `FEAT-041`, `CAPA-025`, `CAPA-007`, `CAPA-022`).

### Added & Changed
- `src/sandbox_init/version_bump.py` & `tests/test_version_bump.py` (`AC-01..AC-03`, `FEAT-039`): Automated 6-surface `CAPA-025` version bump CLI using stdlib `tomllib`, `--dry-run`, pre-image snapshot atomic rollback, and `verify_version_bump_z3()`.
- `src/sandbox_init/sbom_cbom_gate.py` & `tests/test_sbom_cbom_gate.py` (`AC-04..AC-05`, `FEAT-040`): 7-repo CycloneDX SBOM `CAPA-007` hygiene gate (`spanskikh` zero-dep mode, `telemetry-ops` cross-venv `cyclonedx-py` scan) plus deterministic AST CycloneDX 1.6 CBOM synthesis verified via subprocess JSON IPC to `abstract_ops.pqc_verifier.verify_cbom_pqc_readiness`.
- `src/sandbox_init/mcp_parity.py` & `tests/test_mcp_parity.py` (`AC-06..AC-08`, `FEAT-041`): Typed 7-server `SERVER_REGISTRY`, concurrent `asyncio.Semaphore(4)` live `stdio` JSON-RPC `initialize` -> `notifications/initialized` -> `tools/list` probe with guaranteed child-process reaping, `validate_tool_schema()`, and `verify_mcp_disjointness_z3()`.
- `pyproject.toml`, `src/sandbox_init/__init__.py`, `src/sandbox_init/_fallback_manifest.json`, & `CHANGELOG.md`: Dogfooded `sandbox_init.version_bump` (`1.4.0 -> 1.5.0`, `CR-051`).

## [1.4.0] - 2026-12-14 — CR-050: Manifest-Driven Cohort Parity, Fallback Mirror Sync & `CAPA-026` Closure
### Objective & Risk Mitigated
- **Closed Residual Risk:** Decoupled hardcoded `"2.0.0"`, `"1.3.0"`, `"1.1.0"`, and `"CR-049"` version/release assertions in `tests/test_release_audit.py` and `tests/test_manifest.py` into dynamic manifest-driven cohort parity and SemVer floor checks, mirrored updated `spanskikh/cluster_manifest.json` (`CR-050`, `890` offline tests across `7` repos, `28` disjoint tools) byte-for-byte into `src/sandbox_init/_fallback_manifest.json`, and closed `CAPA-026` under `CAPA-025` atomic 6-surface minor-bump synchronization.
- **Traceability:** Change Request `CR-050` (`CAPA-026`, `CAPA-025`, `CAPA-020`, `CAPA-022`).

### Added & Changed
- `src/sandbox_init/_fallback_manifest.json`, `pyproject.toml`, `src/sandbox_init/__init__.py`, & `CHANGELOG.md`: Synchronized `CAPA-025` minor bump `1.3.0 -> 1.4.0` and mirrored canonical `CR-050` manifest (`spanskikh` `1.2.0`, `sandbox-init` `1.4.0`, `abstract-ops` `2.1.0`, `interview-ops` `1.1.0`, `hostel-ops` `1.1.0`, `logistics-ops` `2.1.0`, `telemetry-ops` `0.2.0`; `890` offline tests).
- `tests/test_release_audit.py` & `tests/test_manifest.py` (`AC-04`): Refactored hardcoded cohort version and `CR-049` assertions to live manifest parity + SemVer floor checks (`>= CR-050` / `CR-050` version floors).

### Verification Evidence
- `./scripts/run_logged.sh cr050_ruff -- .venv/bin/ruff check src tests`: `All checks passed!` (`0` errors).
- `./scripts/run_logged.sh cr050_mypy -- .venv/bin/mypy src tests --strict`: `Success: no issues found`.
- `./scripts/run_logged.sh cr050_pytest -- .venv/bin/pytest -v -m "not integration"`: `138 passed, 4 deselected`.

## [1.3.0] - 2026-12-14 — CR-049: Dynamic Risk- & Failure-Driven Coverage Planner, Major-Release Full-Regression Gate & Mandatory SemVer Sync
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminates manual ad-hoc test subset selection during inner-loop CR sprints while mathematically preventing unhealed-failure drops (`ESC-03` fail-closed `Z3` `UNSAT` overflow), major-release regression bypasses (`CAPA-024`), and multi-surface SemVer drift (`CAPA-025`: realigning `sandbox-init` to `1.3.0` across `pyproject.toml`, `__init__.py`, `CHANGELOG.md`, `cluster_manifest.json`, and `_fallback_manifest.json`).
- **Traceability:** Change Request `CR-049` (`FEAT-032`, `CAPA-024`, `CAPA-025`, `CAPA-019`, `CAPA-020`, `CAPA-022`).

### Added & Changed
- `src/sandbox_init/manifest.py` & `src/sandbox_init/_fallback_manifest.json` (`AC-01`, `FEAT-032`): Added `RiskRegisterEntry` (`extra="forbid"`, `frozen=True`, `1 <= S/O/D <= 10`) and additive `ClusterManifest.risk_register`, extended `verify_manifest_z3()` with tracked `inv_risk_ids_unique`, `inv_risk_rpn_exact_<id>`, and `inv_risk_repo_known_<id>` proofs, and synced canonical `RSK-001..RSK-010` and `CR-049` baseline (`884` offline tests, `28` disjoint tools).
- `src/sandbox_init/test_planner.py` (`AC-02`, `AC-03`, `FEAT-032`): Added `AstImpactEdge` (`import`, `call`, `direct_test` edges with fail-closed `SyntaxError` guard), read-only DuckDB timing/failure/flaky query (`NodeTelemetryRecord` with zero-creation `cold_start` `250ms` fallback), `DynamicTestRationale`, `DynamicCoveragePlan`, `load_risk_register()`, `score_node_risk_rpn()`, `TestCoveragePlanner.plan_dynamic()` / `plan_repo_dynamic()` (`Z3` `QF_LIA` `priority="lex"` exact tie-breaking + fail-closed `ESC-03` overflow diagnostics), `format_dynamic_plan_markdown()`, and CLI `plan --mode dynamic --budget-ms <ms> --format json|markdown|text`.
- `src/sandbox_init/release_audit.py`, `src/sandbox_init/__init__.py`, & `pyproject.toml` (`AC-04`, `AC-05`, `CAPA-024`, `CAPA-025`): Added `AuditViolationCode.FULL_REGRESSION_GATE_FAILURE`, `detect_major_version_bumps()` (Git tags + `RELEASES.md` fallback), `check_full_regression_gate()` (`ROW_NUMBER()` over DuckDB `test_runs` per repo), `--require-full-regression`, `--telemetry-db`, AST `__init__.py:__version__` and `CHANGELOG.md` top SemVer parity enforcement in `--check-manifest`, and synchronized `sandbox-init` to `1.3.0`.
- `tests/{test_manifest,test_test_planner,test_release_audit,test_governance_mcp}.py`: Added `12` `CR-049` acceptance tests tagged `@pytest.mark.ac("AC-01".."AC-05")` (`138` offline tests total).

### Verification Evidence
- `./scripts/run_logged.sh cr049_ruff -- .venv/bin/ruff check src tests`: `All checks passed!` (`0` errors).
- `./scripts/run_logged.sh cr049_mypy -- .venv/bin/mypy src tests --strict`: `Success: no issues found`.
- `./scripts/run_logged.sh cr049_pytest -- .venv/bin/pytest -v -m "not integration"`: `138 passed, 4 deselected`.

## [1.2.0] - 2026-12-13 — CR-041: Local Governance FastMCP Server & Static `AGENTS.md` Renderer
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminates multi-repository governance instruction drift and enforces `CAPA-019` (`Architect Clarify-Gate`, `ESC-01..ESC-05` escalation brief validation/sanitization, and `CR` git pre-flight checks) over a zero-port `stdio` `FastMCP` server paired with a deterministic standalone `AGENTS.md` CLI renderer (`FEAT-015`, `CR-041`).
- **Traceability:** Change Request `CR-041` (`FEAT-015`, `CAPA-019`).

### Added & Changed
- `src/sandbox_init/governance_mcp/{__init__,__main__,models,render_agents,server}.py` (`CR-041`, `FEAT-015`): Added zero-port `stdio` `FastMCP` server (`spanskikh-governance`) exposing SSoT read-only resources (`governance://process/devprocess`, `governance://process/gemini-router`, `governance://templates/escalation-brief`, `governance://hats/{architect,sdet,implementer}`), deterministic tools (`validate_escalation_brief`, `check_cr_preflight`), and standalone `AGENTS.md` CLI renderer (`python -m sandbox_init.governance_mcp.render_agents`).
- `tests/test_governance_mcp.py` & `pyproject.toml` (`CR-041`, `FEAT-015`): Registered custom `ac` pytest marker and added `7` offline unit/contract tests verifying `AC-01..AC-06` (SSoT resource resolution, Pydantic/regex sanitization and `ESC-03` threshold rejection, git pre-flight branch/clean-tree/brief guards, and path-clean `AGENTS.md` rendering).

### Verification Evidence
- `./scripts/run_logged.sh cr041_ruff -- .venv/bin/ruff check src tests`: `All checks passed!` (`0` errors).
- `./scripts/run_logged.sh cr041_mypy -- .venv/bin/mypy src tests --strict`: `Success: no issues found in 40 source files`.
- `./scripts/run_logged.sh cr041_pytest -- .venv/bin/pytest -v -m "not integration"`: `109 passed, 3 deselected`.

## [1.0.0] - 2026-11-29 — CR-032..CR-035: Frozen SDLC Conformance Verifier, Compliance Pack, SHA-256 Evidence Bundle & 6-Repo `logistics-ops` Expansion
### Objective & Risk Mitigated
- **Closed Residual Risk:** Automated frozen `v1.0.0` SDLC conformance checks (`--check-sdlc`, `--require-symlinks`), regulatory compliance dossier validation (`--check-compliance-doc`), 7-pillar goal-traceability verification (`--check-goals`), tamper-evident canonical SHA-256 Release Evidence Bundle generation/verification (`python -m sandbox_init.compliance_pack`, `./scripts/run_compliance_pack.sh`), and 5th-product `logistics-ops` cluster expansion (5-hop supervisor, `19` disjoint FastMCP tools, `6` Golden Trace scenarios, `30` adversarial regression cases, `UAT-1..UAT-6`, `5/5` product SBOMs), eliminating manual compliance-evidence assembly drift and silent artifact tampering (`FEAT-006..FEAT-008`, `FEAT-012`, `FEAT-013`, `CR-032..CR-035`, `CAPA-011`, `CAPA-018`).
- **Traceability:** Change Requests `CR-032` (`FEAT-006`, `FEAT-012`), `CR-033` (`FEAT-007`), `CR-034` (`FEAT-008`), `CR-035` (`FEAT-013`), Package Version Sync `CAPA-011` (`pyproject.toml` `1.0.0`).

### Added & Changed
- `src/sandbox_init/release_audit.py` & `tests/test_release_audit.py` (`CR-032`, `CR-033`, `CR-035`, `FEAT-012`, `FEAT-013`, `CAPA-018`): Added `logistics-ops` to `ALL_CLUSTER_REPOS` (`6` total repos), added `AuditViolationCode.SDLC_CONFORMANCE_FAILURE`, `AuditViolationCode.COMPLIANCE_MATRIX_GAP`, `AuditViolationCode.GOAL_TRACEABILITY_GAP`, `check_sdlc_conformance()`, `check_compliance_pack_doc()`, `check_goal_traceability()`, CLI flags `--check-sdlc`, `--require-symlinks`, `--check-compliance-doc`, and `--check-goals`, plus `7` unit/integration tests.
- `src/sandbox_init/orchestrator.py`, `src/sandbox_init/redteam.py`, `src/sandbox_init/business_uat.py`, `scripts/{run_supervisor_chain,run_integration,sanitize_sbom}.sh`, & `tests/*` (`CR-035`, `FEAT-013`): Onboarded `logistics-ops` as Hop 5 (`verify_slotting`), expanding the cluster to `19` disjoint FastMCP tools (`5` product servers), `6` Golden Trace scenarios (`unsat-logistics`), `30` deterministic adversarial cases across 6 families (`logistics_slotting_segregation_and_capacity_bypass`), `UAT-6` (warehouse slotting, customs compliance, 320-PUDO routing, `rhino` `db_ram_gb=1, reserve_gb=3` budget & SBOM hygiene), and 5-product `CLUSTER_CONTRACTS`.
- `src/sandbox_init/compliance_pack.py`, `scripts/run_compliance_pack.sh`, & `tests/test_compliance_pack.py` (`CR-034`, `CR-035`): Implemented canonical UTF-8 JSON SHA-256 evidence bundle generation (`5/5` product SBOMs), tamper verification, and compliance-matrix checking (`--generate-bundle`, `--verify-bundle`, `--check-matrix`, `--output`, `--projects-root`, `--target-version`, `--sbom-dir`, `--skip-sbom-gen`, `--format`), executable `CAPA-010` wrapper script (`--dry-run`), and `11` unit/end-to-end tests.
- `pyproject.toml`, `docker-compose.yml`, `tests/test_sbom_and_contracts.py`, `README.md`, `docs/ARCHITECTURE.md`, `docs/ENGINEERING_PROFILE.md`, & `CHANGELOG.md` (`CR-034`, `CR-035`, `CAPA-011`, `CAPA-018`): Synchronized package and Docker image versions to `1.0.0`, added 7-pillar Goal-Traceability Matrix and dual-audience Demo Tracks A/B, and updated profile/documentation metrics.

### Verification Evidence
- `./scripts/run_logged.sh v100_ruff -- .venv/bin/ruff check src tests`: `All checks passed!` (`0` errors).
- `./scripts/run_logged.sh v100_mypy -- .venv/bin/mypy src tests --strict`: `Success: no issues found in 34 source files`.
- `./scripts/run_logged.sh v100_pytest -- .venv/bin/pytest -v -m "not integration"`: `102 passed, 3 deselected`.

## [0.10.2] - 2026-11-29 — BUG-014, CAPA-015 & CAPA-016: Clean-Clone CI/Docker Reproducibility, Verifier Diagnostics & Honest Benchmarks
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminated clean-clone `pytest` failure on gitignored `logs/v0.9.0-cr024-*.log`, Docker container test failures in `test_release_hygiene.py`, negative-overflow `verify_allocation()` counterexamples (`-16 GiB`) when `llm_ram_gb == 0` or `db_ram_gb == 0`, missing `.py` Cyrillic scanning in `release_audit.py`, tautological UAT assertions / vacuous `product_guide_verified=True` in `business_uat.py`, import-time frozen `AUDIT_DB_PATH`/`OLLAMA_URL` config, missing PEP 517 build metadata, and overclaimed red-team/benchmark wording (`BUG-014`, `CAPA-015`, `CAPA-016`).
- **Traceability:** Defect `BUG-014`, Preventive Actions `CAPA-015` and `CAPA-016`, and Package Version Sync `CAPA-011` in `sandbox-init` (`src/sandbox_init/verifier.py`, `src/sandbox_init/release_audit.py`, `src/sandbox_init/business_uat.py`, `src/sandbox_init/server.py`, `src/sandbox_init/cegis.py`, `src/sandbox_init/redteam.py`, `pyproject.toml`, `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml`, `scripts/run_supervisor_chain.sh`, `scripts/sanitize_sbom.sh`, `tests/test_release_audit.py`, `tests/test_verifier.py`, `tests/test_business_uat.py`, `tests/test_release_hygiene.py`, `tests/test_sbom_and_contracts.py`, `tests/test_bug009_duckdb_concurrency.py`, `tests/test_cegis.py`, `tests/test_sbom_sanitizer.py`, `tests/test_orchestrator.py`, `README.md`, `docs/ARCHITECTURE.md`, `docs/ENGINEERING_PROFILE.md`, `CHANGELOG.md`).

### Added & Changed
- `src/sandbox_init/verifier.py` & `tests/test_verifier.py` (`BUG-014`): Built explicit `UNSAT` counterexample diagnostics for `llm_ram_gb < 1`, `db_ram_gb < 1`, and `overflow > 0` so zero-RAM proposals never emit negative budget overflows (`-16 GiB`), backed by 4 parametrized regression cases.
- `src/sandbox_init/release_audit.py` & `tests/test_release_audit.py` (`BUG-014`): Removed gitignored `check_phase_log_specs=("v0.9.0-cr024",)` from `test_cluster_release_audit_passes_across_all_repos`, added `".py"` to `CYRILLIC_CHECK_SUFFIXES`, widened `CYRILLIC_RE` to `[\u0400-\u04FF]`, excluded historical `audits/` bundles consistently across git and non-git scans, and added a seeded Cyrillic-in-`.py` test.
- `src/sandbox_init/business_uat.py` & `tests/test_business_uat.py` (`BUG-014`): Made `verify_product_guide_traceability()` return `False` when `spanskikh/docs/PRODUCT_GUIDE.md` is absent (tracking explicit `product_guide_status`), switched `UAT-1` to `parse_proc_meminfo()` on a deterministic fixture, labeled `UAT-2` accurately as a static two-step policy-audit fixture check, and replaced hardcoded IR metrics in `UAT-3` with genuine `interview-ops` MCP SSOT/hallucination checks.
- `src/sandbox_init/server.py`, `src/sandbox_init/cegis.py`, `tests/test_bug009_duckdb_concurrency.py`, & `tests/test_cegis.py` (`BUG-014`): Resolved `AUDIT_DB_PATH`, `OLLAMA_URL`, and `OLLAMA_MODEL` dynamically at request time via `resolve_audit_db_path()`, `resolve_ollama_url()`, and `resolve_ollama_model()`.
- `pyproject.toml`, `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml`, `scripts/run_supervisor_chain.sh`, `scripts/sanitize_sbom.sh`, & `tests/test_release_hygiene.py` (`CAPA-015`, `CAPA-011`): Added PEP 517 `[build-system]` (`setuptools>=68`, `setuptools.build_meta`) and `[tool.setuptools.packages.find] where = ["src"]`, bumped version to `0.10.2`, copied `.github/` into `Dockerfile`, aligned `docker-compose.yml` (`extra_hosts`, `pg_isready` healthcheck, `topology.py`-aligned env defaults), interpolated `${PYTHON_BIN}` in `--dry-run` output, defaulted SBOM output to `${ROOT_DIR}/logs/`, updated `.github/workflows/ci.yml` to PEP 517 `pip install ".[dev]"`, replaced hardcoded username regex with generic `r"/(?:home|Users)/[A-Za-z0-9._-]+/"`, and added clean non-git/Docker fallbacks in `test_release_hygiene.py`.
- `README.md`, `docs/ARCHITECTURE.md`, `docs/ENGINEERING_PROFILE.md`, & `src/sandbox_init/redteam.py` (`CAPA-016`): Reworded red-team claims to `"25-case deterministic adversarial payload regression suite verifying Z3 fail-closed invariance under malformed/prompt-injected fields"`, added a 10-line Input -> Output Z3 snippet, labeled `hippo`/`rhino` and sibling domains as reference profiles, updated `Hypothesis` counts to `200 Hypothesis property cases (150 cluster topologies + 50 memory telemetry profiles)`, and synchronized `docs/ENGINEERING_PROFILE.md` with `v0.10.2` verified metrics.

### Verification Evidence
- `./scripts/run_logged.sh v0102_ruff -- .venv/bin/ruff check src tests`: `All checks passed!` (`0` errors).
- `./scripts/run_logged.sh v0102_mypy -- .venv/bin/mypy src tests --strict`: `Success: no issues found in 32 source files`.
- `./scripts/run_logged.sh v0102_pytest -- .venv/bin/pytest -v -m "not integration"`: `83 passed, 3 deselected`.

## [0.10.1] - 2026-11-29 — BUG-009, CAPA-014 & FEAT-011: DuckDB Concurrency Hardening, Codebase Hygiene & Standalone Onboarding
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminated `duckdb.IOException` file-lock contention under concurrent multi-threaded audit writes and missing parent directory crashes when `AUDIT_DB_PATH` points outside `/app/data/` (`BUG-009`), remediated Russian docstrings/comments in `*.py` files and duplicate `CHANGELOG.md` release headers (`CAPA-014`), and enabled standalone offline Docker/CLI onboarding with zero paid API keys or external cluster dependencies (`FEAT-011`).
- **Traceability:** Defect `BUG-009`, Preventive Action `CAPA-014`, Package Version Sync `CAPA-011`, and Feature `FEAT-011` in `sandbox-init` (`src/sandbox_init/store.py`, `src/sandbox_init/verifier.py`, `tests/test_bug009_duckdb_concurrency.py`, `tests/test_docs_quality.py`, `tests/test_sbom_and_contracts.py`, `tests/test_cegis.py`, `tests/test_cluster_properties.py`, `Dockerfile`, `docker-compose.yml`, `README.md`, `docs/ARCHITECTURE.md`, `pyproject.toml`, `CHANGELOG.md`).

### Added & Changed
- `src/sandbox_init/store.py` & `tests/test_bug009_duckdb_concurrency.py` (`BUG-009`): Added automatic `Path(db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)` bootstrap for file-backed DuckDB stores (`:memory:` excluded), per-path `threading.Lock` serialization, and retry backoff on transient `duckdb.IOException` lock contention, verified with `ThreadPoolExecutor` concurrency and fault-injection regression tests.
- `src/sandbox_init/verifier.py`, `tests/test_cegis.py`, `tests/test_cluster_properties.py`, & `docs/dev-log/20261122-200000_cr-017_generate_engineering_profiles.py` (`CAPA-014` / `CAPA-002`): Translated remaining Russian docstrings and comments to technical English and converted Cyrillic regex literals to Unicode escapes.
- `tests/test_docs_quality.py` & `CHANGELOG.md` (`CAPA-014`): Extended `audit_documentation()` to scan `*.py` files for `[\u0400-\u04FF]` (keeping `test_docs_quality.py` pure ASCII via `\u04xx` escapes), skip `audits/`, and reject duplicate `CHANGELOG.md` release headers (`DUPLICATE_CHANGELOG_HEADER`); deduplicated repeated `[0.10.0]`, `[0.9.0]`, `[0.6.0]`, and `[0.3.0]` headers in `CHANGELOG.md`.
- `Dockerfile`, `docker-compose.yml`, `README.md`, & `docs/ARCHITECTURE.md` (`FEAT-011` / `CAPA-014`): Updated `Dockerfile` (`python:3.12-slim`, non-root `USER appuser`) and `docker-compose.yml` for standalone offline demo execution, added business-first overview, environment variable table, standalone offline Quickstart/Demo commands, and explicit distinction between mock-transport CI benchmarks and live LLM runs.
- `pyproject.toml` & `tests/test_sbom_and_contracts.py` (`CAPA-011`): Bumped package version to `0.10.1` and accepted `{"0.10.0", "0.10.1"}` across cluster repositories during `v0.10.1` rollout.

### Verification Evidence
- `./scripts/run_logged.sh v0101_ruff -- .venv/bin/ruff check src tests`: `All checks passed!` (`0` errors).
- `./scripts/run_logged.sh v0101_mypy -- .venv/bin/mypy --strict src`: `Success: no issues found in 14 source files` (`32 source files` including `tests`).
- `./scripts/run_logged.sh v0101_pytest -- .venv/bin/pytest -m "not integration"`: `75 passed, 3 deselected` (including `3/3` `BUG-009` concurrency/directory bootstrap/retry tests and `15/15` documentation & `*.py` hygiene tests).

## [0.10.0] - 2026-11-23 — CR-028..CR-031: Pre-Release Audit CLI, Trace Correlation, Red-Team Gate & Business UAT Suite
### Objective & Risk Mitigated
- **Closed Residual Risk:** Automated pre-release hygiene, string-literal (`<= 85` chars), host-path/secret, `pyproject.toml` version parity (`CAPA-011`), `DEFECTS_AND_CAPA.md` registration (`CAPA-010` / `CAPA-012`), and `CAPA-009` phase-log auditing (`FEAT-001`); added deterministic `Ollama` CPU warmup preflight (`FEAT-002`); propagated W3C / `OpenInference` `trace_id` across all 4 `FastMCP` `stdio` hops with offline Golden Trace replay (`FEAT-003`, `FEAT-005`); enforced a 25-attack `PyRIT`-style adversarial red-teaming gate (`FEAT-004`, `0` false `SAT` escapes); and delivered the End-to-End Business UAT suite (`UAT-1..UAT-5`, `FEAT-005`).
- **Traceability:** Change Requests `CR-028`, `CR-029`, `CR-030`, and `CR-031` (`FEAT-001..FEAT-005`, `CAPA-009..CAPA-012`) in `sandbox-init` (`src/sandbox_init/release_audit.py`, `src/sandbox_init/topology.py`, `src/sandbox_init/trace.py`, `src/sandbox_init/orchestrator.py`, `src/sandbox_init/redteam.py`, `src/sandbox_init/business_uat.py`, `src/sandbox_init/store.py`, `scripts/run_release_audit.sh`, `scripts/run_redteam_gate.sh`, `scripts/run_business_uat.sh`, `tests/test_release_audit.py`, `tests/test_trace_and_replay.py`, `tests/test_redteam_gate.py`, `tests/test_business_uat.py`, `pyproject.toml`).

### Added & Changed
- **CR-028 (`FEAT-001`, `FEAT-002`, `CAPA-010`):** Added `src/sandbox_init/release_audit.py` & `scripts/run_release_audit.sh` (`ReleaseAuditReport`, AST string literal scanner, tracked hygiene/version/governance/phase-log gates), added `warmup_ollama_models` (`--warmup-ollama`) in `src/sandbox_init/topology.py` & `scripts/run_integration.sh`, and unified `PYTHON_BIN` fallback across `scripts/run_supervisor_chain.sh` and `scripts/sanitize_sbom.sh`.
- **CR-029 (`FEAT-003`, `FEAT-005`):** Added `src/sandbox_init/trace.py` (`TraceContext`, W3C `traceparent` helpers), persisted `orchestration_traces` to `DuckDB` in `src/sandbox_init/store.py`, and added `export_golden_trace` / `replay_and_verify_golden_trace` (`--record-golden`, `--verify-golden`) in `src/sandbox_init/orchestrator.py`.
- **CR-030 (`FEAT-004`):** Added 25-attack `PyRIT`-style adversarial corpus across 5 families in `src/sandbox_init/redteam.py`, `redteam_audits` persistence in `AuditStore`, `scripts/run_redteam_gate.sh`, and `tests/test_redteam_gate.py`.
- **CR-031 (`FEAT-005`, `CAPA-011`):** Added `src/sandbox_init/business_uat.py`, `scripts/run_business_uat.sh`, `business_uat_runs` table in `AuditStore`, `tests/test_business_uat.py`, and `0.10.0` version synchronization.

### Verification Evidence
- `./scripts/run_logged.sh cr031_verify -- bash -c '.venv/bin/ruff check src tests && .venv/bin/mypy src tests --strict && .venv/bin/pytest -v -m "not integration"'`: `All checks passed!`, `Success: no issues found in 31 source files`, `69 passed, 3 deselected`.
- `./scripts/run_redteam_gate.sh --format summary`: `25/25` adversarial payloads blocked (`passed=True`, `false_sat_escapes=0`).
- `./scripts/run_business_uat.sh --scenario all --format summary`: `5/5` Business UAT scenarios (`UAT-1..UAT-5`) green (`passed=True`, `product_guide_verified=True`).
- `./scripts/run_release_audit.sh --all-repos --target-version 0.10.0 --check-phase-logs v0.10.0-cr028 v0.10.0-cr029 v0.10.0-cr030 v0.10.0-cr031 --format summary`: `passed=True` across all 5 repositories (`violations=0`).

## [0.9.1] - 2026-11-23 — BUG-005: Hosted CI Python Interpreter Fallback in `run_integration.sh`
### Objective & Risk Mitigated
- **Closed Residual Risk:** Fixed GitHub Actions CI failure (run `45188880471`, `BUG-005`) where `scripts/run_integration.sh` hardcoded `.venv/bin/python` and `tests/test_topology.py::test_run_integration_script_dry_run` stripped the active interpreter directory from `PATH` on hosted runners without a local `.venv`.
- **Traceability:** Defect fix `BUG-005` (`CR-024` follow-up) in `sandbox-init` (`scripts/run_integration.sh`, `tests/test_topology.py`, `CHANGELOG.md`).

### Added & Changed
- `scripts/run_integration.sh` (`BUG-005` / `CR-024`): Replaced hardcoded `TOPOLOGY_PY` with `PYTHON_BIN` resolution preferring `.venv/bin/python` when executable and falling back cleanly to `PYTHON_BIN` override, `python3`, or `python`, failing fast if topology export fails.
- `tests/test_topology.py` (`BUG-005` / `CR-024`): Updated `test_run_integration_script_dry_run` to pass `PYTHON_BIN=sys.executable` and include `Path(sys.executable).resolve().parent` in `PATH` so `--dry-run` succeeds both inside local `.venv` and on hosted CI runners.

### Verification Evidence
- `./scripts/run_logged.sh bug005_verify -- bash -c '.venv/bin/ruff check src tests && .venv/bin/mypy src tests --strict && .venv/bin/pytest -v -m "not integration"'`: `All checks passed!`, `Success: no issues found in 23 source files`, `53 passed, 3 deselected`.
- `PYTHON_BIN=.venv/bin/python3 ./scripts/run_integration.sh --dry-run`: Verified topology `--dry-run` override without hardcoded `.venv/bin/python`.

## [0.9.0] - 2026-11-23 — CR-024..CR-026: Topology Runner, Supervisor/Worker Orchestrator & CycloneDX SBOM Sanitizer
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminated host vs. Docker network/path topology mismatches (`CR-024`), closed unverified multi-agent handoff gaps across the 4-repo `FastMCP` `stdio` cluster (`CR-025`), and centralized deterministic PEP 610 `file://` SBOM scrubbing (`CR-026` / `BUG-004` / `CAPA-007`).
- **Traceability:** Change Requests `CR-024`, `CR-025`, and `CR-026` in `sandbox-init` (`src/sandbox_init/topology.py`, `scripts/run_integration.sh`, `src/sandbox_init/orchestrator.py`, `scripts/run_supervisor_chain.sh`, `src/sandbox_init/sbom.py`, `scripts/sanitize_sbom.sh`, `.github/workflows/ci.yml`, `tests/test_topology.py`, `tests/test_orchestrator.py`, `tests/test_sbom_sanitizer.py`).

### Added & Changed
- **CR-024 (`src/sandbox_init/topology.py`, `scripts/run_integration.sh`):** Added `TopologyConfig`, `detect_runtime_topology`, `resolve_topology_config`, `build_topology_env`, and executable topology-aware integration runner rewriting container endpoints to host-local equivalents.
- **CR-025 (`src/sandbox_init/orchestrator.py`, `scripts/run_supervisor_chain.sh`):** Added `WorkerHopResult`, `OrchestrationReport`, `run_supervisor_chain`, and single-command 4-hop `FastMCP` `stdio` orchestrator with per-hop Z3 `SAT`/`UNSAT` gating and 12-tool namespace disjointness.
- **CR-026 (`src/sandbox_init/sbom.py`, `scripts/sanitize_sbom.sh`, `CAPA-007`):** Added `SbomSanitizeReport`, `sanitize_cyclonedx_bom`, `verify_sanitized_bom`, `sanitize_sbom_file`, `generate_and_sanitize_sbom`, and shared `python -m sandbox_init.sbom` CLI wired into CI and reproducibility gates.

### Verification Evidence
- `./scripts/run_logged.sh cr026_ruff -- .venv/bin/ruff check src tests`: `All checks passed!` (`0` errors).
- `./scripts/run_logged.sh cr026_mypy -- .venv/bin/mypy src tests --strict`: `Success: no issues found in 23 source files`.
- `./scripts/run_logged.sh cr026_pytest -- .venv/bin/pytest -v -m "not integration"`: `53 passed, 3 deselected`.
- `./scripts/run_supervisor_chain.sh --scenario all --format summary` & `./scripts/sanitize_sbom.sh --all-repos`: `5/5` supervisor scenarios and `4/4` sanitized cluster SBOMs verified.

## [0.8.0] - 2026-11-23 — CR-022 & CR-023: Cross-Cluster Z3 Contract, SBOM Gate & Rubric Sign-Off
### Objective & Risk Mitigated
- **Closed Residual Risk:** Enforced cross-cluster Z3 RAM budget invariants (`hippo` 24 GiB / `rhino` 16 GiB), 12-tool FastMCP namespace disjointness, deterministic `CycloneDX` SBOM reproducibility, and grammar-constrained live Ollama documentation rubric evaluation (`>= 4/5`).
- **Traceability:** Change Requests `CR-022` and `CR-023` (`BUG-003` / `CAPA-006`) merged via `--no-ff`; release `v0.8.0`.

### Added & Changed
- `pyproject.toml` & `.github/workflows/ci.yml` (`CR-022`): Bump version to `0.8.0`, add `cyclonedx-bom>=7.2.0`, and verify two-run `CycloneDX` SBOM determinism and path hygiene in CI.
- `tests/test_sbom_and_contracts.py` (`CR-022`): Cross-cluster Z3 SAT/UNSAT budget solver, 12-tool FastMCP namespace disjointness check, and `CycloneDX` SBOM reproducibility gate.
- `tests/test_docs_quality.py` (`CR-023` / `BUG-003` / `CAPA-006`): Upgraded `_judge_doc_with_ollama` to JSON Schema grammar-constrained decoding (`DocRubricScore.model_json_schema()`, `temperature=0.0`, `timeout=180.0`).

### Verification Evidence
- `ruff check src tests` & `mypy src tests --strict`: `0` issues across all source and test modules.
- `pytest -m "not integration"`: `34 passed` (including `CR-022` Z3 cluster and `CycloneDX` SBOM gates).
- `pytest -v -m integration`: `3 passed` against live `hippo` Ollama (`qwen2.5-coder:7b`) and `rhino` PostgreSQL.

## [0.7.0] - 2026-11-23 — CR-017..CR-021: Engineering Profiles, SSoT Governance & Auditor Fix
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminated cross-repository inconsistency in how theoretical foundations, library versions, workstation environment, SDLC/QA processes, and empirical benchmark metrics are presented to technical reviewers; enforced structural compliance via automated AST/regex quality gates.
- **Traceability:** Change Request `CR-017` implemented across `sandbox-init` (`docs/ENGINEERING_PROFILE.md`, `README.md`, `tests/test_docs_quality.py`, `RELEASES.md`).

### Added
- `docs/ENGINEERING_PROFILE.md`: Standardized 5-section engineering dossier (`1. Concepts and Theories`, `2. Frameworks and Libraries`, `3. Dev Tools and Environment`, `4. Processes and Procedures`, `5. Test Approach, Tools, Environment & Metrics`).
- `README.md`: Added direct navigation link to `docs/ENGINEERING_PROFILE.md`.
- `tests/test_docs_quality.py`: Added mandatory file, 5-heading structural assertions, signal density checks, and `2` new seeded defect counterexamples (`missing_engineering_profile`, `missing_profile_section`).
- `DEVPROCESS.md` & `tests/test_docs_quality.py` (`CR-019` / `CAPA-003`): Enforced `<= 1.5 KiB` PTY paste cap and `logs/` summary cap.
- `README.md` & SSoT Migration (`CR-020` / `CAPA-004`): Consolidated shared governance docs (`DEVPROCESS.md`, `RELEASES.md`, `docs/DEFECTS_AND_CAPA.md`, `docs/releases/*`) into `spanskikh/spanskikh` and linked canonical URLs.
- `tests/test_docs_quality.py` (`CR-021` / `BUG-002` / `CAPA-005`): Fixed Markdown auditor to scan all tracked `*.md` files recursively for Cyrillic/placeholders and enforce `CLUSTER_DOC_DUPLICATE`.

### Verification Evidence
- `ruff check .` & `mypy --strict`: `0` issues across all source and test modules.
- `pytest -m "not integration"`: All unit, contract, hygiene, and documentation quality tests green (`+2` new counterexample cases).

## [0.6.0] - 2026-11-22 — CR-014, CR-015 & CR-016: Pre-Public Hygiene Gate, Portfolio Sync & Public CI / CycloneDX Activation
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminated secret, PII, workstation path, and runtime artifact leakage risks prior to making repositories public, synchronized showcase documentation with verified `v0.5.0` metrics, and activated GitHub Actions CI + `CycloneDX` SBOM generation.
- **Traceability:** Branches `feat/cr-014-release-hygiene-gate` (`bcb0c80`), `feat/cr-015-portfolio-landing-sync` (`fd3c506`), and `CR-016` CI promotion merged via `--no-ff`; releases `v0.6.0`.

### Added
- `tests/test_release_hygiene.py`: Tracked-file scanner blocking secrets, tokens, private keys, real phone numbers, `/home/<user>/` paths, and `.duckdb`/`.log`/`.env` files, plus staged CI and `publish_to_github.sh` verification.
- `docs/ci/ci.yml` -> `.github/workflows/ci.yml` & `scripts/publish_to_github.sh`: Deterministic GitHub Actions pipeline (`ruff`, `mypy --strict`, `pytest -m "not integration"`, `cyclonedx-py` SBOM artifact upload).
- `README.md` & `docs/ARCHITECTURE.md`: Synchronized cluster-wide QA benchmarks and risk controls for public release.

### Verification Evidence
- `./scripts/run_logged.sh cr015_ruff`: `All checks passed!`
- `./scripts/run_logged.sh cr015_mypy`: `Success: no issues found in 16 source files`
- `./scripts/run_logged.sh cr015_pytest`: `30 passed, 3 deselected`

## [0.5.0] - 2026-11-22 — CR-010, CR-011 & CR-013: FastMCP `stdio` Contract Harness, RAG DuckDB Telemetry & `DEVPROCESS.md`
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminated unverified JSON-RPC `stdio` tool boundary drift, cross-session process/schema guesswork (`CAPA-002`), and missing cross-repo IR benchmark telemetry storage in `DuckDB`.
- **Traceability:** Branches `feat/cr-010-mcp-stdio-contracts` (`6166600`), `feat/cr-011-rag-benchmark-telemetry` (`f1716c7`), and `CR-013` (`DEVPROCESS.md` + `CAPA-002`) merged via `--no-ff`; releases `v0.5.0`.

### Added
- `tests/test_mcp_contracts.py`: Real `mcp.client.stdio` JSON-RPC discovery (`list_tools()`), input JSON schema verification, `SAT`/`UNSAT` Z3 verdicts, and Pydantic `ValidationError` rejection across all 4 exposed `FastMCP` tools (`check_cluster_allocation`, `check_cluster_plan`, `synthesize_valid_allocation`, `record_node_memory_telemetry`).
- `src/sandbox_init/contracts.py` & `src/sandbox_init/store.py`: Added `RagBenchmarkTelemetry` Pydantic v2 contract and `rag_benchmarks` append-only telemetry table (`record_rag_benchmark`, `count_rag_benchmarks`) in `AuditStore` (`DuckDB`).
- `DEVPROCESS.md` & `docs/DEFECTS_AND_CAPA.md` (`CAPA-002`): Codified normative Scrum release gates, zero-orphan CR traceability, English-only Git policy, and `.venv/bin/` + `./scripts/run_logged.sh` standards.

### Verification Evidence
- `./scripts/run_logged.sh cr011_ruff` (`logs/20261122-154815_cr011_ruff.log`): `All checks passed!`
- `./scripts/run_logged.sh cr011_mypy` (`logs/20261122-154815_cr011_mypy.log`): `Success: no issues found in 15 source files`
- `./scripts/run_logged.sh cr011_pytest` (`logs/20261122-154816_cr011_pytest.log`): `22 passed, 3 deselected`

## [0.4.0] - 2026-11-22 — CR-009: Dev-Process Auditability, Execution Logging & Release Retrospectives
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminated loss of iterative engineering history, unlogged local execution runs, and missing post-release retrospectives across `sandbox-init` by introducing deterministic `.stdout`/`.stderr`/`.log` capture, versioned `docs/dev-log/` artifacts, and mandatory release retrospectives enforced by automated mutation tests.
- **Traceability:** Branch `feat/cr-009-dev-process-auditability` merged via `--no-ff`; releases `v0.4.0`.

### Added
- `scripts/run_logged.sh` & `tests/test_run_logged.py`: POSIX execution wrapper capturing ISO-8601 start/end timestamps, duration, exit codes, and split `.stdout`, `.stderr`, and `.log` artifacts in gitignored `logs/`.
- `docs/dev-log/`: Versioned raw patch/script artifact history (`20261122-130500_cr-009_install-run-logged.sh`, `20261122-130800_cr-009_enforce-release-retrospectives.py`).
- `docs/releases/v0.3.0-retrospective.md` & `tests/test_docs_quality.py`: Post-release retrospective capturing Lessons Learned, Rejected Ideas, Unlucky Probe-Runs, and Release Chat Digest, enforced by an 8th seeded mutation counterexample (`missing_retrospective_section`).

### Verification Evidence
- `./scripts/run_logged.sh cr009_final_gate`: `ruff check src tests` (`All checks passed!`), `mypy src tests --strict` (`Success: no issues found`), `pytest -v -m "not integration"` (`18 passed, 3 deselected`).

## [0.3.0] - 2026-11-22 — CR-005, CR-006 & CR-008: Live Cluster Smoke, Staged CI Blueprints & Documentation Quality Gates
### Objective & Risk Mitigated
- **Closed Residual Risk:** Eliminated manual SSH port-forwarding fragility between `hippo` (`127.0.0.1:15432`) and `rhino` (`127.0.0.1:5432`), standardized pre-release CI/SBOM blueprints (`CR-006`), and eliminated documentation drift, broken relative links, unclosed Mermaid diagrams, unresolved placeholders, and hollow marketing claims (`CR-008`).
- **Traceability:** Branches `feat/cr-005-cluster-smoke-and-tunnel`, `feat/cr-006-ci-blueprints`, and `feat/cr-008-docs-quality-tests` merged via `--no-ff`; releases `v0.3.0`.

### Added
- `tests/test_cluster_live_smoke.py` (`CR-005`): Live cluster smoke checks (`test_rhino_pg_tunnel_reachable`, `test_hippo_ollama_headroom_and_duckdb_audit`).
- `docs/ci/ci.yml` & `scripts/publish_to_github.sh` (`CR-006`): Staged GitHub Actions workflow (`ruff`, `mypy --strict`, `pytest`, `cyclonedx-py` SBOM upload) and deterministic public promotion script.
- `tests/test_docs_quality.py` (`CR-008`): `DocQualityAuditor` (`Pydantic v2`), 7 parametrized negative mutation counterexamples, and `@pytest.mark.integration` live `Ollama` rubric test.
- `pyproject.toml`: Standardized version `0.3.0`, `[project.optional-dependencies] dev`, `pythonpath = ["src"]`, and `@pytest.mark.integration` marker.

### Verification Evidence
- `ruff check src tests`: `All checks passed!`
- `mypy src tests --strict`: `Success: no issues found`
- `pytest -v -m "not integration"`: `16 passed, 3 deselected` (including all 7 seeded mutation counterexamples)
- `pytest -v -m "integration"`: `3 passed, 16 deselected` (live `Ollama` rubric `>= 4/5` on real docs and `<= 2/5` on weak counterexample)

## [0.2.0] - 2026-11-21 — CR-001: Live Host Memory Telemetry & Headroom Guard
### Objective & Risk Mitigated
* **Closed Residual Risk:** Eliminated blind spots between static Z3 RAM budget proofs and empirical host memory pressure (`OOM` risk on 24 GiB / 16 GiB CPU nodes).
* **Traceability:** Branch `feat/cr-001-live-memory-telemetry` merged via `--no-ff` (`63eb6c4`).

### Added
* `src/sandbox_init/telemetry.py`: Deterministic `/proc/meminfo` parser (`MemTotal`, `MemAvailable` -> GiB) and headroom evaluator (`available_gb >= min_headroom_gb`).
* `src/sandbox_init/contracts.py`: `NodeMemorySnapshot` Pydantic v2 contract.
* `src/sandbox_init/store.py`: `node_memory_snapshots` table in `DuckDB` for empirical telemetry persistence.
* `src/sandbox_init/server.py`: `record_node_memory_telemetry` FastMCP tool.
* `tests/test_telemetry.py`: Unit and `Hypothesis` property tests (50 randomized host memory profiles).

### Verification Evidence
* `ruff check src tests`: `All checks passed!`
* `mypy src tests` (`--strict`): `0` issues across `11` source files.
* `pytest -v`: `8 passed` (`200` total `Hypothesis` property examples).

## [0.1.0] - 2026-11-21 — Cluster Verification Baseline
* Initial Z3 SMT single-node and cross-node (`hippo` + `rhino`) memory budget verifier, CEGIS synthesis loop (`Ollama`), `DuckDB` audit log, and Level-2 `docs/ARCHITECTURE.md`.
