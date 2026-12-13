# Engineering Profile — `sandbox-init`

> **Architectural Role:** Foundational Neuro-Symbolic Verification Harness & Cluster Control Plane (`A1` Maturity Baseline)

## 1. Concepts and Theories
- **Neuro-Symbolic Verification & Bounded Model Checking:** Treats probabilistic LLM outputs as untrusted hypotheses gated by formal SMT (`Z3`) satisfiability (`SAT` / `UNSAT`) proofs before state mutation.
- **Design by Contract (DbC) & Type-Driven Invariants:** Enforces strict structural pre-/post-conditions via `Pydantic v2` schemas paired with linear arithmetic and boolean resource constraints (`CPU`, `RAM`, `disk_gb`, timeout budgets).
- **Automated Documentation & Hygiene Governance:** Applies static regex/AST drift detection (`LANGUAGE_DRIFT_CYRILLIC`, `PLACEHOLDER_LEAK`, `BROKEN_MERMAID_BLOCK`, `BROKEN_RELATIVE_LINK`) and an `Ollama` LLM-as-a-Judge rubric (`>= 4/5` across completeness, style consistency, and market signal).
- **Software Supply-Chain Transparency:** Generates deterministic `CycloneDX` Software Bills of Materials (`SBOM`) on every CI run to guarantee reproducible dependency provenance.

## 2. Frameworks and Libraries
| Layer | Technology | Version / Spec | Role in `sandbox-init` |
| :--- | :--- | :--- | :--- |
| **Formal Solver** | `z3-solver` | `>=4.13.0` | Proves hardware/sandbox resource allocation invariants (`SAT` vs `UNSAT` counterexamples). |
| **Data & Contracts** | `pydantic` | `>=2.9.0` (v2) | Strict boundary validation, JSON schema export for structured LLM outputs, audit report models. |
| **Agent Protocol** | `fastmcp` | `>=2.0.0` | Exposes deterministic verification tools over JSON-RPC `stdio` transport. |
| **Analytical Store** | `duckdb` | `>=1.1.0` | Local embedded telemetry and execution audit persistence without external server overhead. |
| **HTTP & Local LLM** | `httpx` | `>=0.28.0` | Synchronous/async client for local `Ollama` structured JSON rubric evaluation. |
| **Test & Static QA** | `pytest`, `hypothesis`, `mypy`, `ruff` | Python `>=3.12` | Unit/contract/property test execution, `--strict` static type checking, lint enforcement. |

## 3. Dev Tools and Environment
- **Operating System & Compute Topology:** Calculate Linux Desktop (KDE, Kernel `6.18+`) running on dual Intel Core i5-9500 (6C/6T, AVX2) workstation nodes (`hippo` `24 GiB` and `rhino` `16 GiB` DDR4 RAM reference cluster profile) over dedicated Gigabit Ethernet, plus standalone non-root `python:3.12-slim` Docker containers (`FEAT-011`, `CAPA-015`).
- **Local Inference & Storage:** Local `Ollama` daemon (`127.0.0.1:11434`) for offline LLM CEGIS and rubric checks; NVMe/SATA SSD storage with `zram` swap compression; embedded thread-safe `DuckDB` (`BUG-009`).
- **Packaging & Tooling:** PEP 517 `setuptools>=68` (`setuptools.build_meta`), `pyproject.toml` `src/` layout, `Mermaid` live-validated architecture diagrams, `git` with branch-per-CR workflow (`--no-ff` merges), and `agy` CLI (`FastMCP`-native).
- **CI/CD & Artifact Pipeline:** GitHub Actions (`.github/workflows/ci.yml`) executing `ruff check src tests`, `mypy src tests --strict`, `pytest -v -m "not integration"`, and PEP 610-sanitized `cyclonedx-py` SBOM verification/upload.

## 4. Processes and Procedures
- **Explicit Goals, Implicit Constraints & Non-Claims (`CAPA-018` / `FEAT-012`):** Guarantees deterministic `Z3` capacity/anti-affinity proofs, fail-closed 6-hop `FastMCP` orchestration (`25` disjoint tools including `abstract-ops v2.0.0` `abstract_verify_cbom_pqc_readiness` and `telemetry-ops v0.2.0`), and SHA-256 tamper-evident evidence bundles under local-first hardware budgets (`hippo` `24 GiB` / `rhino` `16 GiB`, Docker `mem_limit: 1g`, zero paid cloud APIs at runtime). Explicit non-claims: offline `MockTransport` verifies verifier soundness rather than live LLM reasoning, and `COMPLIANCE_PACK.md` supplies engineering readiness evidence rather than legal certification.
- **Success Criteria, Risks & Mitigations:** Exit gates require `0` false `SAT` across `45/45` adversarial payloads (`9` families), `7/7` Golden Replays and Business UATs (`UAT-1..UAT-7`), `0` `ruff`/`mypy --strict`/`release_audit --check-goals` violations across all 7 repos (`abstract-ops == 2.0.0`, `telemetry-ops == 0.2.0`), and clean two-run `CycloneDX` SBOM reproducibility. Key risks (OOM misallocation, `DuckDB` concurrent lock contention, adversarial & PQC CBOM bypass, evidence tampering) are mitigated deterministically via `Z3` proofs, per-path `threading.Lock` + backoff, fail-closed MCP gates, and canonical SHA-256 verification (walkthroughs in [`README.md`](../README.md)).
- **Change Request (CR) Traceability:** Every feature or invariant change is tracked end-to-end across `spanskikh/RELEASES.md`, `CHANGELOG.md`, `docs/ARCHITECTURE.md`, and `docs/dev-log/YYYYMMDD-HHMMSS_cr-XXX_<slug>.(py|md)`.
- **Private-First Release & Hygiene Gate (`DEVPROCESS.md`, `CAPA-014..018`):** Repositories are validated locally and in Docker against `tests/test_release_hygiene.py` (generic `/(?:home|Users)/[A-Za-z0-9._-]+/` path leak blocking, secrets, PII, and runtime artifacts) and `sandbox_init.release_audit` (full-tree `*.py`/`*.md` Cyrillic scan, `<= 85` char string literal AST checks, and `--check-goals` 7-pillar readiness).
- **Corrective & Preventive Action (`CAPA-001..018`):** Root-cause defects (`BUG-001..015`) and defect-escape prevention rules are formally cataloged in `spanskikh/docs/DEFECTS_AND_CAPA.md`, backed by the Two-Phase Black-Box Audit Gate (`CAPA-014`).
- **Release Closure Protocol:** Each release closes with a structured retrospective (`spanskikh/docs/releases/vX.Y.Z-retrospective.md`), synchronized `pyproject.toml` version (`CAPA-011`), and logged `./scripts/run_logged.sh` verification evidence.

## 5. Test Approach, Tools, Environment & Metrics
- **Tests & Metrics — Verification Pyramid:**
  1. *Static & Hygiene Gates:* `ruff check src tests` (`0` errors), `mypy src tests --strict` (`34` files: `15` `src/` + `19` `tests/`, `0` issues), `tests/test_release_hygiene.py`, `tests/test_release_audit.py` (`--check-sdlc`, `--require-symlinks`, `--check-compliance-doc`, `--check-goals`), `tests/test_compliance_pack.py` (SHA-256 canonical digest tamper detection), and `tests/test_docs_quality.py` (`13` parametrized documentation defect classes including `*.py` Cyrillic and duplicate `CHANGELOG.md` headers).
  2. *Formal, Property & Concurrency Oracles:* `Z3` single-node (`llm_ram_gb >= 1`, `db_ram_gb >= 1`, budget overflow) and cross-node invariant proofs, `200` `Hypothesis` property cases (`150` cluster topologies + `50` `/proc/meminfo` memory telemetry profiles), `httpx.MockTransport` CEGIS loop tests, and `ThreadPoolExecutor` + `duckdb.IOException` fault-injection tests (`BUG-009`).
  3. *Multi-Agent Protocol, Adversarial & UAT Gates:* `FastMCP` `stdio` JSON-RPC client contract tests (`check_cluster_allocation`, `check_cluster_plan`, `synthesize_valid_allocation`, `record_node_memory_telemetry`), 6-hop Supervisor/Worker chain (`25` disjoint tools) with W3C `trace_id` and 7-scenario Golden Trace replay, 45-case deterministic adversarial payload regression suite across 9 families (`0` false `SAT` escapes), 7-scenario Business UAT suite (`UAT-1..UAT-7`, including `abstract-ops v2.0.0` CBOM verification in `UAT-2`), SHA-256 Release Evidence Bundle generation/verification (`sandbox_init.compliance_pack`, `6/6` product SBOMs), and `@pytest.mark.integration` live `Ollama`/`PostgreSQL`/`Mosquitto` checks (`4` live tests).
- **Empirical Baseline Metrics (`v1.0.0` + `CR-044`):**
  - **Offline Fast Suite (`pytest -v -m "not integration"`):** `113 passed, 4 deselected` (`0` `ruff` errors, `0` `mypy --strict` issues across `41` source/test files).
  - **Defect Detection Precision:** `100%` catch rate on `13` seeded documentation/hygiene counterexamples, `7` seeded secret/host-path leak fixtures, seeded `*.py` Cyrillic & `> 85` char string literal AST checks, SHA-256 payload/manifest tamper checks, and `45/45` deterministic adversarial payload regressions (`9` families, `false_sat_escapes=0`).
  - **Supply Chain:** `100%` deterministic two-run `CycloneDX` SBOM reproducibility with zero `file://`, `/home/`, or `/Users/` leakage (`sandbox_init.sbom`).
