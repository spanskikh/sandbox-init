"""DuckDB test timing telemetry collector and AST/Z3 dynamic coverage planner."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import duckdb
import z3
from pydantic import BaseModel, ConfigDict, Field

from sandbox_init.manifest import RiskRegisterEntry, load_cluster_manifest

TierName = Literal["tier-1", "tier-2", "tier-3"]
PlannerMode = Literal["static", "dynamic"]
DEFAULT_DURATION_MS = 250
DEFAULT_TIER1_BUDGET_MS = 5000
DEFAULT_TIER2_BUDGET_MS = 20000
DEFAULT_BASE_RPN = 10
AST_DIRECT_TEST_BONUS = 200
AST_TRANSITIVE_IMPACT_BONUS = 100
FLAKY_PRIORITY_BONUS = 150
_PRAGMA_SETUP = "SET memory_limit='512MB'; SET threads=2;"

_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.RLock] = {}

_HOST_HOME_RE = re.compile("/" + "home/" + r"[A-Za-z0-9._-]+/")
_HOST_USERS_RE = re.compile("/" + "Users/" + r"[A-Za-z0-9._-]+/")

_SHARED_INFRA_NAMES: frozenset[str] = frozenset(
    {
        "conftest.py",
        "pyproject.toml",
        "cluster_manifest.json",
        "_fallback_manifest.json",
        "manifest.py",
        "setup.py",
        "setup.cfg",
        "pytest.ini",
    }
)
_DOC_ONLY_SUFFIXES: frozenset[str] = frozenset({".md", ".rst", ".txt"})
_HIGH_RISK_TOKENS: tuple[str, ...] = (
    "verifier",
    "manifest",
    "redteam",
    "compliance",
    "release_audit",
    "security",
)
_SMOKE_PRIORITY_TOKENS: tuple[str, ...] = (
    "manifest",
    "verifier",
    "contracts",
    "docs_quality",
    "profile_quality",
    "test_planner",
)


def _get_path_lock(resolved_path: Path) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(resolved_path)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[resolved_path] = lock
        return lock


def _connect_with_retry(
    db_target: str,
    *,
    read_only: bool = False,
    max_attempts: int = 8,
    base_delay_s: float = 0.02,
) -> duckdb.DuckDBPyConnection:
    for attempt in range(max_attempts):
        try:
            return duckdb.connect(db_target, read_only=read_only)
        except duckdb.IOException:
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(base_delay_s * (attempt + 1))
    msg = f"Failed to open DuckDB telemetry DB: {db_target}"
    raise duckdb.IOException(msg)


def sanitize_nodeid(raw_nodeid: str) -> str:
    """Strip host home paths and normalize nodeid to repo-relative POSIX."""
    cleaned = raw_nodeid.strip().replace("\\", "/")
    cleaned = _HOST_HOME_RE.sub("~/", cleaned)
    cleaned = _HOST_USERS_RE.sub("~/", cleaned)
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _junit_case_to_nodeid(classname: str, name: str) -> str:
    cls_part = classname.strip()
    test_name = name.strip()
    if not cls_part:
        return sanitize_nodeid(test_name)
    parts = [p for p in cls_part.split(".") if p]
    if len(parts) >= 2 and parts[-1][:1].isupper():
        mod_path = "/".join(parts[:-1]) + ".py"
        raw = f"{mod_path}::{parts[-1]}::{test_name}"
    else:
        mod_path = "/".join(parts) + ".py"
        raw = f"{mod_path}::{test_name}"
    return sanitize_nodeid(raw)


def resolve_default_db_path(db_path: Path | str | None = None) -> Path | str:
    """Resolve DuckDB telemetry path from argument, env, or ../tmp default."""
    if db_path is not None and str(db_path).strip():
        raw = str(db_path).strip()
        return ":memory:" if raw == ":memory:" else Path(raw).expanduser()
    for env_key in ("TEST_TELEMETRY_DB", "TEST_TELEMETRY_DB_PATH"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return ":memory:" if env_val == ":memory:" else Path(env_val).expanduser()
    projects_root = Path(__file__).resolve().parents[3]
    return projects_root / "tmp" / "test_telemetry.duckdb"


class ParetoTestStat(BaseModel):
    """Per-test aggregated telemetry statistics from v_test_stats."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo: str = Field(min_length=1)
    nodeid: str = Field(min_length=1)
    run_count: int = Field(ge=1)
    p95_duration_ms: int = Field(ge=0)
    avg_duration_ms: int = Field(ge=0)
    max_duration_ms: int = Field(ge=0)
    failure_count: int = Field(ge=0)
    last_outcome: str = Field(min_length=1)


class RepoParetoTotal(BaseModel):
    """Latest run summary per repository for Pareto reporting."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    tier: str = Field(min_length=1)
    test_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    total_duration_ms: int = Field(ge=0)


class AstImpactEdge(BaseModel):
    """Directed static Python AST impact edge from source file to test."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_file: str = Field(min_length=1)
    target_file: str = Field(min_length=1)
    edge_kind: Literal["import", "call", "direct_test"]
    symbol: str = Field(min_length=1)


class AstImpactResult(BaseModel):
    """Deterministic static Python AST reverse-import impact analysis."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    changed_files: tuple[str, ...]
    impacted_modules: tuple[str, ...]
    impacted_tests: tuple[str, ...]
    fail_closed_full_repo: bool
    fail_closed_reasons: tuple[str, ...] = ()
    impact_edges: tuple[AstImpactEdge, ...] = ()


class NodeTelemetryRecord(BaseModel):
    """Aggregated read-only DuckDB timing and failure state for one test."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo: str = Field(min_length=1)
    nodeid: str = Field(min_length=1)
    run_count: int = Field(ge=1)
    p95_duration_ms: int = Field(ge=0)
    failure_count: int = Field(ge=0)
    pass_count: int = Field(ge=0)
    last_outcome: str = Field(min_length=1)

    @property
    def is_unhealed_failure(self) -> bool:
        """Return True when latest recorded outcome is failed or error."""
        return self.last_outcome in {"failed", "error"}

    @property
    def is_flaky(self) -> bool:
        """Return True when node has both failed/error and passed runs."""
        return self.failure_count > 0 and self.pass_count > 0


class DynamicTestRationale(BaseModel):
    """Per-test coverage rationale explaining why a test was selected."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo: str = Field(min_length=1)
    nodeid: str = Field(min_length=1)
    est_duration_ms: int = Field(ge=0)
    rpn_score: int = Field(ge=1)
    ast_impact_bonus: int = Field(ge=0)
    flaky_bonus: int = Field(ge=0)
    priority_score: int = Field(ge=1)
    matched_risk_ids: tuple[str, ...] = ()
    matched_ast_edges: tuple[AstImpactEdge, ...] = ()
    pinned: bool = False
    pinned_reason: str | None = None
    is_flaky: bool = False
    last_outcome: str | None = None


class DynamicCoveragePlan(BaseModel):
    """Deterministic Z3 QF_LIA dynamic coverage plan and rationale report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["dynamic"] = "dynamic"
    budget_ms: int = Field(ge=0)
    selected_nodeids: tuple[str, ...]
    skipped_nodeids: tuple[str, ...]
    pinned_failure_nodeids: tuple[str, ...] = ()
    pinned_overflow_nodeids: tuple[str, ...] = ()
    estimated_total_ms: int = Field(ge=0)
    total_rpn_covered: int = Field(ge=0)
    total_priority_score: int = Field(ge=0)
    matched_risk_ids: tuple[str, ...] = ()
    matched_ast_edges: tuple[AstImpactEdge, ...] = ()
    rationale: tuple[DynamicTestRationale, ...] = ()
    z3_status: Literal["SAT", "UNSAT"]
    unsat_core: tuple[str, ...] = ()
    escalation_code: Literal["ESC-03"] | None = None
    overflow_ms: int = Field(default=0, ge=0)
    cold_start: bool = False
    fail_closed_full_repo: bool = False


class TestCaseSpec(BaseModel):
    """Candidate test specification for tiered Z3 coverage planning."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo: str = Field(min_length=1)
    nodeid: str = Field(min_length=1)
    est_duration_ms: int | None = Field(default=None, ge=0)
    risk_weight: int = Field(default=10, ge=1)
    is_slow: bool = False
    pinned: bool = False


class TestExecutionPlan(BaseModel):
    """Deterministic Z3-verified execution plan for a tier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tier: TierName
    budget_ms: int | None
    selected_nodeids: tuple[str, ...]
    skipped_nodeids: tuple[str, ...]
    estimated_total_ms: int = Field(ge=0)
    total_risk_weight: int = Field(ge=0)
    z3_status: Literal["SAT", "UNSAT"]
    unsat_core: tuple[str, ...] = ()
    cold_start: bool = False
    fail_closed_full_repo: bool = False


class TestTelemetryStore:
    """Thread-safe local DuckDB store for offline pytest timing telemetry."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        resolved_target = resolve_default_db_path(db_path)
        if str(resolved_target) == ":memory:":
            self._is_memory = True
            self._db_target = ":memory:"
            self._lock = threading.RLock()
            self._memory_conn: duckdb.DuckDBPyConnection | None = duckdb.connect(
                ":memory:"
            )
            self._memory_conn.execute(_PRAGMA_SETUP)
            self._init_schema(self._memory_conn)
        else:
            resolved = Path(resolved_target).resolve()
            resolved.parent.mkdir(parents=True, exist_ok=True)
            self._is_memory = False
            self._db_target = str(resolved)
            self._lock = _get_path_lock(resolved)
            self._memory_conn = None
            with self._session() as conn:
                self._init_schema(conn)

    @property
    def db_target(self) -> str:
        """Return resolved DuckDB target string."""
        return self._db_target

    @contextmanager
    def _session(
        self, *, read_only: bool = False
    ) -> Iterator[duckdb.DuckDBPyConnection]:
        with self._lock:
            if self._is_memory:
                if self._memory_conn is None:
                    raise RuntimeError("In-memory telemetry store is closed")
                yield self._memory_conn
                return
            conn = _connect_with_retry(self._db_target, read_only=read_only)
            try:
                if not read_only:
                    conn.execute(_PRAGMA_SETUP)
                yield conn
            finally:
                conn.close()

    @staticmethod
    def _init_schema(conn: duckdb.DuckDBPyConnection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS test_runs (
                run_id VARCHAR PRIMARY KEY,
                repo VARCHAR NOT NULL,
                git_sha VARCHAR NOT NULL,
                tier VARCHAR NOT NULL,
                total_duration_ms INTEGER NOT NULL,
                test_count INTEGER NOT NULL,
                failed_count INTEGER NOT NULL,
                recorded_at TIMESTAMP NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS test_timings (
                run_id VARCHAR NOT NULL,
                repo VARCHAR NOT NULL,
                nodeid VARCHAR NOT NULL,
                duration_ms INTEGER NOT NULL,
                outcome VARCHAR NOT NULL,
                recorded_at TIMESTAMP NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_timings_run ON test_timings(run_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_timings_repo_node "
            "ON test_timings(repo, nodeid)"
        )
        conn.execute(
            """
            CREATE OR REPLACE VIEW v_test_stats AS
            SELECT
                repo,
                nodeid,
                CAST(COUNT(*) AS INTEGER) AS run_count,
                CAST(
                    CEIL(QUANTILE_CONT(duration_ms, 0.95)) AS INTEGER
                ) AS p95_duration_ms,
                CAST(CEIL(AVG(duration_ms)) AS INTEGER) AS avg_duration_ms,
                CAST(MAX(duration_ms) AS INTEGER) AS max_duration_ms,
                CAST(
                    SUM(
                        CASE
                            WHEN outcome IN ('failed', 'error') THEN 1
                            ELSE 0
                        END
                    ) AS INTEGER
                ) AS failure_count,
                ARG_MAX(outcome, recorded_at) AS last_outcome,
                MAX(recorded_at) AS last_recorded_at
            FROM test_timings
            GROUP BY repo, nodeid
            """
        )

    def ingest_junit_xml(
        self,
        xml_path: Path | str,
        *,
        repo: str,
        run_id: str | None = None,
        git_sha: str = "HEAD",
        tier: str = "tier-3",
    ) -> int:
        """Atomically parse and upsert a JUnit XML file into DuckDB."""
        path = Path(xml_path)
        tree = ET.parse(path)
        root = tree.getroot()

        cases = root.findall(".//testcase")
        effective_run_id = (
            run_id.strip()
            if run_id is not None and run_id.strip()
            else f"{repo}-{path.stem}-{uuid4().hex[:8]}"
        )
        recorded_at = datetime.now(tz=UTC).replace(tzinfo=None)

        rows: list[tuple[str, str, str, int, str, datetime]] = []
        total_ms = 0
        failed_count = 0

        for case in cases:
            classname = case.attrib.get("classname", "")
            name = case.attrib.get("name", "")
            raw_time = case.attrib.get("time", "0")
            try:
                dur_ms = max(0, round(float(raw_time) * 1000.0))
            except ValueError:
                dur_ms = 0

            if case.find("failure") is not None:
                outcome = "failed"
                failed_count += 1
            elif case.find("error") is not None:
                outcome = "error"
                failed_count += 1
            elif case.find("skipped") is not None:
                outcome = "skipped"
            else:
                outcome = "passed"

            nodeid = _junit_case_to_nodeid(classname, name)
            total_ms += dur_ms
            rows.append(
                (effective_run_id, repo, nodeid, dur_ms, outcome, recorded_at)
            )

        with self._session() as conn:
            conn.execute("BEGIN TRANSACTION")
            try:
                conn.execute(
                    "DELETE FROM test_timings WHERE run_id = ?",
                    [effective_run_id],
                )
                conn.execute(
                    "DELETE FROM test_runs WHERE run_id = ?",
                    [effective_run_id],
                )
                conn.execute(
                    "INSERT INTO test_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        effective_run_id,
                        repo,
                        git_sha,
                        tier,
                        total_ms,
                        len(rows),
                        failed_count,
                        recorded_at,
                    ],
                )
                if rows:
                    conn.executemany(
                        "INSERT INTO test_timings VALUES (?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return len(rows)

    def get_pareto_tests(
        self,
        *,
        repo: str | None = None,
        limit: int = 25,
    ) -> list[ParetoTestStat]:
        """Return slowest tests ordered by p95_duration_ms descending."""
        with self._session() as conn:
            if repo is not None:
                raw_rows = conn.execute(
                    """
                    SELECT repo, nodeid, run_count, p95_duration_ms,
                           avg_duration_ms, max_duration_ms,
                           failure_count, last_outcome
                    FROM v_test_stats
                    WHERE repo = ?
                    ORDER BY p95_duration_ms DESC, nodeid ASC
                    LIMIT ?
                    """,
                    [repo, limit],
                ).fetchall()
            else:
                raw_rows = conn.execute(
                    """
                    SELECT repo, nodeid, run_count, p95_duration_ms,
                           avg_duration_ms, max_duration_ms,
                           failure_count, last_outcome
                    FROM v_test_stats
                    ORDER BY p95_duration_ms DESC, repo ASC, nodeid ASC
                    LIMIT ?
                    """,
                    [limit],
                ).fetchall()
        return [
            ParetoTestStat(
                repo=str(r[0]),
                nodeid=str(r[1]),
                run_count=int(r[2]),
                p95_duration_ms=int(r[3]),
                avg_duration_ms=int(r[4]),
                max_duration_ms=int(r[5]),
                failure_count=int(r[6]),
                last_outcome=str(r[7]),
            )
            for r in raw_rows
        ]

    def get_repo_totals(self) -> list[RepoParetoTotal]:
        """Return latest run timing totals per repository."""
        with self._session() as conn:
            raw_rows = conn.execute(
                """
                SELECT r.repo, r.run_id, r.tier, r.test_count,
                       r.failed_count, r.total_duration_ms
                FROM test_runs AS r
                INNER JOIN (
                    SELECT repo, MAX(recorded_at) AS max_ts
                    FROM test_runs
                    GROUP BY repo
                ) AS latest
                  ON r.repo = latest.repo AND r.recorded_at = latest.max_ts
                ORDER BY r.total_duration_ms DESC, r.repo ASC
                """
            ).fetchall()
        seen: set[str] = set()
        totals: list[RepoParetoTotal] = []
        for row in raw_rows:
            rname = str(row[0])
            if rname in seen:
                continue
            seen.add(rname)
            totals.append(
                RepoParetoTotal(
                    repo=rname,
                    run_id=str(row[1]),
                    tier=str(row[2]),
                    test_count=int(row[3]),
                    failed_count=int(row[4]),
                    total_duration_ms=int(row[5]),
                )
            )
        return totals

    def get_repo_baseline_ms(
        self, repo: str, *, tier: str = "tier-3"
    ) -> int | None:
        """Return latest green tier-3 total duration for ESC-03 checks."""
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT total_duration_ms
                FROM test_runs
                WHERE repo = ? AND tier = ? AND failed_count = 0
                ORDER BY recorded_at DESC
                LIMIT 1
                """,
                [repo, tier],
            ).fetchone()
        return int(row[0]) if row is not None else None

    def close(self) -> None:
        """Close in-memory DuckDB connection if open."""
        with self._lock:
            if self._memory_conn is not None:
                self._memory_conn.close()
                self._memory_conn = None


def _normalize_rel_path(raw: str) -> str:
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_test_file(rel_posix: str) -> bool:
    parts = Path(rel_posix).parts
    if not parts or parts[0] != "tests":
        return False
    name = parts[-1]
    return name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py")
    )


def _path_to_module_name(rel_posix: str) -> str:
    path = Path(rel_posix)
    parts = list(path.parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if not parts:
        return ""
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    elif parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    return ".".join(parts)


def _extract_imported_modules(
    tree: ast.AST,
    current_mod: str,
    is_package_init: bool,
) -> set[str]:
    imported: set[str] = set()
    pkg_parts = (
        current_mod.split(".")
        if is_package_init and current_mod
        else current_mod.split(".")[:-1]
    )

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name.strip()
                if mod:
                    imported.add(mod)
        elif isinstance(node, ast.ImportFrom):
            level = node.level or 0
            base_mod = (node.module or "").strip()
            if level > 0:
                trim = level - 1
                prefix_parts = (
                    pkg_parts[: len(pkg_parts) - trim]
                    if trim <= len(pkg_parts)
                    else []
                )
                if base_mod:
                    resolved = ".".join([*prefix_parts, base_mod])
                else:
                    resolved = ".".join(prefix_parts)
            else:
                resolved = base_mod

            if resolved:
                imported.add(resolved)
                for alias in node.names:
                    if alias.name != "*":
                        imported.add(f"{resolved}.{alias.name}")
            else:
                for alias in node.names:
                    if alias.name != "*":
                        imported.add(alias.name)
    return imported


def _extract_public_definitions(tree: ast.Module) -> set[str]:
    """Extract top-level public function and class names from a module AST."""
    defs: set[str] = set()
    for stmt in tree.body:
        if isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            if not stmt.name.startswith("_"):
                defs.add(stmt.name)
    return defs


def _extract_called_symbols(tree: ast.AST) -> set[str]:
    """Extract statically referenced call target names from an AST."""
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                called.add(node.func.attr)
    return called


def load_risk_register(
    manifest_path: Path | str | None = None,
) -> tuple[RiskRegisterEntry, ...]:
    """Load Z3-verified FMEA Risk Register entries strictly offline.

    Args:
        manifest_path: Optional override path to cluster_manifest.json.

    Returns:
        Tuple of validated RiskRegisterEntry records from the manifest.
    """
    manifest = load_cluster_manifest(manifest_path, verify=True)
    return manifest.risk_register


def score_node_risk_rpn(
    repo: str,
    nodeid: str,
    risk_register: Sequence[RiskRegisterEntry],
    *,
    linked_sources: Sequence[str] = (),
) -> tuple[int, tuple[str, ...]]:
    """Compute cumulative RPN score and matched risk IDs for a test node.

    Args:
        repo: Target repository name.
        nodeid: Repo-relative POSIX pytest node identifier.
        risk_register: Sequence of RiskRegisterEntry rules to match.
        linked_sources: Optional AST-linked source file paths.

    Returns:
        Tuple of (rpn_score >= DEFAULT_BASE_RPN, sorted matched risk IDs).
    """
    haystacks = [nodeid.lower(), *(src.lower() for src in linked_sources)]
    matched_by_id: dict[str, int] = {}
    for entry in risk_register:
        if entry.repo not in ("*", repo):
            continue
        if any(
            pat.lower() in hay
            for pat in entry.module_patterns
            for hay in haystacks
        ):
            matched_by_id[entry.risk_id] = entry.rpn
    if not matched_by_id:
        return DEFAULT_BASE_RPN, ()
    return sum(matched_by_id.values()), tuple(sorted(matched_by_id))


def analyze_ast_impact(
    repo_root: Path | str,
    changed_files: Sequence[str],
) -> AstImpactResult:
    """Compute static Python AST import/call/direct test impact (fail-closed)."""
    root = Path(repo_root).resolve()
    normalized = tuple(
        sorted({_normalize_rel_path(p) for p in changed_files if p.strip()})
    )

    py_files: list[str] = []
    for base_name in ("src", "tests"):
        base_dir = root / base_name
        if not base_dir.is_dir():
            continue
        for py_path in sorted(base_dir.rglob("*.py")):
            if "__pycache__" in py_path.parts:
                continue
            py_files.append(py_path.relative_to(root).as_posix())

    all_tests = tuple(sorted(p for p in py_files if _is_test_file(p)))
    if not normalized:
        return AstImpactResult(
            changed_files=(),
            impacted_modules=(),
            impacted_tests=(),
            fail_closed_full_repo=False,
        )

    # INVARIANT: Shared infrastructure edits always escalate to full repo.
    infra_reasons: list[str] = []
    for rel in normalized:
        name = Path(rel).name
        if name in _SHARED_INFRA_NAMES:
            infra_reasons.append(f"shared-infra:{rel}")
    if infra_reasons:
        return AstImpactResult(
            changed_files=normalized,
            impacted_modules=tuple(sorted(py_files)),
            impacted_tests=all_tests,
            fail_closed_full_repo=True,
            fail_closed_reasons=tuple(sorted(infra_reasons)),
        )

    if all(Path(rel).suffix.lower() in _DOC_ONLY_SUFFIXES for rel in normalized):
        return AstImpactResult(
            changed_files=normalized,
            impacted_modules=(),
            impacted_tests=(),
            fail_closed_full_repo=False,
        )

    non_py_other = [
        rel
        for rel in normalized
        if Path(rel).suffix.lower() not in {".py", *_DOC_ONLY_SUFFIXES}
    ]
    if non_py_other:
        reasons = tuple(f"non-python-config:{rel}" for rel in non_py_other)
        return AstImpactResult(
            changed_files=normalized,
            impacted_modules=tuple(sorted(py_files)),
            impacted_tests=all_tests,
            fail_closed_full_repo=True,
            fail_closed_reasons=reasons,
        )

    graph_files = sorted(
        set(py_files)
        | {rel for rel in normalized if rel.endswith(".py") and (root / rel).is_file()}
    )
    mod_to_file: dict[str, str] = {}
    for rel in graph_files:
        mod_name = _path_to_module_name(rel)
        if mod_name:
            mod_to_file[mod_name] = rel

    reverse_edges: dict[str, set[str]] = {rel: set() for rel in graph_files}
    file_defs: dict[str, set[str]] = {}
    test_calls: dict[str, set[str]] = {}
    symbol_to_sources: dict[str, set[str]] = {}
    syntax_reasons: list[str] = []

    for rel in graph_files:
        full_path = root / rel
        try:
            source = full_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)
        except (SyntaxError, OSError) as exc:
            syntax_reasons.append(f"syntax-error:{rel}:{type(exc).__name__}")
            continue

        cur_mod = _path_to_module_name(rel)
        is_init = Path(rel).name == "__init__.py"
        imported_mods = _extract_imported_modules(tree, cur_mod, is_init)
        for imp in imported_mods:
            parts = imp.split(".")
            for cut in range(len(parts), 0, -1):
                candidate = ".".join(parts[:cut])
                target = mod_to_file.get(candidate)
                if target is not None and target != rel:
                    reverse_edges[target].add(rel)

        if _is_test_file(rel):
            test_calls[rel] = _extract_called_symbols(tree)
        else:
            pub_defs = _extract_public_definitions(tree)
            file_defs[rel] = pub_defs
            for sym in pub_defs:
                symbol_to_sources.setdefault(sym, set()).add(rel)

    if syntax_reasons:
        return AstImpactResult(
            changed_files=normalized,
            impacted_modules=tuple(sorted(graph_files)),
            impacted_tests=all_tests,
            fail_closed_full_repo=True,
            fail_closed_reasons=tuple(sorted(syntax_reasons)),
        )

    seeds = [rel for rel in normalized if rel.endswith(".py")]
    visited: set[str] = set()
    edge_set: set[AstImpactEdge] = set()

    for seed in seeds:
        if _is_test_file(seed):
            visited.add(seed)
            edge_set.add(
                AstImpactEdge(
                    source_file=seed,
                    target_file=seed,
                    edge_kind="direct_test",
                    symbol=Path(seed).stem,
                )
            )
            continue

        local_seen: set[str] = set()
        queue: deque[str] = deque([seed])
        while queue:
            cur = queue.popleft()
            if cur in local_seen:
                continue
            local_seen.add(cur)
            for dependent in sorted(reverse_edges.get(cur, set())):
                if dependent not in local_seen:
                    queue.append(dependent)
        visited |= local_seen

        seed_symbol = _path_to_module_name(seed) or Path(seed).stem
        seed_defs = file_defs.get(seed, set())
        for rel in sorted(local_seen):
            if not _is_test_file(rel):
                continue
            edge_set.add(
                AstImpactEdge(
                    source_file=seed,
                    target_file=rel,
                    edge_kind="import",
                    symbol=seed_symbol,
                )
            )
            called_here = test_calls.get(rel, set())
            for sym in sorted(seed_defs & called_here):
                edge_set.add(
                    AstImpactEdge(
                        source_file=seed,
                        target_file=rel,
                        edge_kind="call",
                        symbol=sym,
                    )
                )

        # NOTE: Match unique >=6-char symbols called without explicit import.
        for sym in sorted(seed_defs):
            if len(sym) < 6 or symbol_to_sources.get(sym) != {seed}:
                continue
            for test_rel in all_tests:
                if sym in test_calls.get(test_rel, set()):
                    visited.add(test_rel)
                    edge_set.add(
                        AstImpactEdge(
                            source_file=seed,
                            target_file=test_rel,
                            edge_kind="call",
                            symbol=sym,
                        )
                    )

    impacted_tests = tuple(sorted(rel for rel in visited if _is_test_file(rel)))
    sorted_edges = tuple(
        sorted(
            edge_set,
            key=lambda e: (e.target_file, e.source_file, e.edge_kind, e.symbol),
        )
    )
    return AstImpactResult(
        changed_files=normalized,
        impacted_modules=tuple(sorted(visited)),
        impacted_tests=impacted_tests,
        fail_closed_full_repo=False,
        impact_edges=sorted_edges,
    )


def _load_manifest_budgets() -> tuple[int, int]:
    try:
        manifest = load_cluster_manifest(verify=False)
        tiers = manifest.execution_tiers
        if tiers is not None:
            t1 = tiers.get("tier-1")
            t2 = tiers.get("tier-2")
            b1 = (
                int(t1.max_budget_ms)
                if t1 is not None and t1.max_budget_ms is not None
                else DEFAULT_TIER1_BUDGET_MS
            )
            b2 = (
                int(t2.max_budget_ms)
                if t2 is not None and t2.max_budget_ms is not None
                else DEFAULT_TIER2_BUDGET_MS
            )
            return b1, b2
    except Exception:
        pass
    return DEFAULT_TIER1_BUDGET_MS, DEFAULT_TIER2_BUDGET_MS


def _compute_risk_weight(
    nodeid: str,
    *,
    last_outcome: str | None = None,
    directly_modified: bool = False,
) -> int:
    weight = 10
    lowered = nodeid.lower()
    if any(tok in lowered for tok in _HIGH_RISK_TOKENS):
        weight += 30
    if last_outcome in {"failed", "error"}:
        weight += 40
    if directly_modified:
        weight += 15
    return weight


def _has_slow_decorator(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        if isinstance(dec, ast.Attribute) and dec.attr == "slow":
            return True
        if isinstance(dec, ast.Call):
            func = dec.func
            if isinstance(func, ast.Attribute) and func.attr == "slow":
                return True
    return False


def discover_repo_test_cases(
    repo_root: Path | str,
    *,
    repo_name: str,
    test_files: Sequence[str] | None = None,
    directly_modified_tests: Sequence[str] = (),
    telemetry_map: dict[tuple[str, str], tuple[int, str]] | None = None,
) -> list[TestCaseSpec]:
    """Discover offline test cases via AST and enrich with telemetry."""
    root = Path(repo_root).resolve()
    mod_set = set(directly_modified_tests)
    if test_files is None:
        tests_dir = root / "tests"
        discovered_files = (
            sorted(
                p.relative_to(root).as_posix()
                for p in tests_dir.rglob("*.py")
                if "__pycache__" not in p.parts
                and _is_test_file(p.relative_to(root).as_posix())
            )
            if tests_dir.is_dir()
            else []
        )
    else:
        discovered_files = sorted(set(test_files))

    tmap = telemetry_map or {}
    specs: list[TestCaseSpec] = []
    for rel in discovered_files:
        full_path = root / rel
        if not full_path.is_file():
            continue
        try:
            tree = ast.parse(full_path.read_text(encoding="utf-8"), filename=rel)
        except (SyntaxError, OSError):
            continue

        file_is_slow = False
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and target.id == "pytestmark":
                        if "slow" in ast.dump(stmt.value):
                            file_is_slow = True

        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not stmt.name.startswith("test_"):
                    continue
                is_integration = any(
                    "integration" in ast.dump(dec) for dec in stmt.decorator_list
                )
                if is_integration:
                    continue
                is_slow = file_is_slow or _has_slow_decorator(stmt)
                base_nodeid = f"{rel}::{stmt.name}"
                # Match exact or parametrized telemetry records
                matched_keys = sorted(
                    k
                    for k in tmap
                    if k[0] == repo_name
                    and (
                        k[1] == base_nodeid
                        or k[1].startswith(f"{base_nodeid}[")
                    )
                )
                if matched_keys:
                    for key in matched_keys:
                        dur_ms, last_out = tmap[key]
                        specs.append(
                            TestCaseSpec(
                                repo=repo_name,
                                nodeid=key[1],
                                est_duration_ms=dur_ms,
                                risk_weight=_compute_risk_weight(
                                    key[1],
                                    last_outcome=last_out,
                                    directly_modified=(rel in mod_set),
                                ),
                                is_slow=is_slow,
                            )
                        )
                else:
                    specs.append(
                        TestCaseSpec(
                            repo=repo_name,
                            nodeid=base_nodeid,
                            est_duration_ms=None,
                            risk_weight=_compute_risk_weight(
                                base_nodeid,
                                directly_modified=(rel in mod_set),
                            ),
                            is_slow=is_slow,
                        )
                    )
    return specs


class TestCoveragePlanner:
    """Deterministic risk-weighted Z3 (QF_LIA) tiered test coverage planner."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        budget_tier_1_ms: int | None = None,
        budget_tier_2_ms: int | None = None,
        default_duration_ms: int = DEFAULT_DURATION_MS,
    ) -> None:
        self._db_target = resolve_default_db_path(db_path)
        manifest_b1, manifest_b2 = _load_manifest_budgets()
        self.budget_tier_1_ms = (
            manifest_b1 if budget_tier_1_ms is None else int(budget_tier_1_ms)
        )
        self.budget_tier_2_ms = (
            manifest_b2 if budget_tier_2_ms is None else int(budget_tier_2_ms)
        )
        self.default_duration_ms = int(default_duration_ms)

    def _read_telemetry_snapshot(
        self,
    ) -> tuple[bool, dict[tuple[str, str], tuple[int, str]]]:
        """Read-only telemetry load; never creates missing DB on cold start."""
        if str(self._db_target) == ":memory:":
            return True, {}
        path = Path(self._db_target)
        if not path.is_file():
            return True, {}
        conn = _connect_with_retry(str(path), read_only=True)
        try:
            rows = conn.execute(
                "SELECT repo, nodeid, p95_duration_ms, last_outcome "
                "FROM v_test_stats"
            ).fetchall()
        except duckdb.Error:
            return True, {}
        finally:
            conn.close()
        mapping = {
            (str(r[0]), str(r[1])): (int(r[2]), str(r[3])) for r in rows
        }
        return False, mapping

    def _read_detailed_telemetry(
        self,
    ) -> tuple[bool, dict[tuple[str, str], NodeTelemetryRecord]]:
        """Read-only DuckDB timing/failure load; never creates absent DB."""
        if str(self._db_target) == ":memory:":
            return True, {}
        path = Path(self._db_target)
        if not path.is_file():
            return True, {}
        try:
            conn = _connect_with_retry(str(path), read_only=True)
        except duckdb.Error:
            return True, {}
        try:
            rows = conn.execute(
                """
                SELECT
                    repo,
                    nodeid,
                    CAST(COUNT(*) AS INTEGER) AS run_count,
                    CAST(
                        CEIL(QUANTILE_CONT(duration_ms, 0.95)) AS INTEGER
                    ) AS p95_duration_ms,
                    CAST(
                        SUM(
                            CASE
                                WHEN outcome IN ('failed', 'error') THEN 1
                                ELSE 0
                            END
                        ) AS INTEGER
                    ) AS failure_count,
                    CAST(
                        SUM(CASE WHEN outcome = 'passed' THEN 1 ELSE 0 END)
                        AS INTEGER
                    ) AS pass_count,
                    ARG_MAX(outcome, recorded_at) AS last_outcome
                FROM test_timings
                GROUP BY repo, nodeid
                """
            ).fetchall()
        except duckdb.Error:
            return True, {}
        finally:
            conn.close()
        if not rows:
            return True, {}
        mapping: dict[tuple[str, str], NodeTelemetryRecord] = {}
        for row in rows:
            rec = NodeTelemetryRecord(
                repo=str(row[0]),
                nodeid=str(row[1]),
                run_count=int(row[2]),
                p95_duration_ms=int(row[3]),
                failure_count=int(row[4]),
                pass_count=int(row[5]),
                last_outcome=str(row[6]),
            )
            mapping[(rec.repo, rec.nodeid)] = rec
        return False, mapping

    @staticmethod
    def _verify_dynamic_feasibility(
        ordered: list[TestCaseSpec],
        durations: list[int],
        pinned_indices: set[int],
        *,
        budget_ms: int,
        exclude_slow: bool,
    ) -> tuple[str, ...]:
        """Prove hard budget/pin feasibility via tracked Z3 QF_LIA solver."""
        solver = z3.Solver()
        solver.set(unsat_core=True)

        x_vars = [z3.Int(f"dx_{i}") for i in range(len(ordered))]
        for x_var in x_vars:
            solver.add(x_var >= 0, x_var <= 1)

        atom_budget = z3.Bool("inv_budget_within_limit")
        atom_pinned = z3.Bool("inv_pinned_failures_included")
        assumptions: list[z3.BoolRef] = [atom_budget, atom_pinned]

        budget_expr = (
            z3.Sum(
                [
                    z3.IntVal(d) * xv
                    for d, xv in zip(durations, x_vars, strict=True)
                ]
            )
            <= z3.IntVal(budget_ms)
            if x_vars
            else z3.BoolVal(True)
        )
        solver.add(z3.Implies(atom_budget, budget_expr))

        pinned_terms = [x_vars[i] == 1 for i in sorted(pinned_indices)]
        pinned_expr = z3.And(pinned_terms) if pinned_terms else z3.BoolVal(True)
        solver.add(z3.Implies(atom_pinned, pinned_expr))

        if exclude_slow:
            atom_slow = z3.Bool("inv_slow_excluded")
            slow_terms = [
                x_vars[i] == 0
                for i, spec in enumerate(ordered)
                if spec.is_slow
            ]
            slow_expr = z3.And(slow_terms) if slow_terms else z3.BoolVal(True)
            solver.add(z3.Implies(atom_slow, slow_expr))
            assumptions.append(atom_slow)

        if solver.check(*assumptions) == z3.sat:
            return ()
        return tuple(sorted(str(c) for c in solver.unsat_core()))

    @staticmethod
    def _select_dynamic_under_budget(
        ordered: list[TestCaseSpec],
        durations: list[int],
        priorities: list[int],
        pinned_indices: set[int],
        *,
        budget_ms: int,
        exclude_slow: bool,
    ) -> set[int]:
        """Maximize priority under budget with exact lexicographic tie-break."""
        selected: set[int] = set(pinned_indices)
        used_ms = sum(durations[i] for i in selected)
        optional = [
            i
            for i, spec in enumerate(ordered)
            if i not in selected and (not exclude_slow or not spec.is_slow)
        ]
        if not optional:
            return selected

        remaining_budget = budget_ms - used_ms
        if remaining_budget < 0:
            return selected

        if len(optional) <= 64:
            opt = z3.Optimize()
            # INVARIANT: Lexicographic priority yields unique permutation-safe ties.
            opt.set("priority", "lex")
            opt.set("timeout", 2000)
            vars_map: dict[int, z3.ArithRef] = {}
            for idx in optional:
                v = z3.Int(f"dpick_{idx}")
                opt.add(v >= 0, v <= 1)
                vars_map[idx] = v

            opt.add(
                z3.Sum(
                    [z3.IntVal(durations[i]) * vars_map[i] for i in optional]
                )
                <= z3.IntVal(remaining_budget)
            )
            opt.maximize(
                z3.Sum(
                    [z3.IntVal(priorities[i]) * vars_map[i] for i in optional]
                )
            )
            opt.minimize(
                z3.Sum(
                    [z3.IntVal(durations[i]) * vars_map[i] for i in optional]
                )
            )
            for idx in optional:
                opt.maximize(vars_map[idx])

            if opt.check() == z3.sat:
                model = opt.model()
                for idx in optional:
                    val = model.eval(vars_map[idx], model_completion=True)
                    if str(val) == "1":
                        selected.add(idx)
                return selected

        ranked = sorted(
            optional,
            key=lambda i: (
                -(priorities[i] / max(durations[i], 1)),
                -priorities[i],
                durations[i],
                ordered[i].repo,
                ordered[i].nodeid,
            ),
        )
        rem = remaining_budget
        for idx in ranked:
            if durations[idx] <= rem:
                selected.add(idx)
                rem -= durations[idx]
        return selected

    @staticmethod
    def _verify_selected_dynamic_plan_z3(
        ordered: list[TestCaseSpec],
        durations: list[int],
        pinned_indices: set[int],
        selected_indices: set[int],
        *,
        budget_ms: int,
        exclude_slow: bool,
    ) -> tuple[Literal["SAT", "UNSAT"], tuple[str, ...]]:
        """Formally verify final dynamic selection via tracked Z3 QF_LIA."""
        solver = z3.Solver()
        solver.set(unsat_core=True)

        x_vars: list[z3.ArithRef] = []
        for i in range(len(ordered)):
            xv = z3.Int(f"dsel_{i}")
            solver.add(xv == (1 if i in selected_indices else 0))
            x_vars.append(xv)

        invariants: list[tuple[str, Any]] = [
            (
                "inv_selected_subset_valid",
                z3.BoolVal(selected_indices.issubset(set(range(len(ordered))))),
            ),
            (
                "inv_budget_within_limit",
                (
                    z3.Sum(
                        [
                            z3.IntVal(d) * xv
                            for d, xv in zip(durations, x_vars, strict=True)
                        ]
                    )
                    <= z3.IntVal(budget_ms)
                )
                if x_vars
                else z3.BoolVal(True),
            ),
            (
                "inv_pinned_failures_included",
                (
                    z3.And([x_vars[i] == 1 for i in sorted(pinned_indices)])
                    if pinned_indices
                    else z3.BoolVal(True)
                ),
            ),
        ]
        if exclude_slow:
            slow_terms = [
                x_vars[i] == 0
                for i, spec in enumerate(ordered)
                if spec.is_slow
            ]
            invariants.append(
                (
                    "inv_slow_excluded",
                    z3.And(slow_terms) if slow_terms else z3.BoolVal(True),
                )
            )

        assumptions: list[z3.BoolRef] = []
        for label, expr in invariants:
            atom = z3.Bool(label)
            assumptions.append(atom)
            solver.add(z3.Implies(atom, expr))

        if solver.check(*assumptions) == z3.sat:
            return "SAT", ()
        core = tuple(sorted(str(c) for c in solver.unsat_core()))
        return "UNSAT", core

    def _resolve_duration(
        self,
        spec: TestCaseSpec,
        telemetry_map: dict[tuple[str, str], tuple[int, str]],
    ) -> int:
        if spec.est_duration_ms is not None:
            return int(spec.est_duration_ms)
        hit = telemetry_map.get((spec.repo, spec.nodeid))
        if hit is not None:
            return hit[0]
        return self.default_duration_ms

    @staticmethod
    def _verify_pinned_feasibility(
        ordered: list[TestCaseSpec],
        durations: list[int],
        *,
        budget_ms: int,
        exclude_slow: bool,
    ) -> list[str]:
        """Check pinned test feasibility with tracked Z3 QF_LIA unsat_core."""
        solver = z3.Solver()
        solver.set(unsat_core=True)

        x_vars = [z3.Int(f"x_{i}") for i in range(len(ordered))]
        for x_var in x_vars:
            solver.add(x_var >= 0, x_var <= 1)

        atom_budget = z3.Bool("inv_budget_within_limit")
        atom_pinned = z3.Bool("inv_pinned_tests_included")
        atom_slow = z3.Bool("inv_tier1_excludes_slow")

        budget_expr = (
            z3.Sum([z3.IntVal(d) * x for d, x in zip(durations, x_vars, strict=True)])
            <= z3.IntVal(budget_ms)
            if x_vars
            else z3.BoolVal(True)
        )
        solver.add(z3.Implies(atom_budget, budget_expr))

        pinned_terms = [
            x_vars[i] == 1 for i, spec in enumerate(ordered) if spec.pinned
        ]
        pinned_expr = z3.And(pinned_terms) if pinned_terms else z3.BoolVal(True)
        solver.add(z3.Implies(atom_pinned, pinned_expr))

        slow_terms = (
            [x_vars[i] == 0 for i, spec in enumerate(ordered) if spec.is_slow]
            if exclude_slow
            else []
        )
        slow_expr = z3.And(slow_terms) if slow_terms else z3.BoolVal(True)
        solver.add(z3.Implies(atom_slow, slow_expr))

        assumptions = [atom_budget, atom_pinned, atom_slow]
        if solver.check(*assumptions) == z3.sat:
            return []
        return sorted(str(c) for c in solver.unsat_core())

    @staticmethod
    def _select_under_budget(
        ordered: list[TestCaseSpec],
        durations: list[int],
        *,
        budget_ms: int,
        exclude_slow: bool,
        forced_indices: set[int],
    ) -> set[int]:
        """Deterministically maximize risk weight within budget_ms."""
        selected: set[int] = set(forced_indices)
        used_ms = sum(durations[i] for i in selected)

        optional = [
            i
            for i, spec in enumerate(ordered)
            if i not in selected and (not exclude_slow or not spec.is_slow)
        ]
        if not optional:
            return selected

        remaining_budget = budget_ms - used_ms
        if remaining_budget <= 0:
            return selected

        if len(optional) <= 64:
            opt = z3.Optimize()
            vars_map: dict[int, z3.ArithRef] = {}
            for idx in optional:
                v = z3.Int(f"pick_{idx}")
                opt.add(v >= 0, v <= 1)
                vars_map[idx] = v

            opt.add(
                z3.Sum([z3.IntVal(durations[i]) * vars_map[i] for i in optional])
                <= z3.IntVal(remaining_budget)
            )
            opt.maximize(
                z3.Sum(
                    [
                        z3.IntVal(ordered[i].risk_weight) * vars_map[i]
                        for i in optional
                    ]
                )
            )
            opt.minimize(
                z3.Sum([z3.IntVal(durations[i]) * vars_map[i] for i in optional])
            )
            count = len(optional)
            opt.maximize(
                z3.Sum(
                    [
                        z3.IntVal(count - pos) * vars_map[i]
                        for pos, i in enumerate(optional)
                    ]
                )
            )
            if opt.check() == z3.sat:
                model = opt.model()
                for idx in optional:
                    val = model.eval(vars_map[idx], model_completion=True)
                    if str(val) == "1":
                        selected.add(idx)
                return selected

        # Deterministic greedy fallback for large candidate pools (> 64)
        ranked = sorted(
            optional,
            key=lambda i: (
                -(ordered[i].risk_weight / max(durations[i], 1)),
                -ordered[i].risk_weight,
                durations[i],
                ordered[i].repo,
                ordered[i].nodeid,
            ),
        )
        rem = remaining_budget
        for idx in ranked:
            if durations[idx] <= rem:
                selected.add(idx)
                rem -= durations[idx]
        return selected

    @staticmethod
    def _verify_selected_plan_z3(
        ordered: list[TestCaseSpec],
        durations: list[int],
        selected_indices: set[int],
        *,
        tier: TierName,
        budget_ms: int | None,
    ) -> tuple[Literal["SAT", "UNSAT"], tuple[str, ...]]:
        """Formally verify final selected plan via tracked Z3 QF_LIA solver."""
        solver = z3.Solver()
        solver.set(unsat_core=True)

        x_vars: list[z3.ArithRef] = []
        for i in range(len(ordered)):
            xv = z3.Int(f"sel_{i}")
            solver.add(xv == (1 if i in selected_indices else 0))
            x_vars.append(xv)

        invariants: list[tuple[str, Any]] = [
            (
                "inv_selected_subset_valid",
                z3.BoolVal(selected_indices.issubset(set(range(len(ordered))))),
            )
        ]

        if tier == "tier-3":
            invariants.append(
                (
                    "inv_tier3_zero_skips",
                    z3.And([xv == 1 for xv in x_vars])
                    if x_vars
                    else z3.BoolVal(True),
                )
            )
        else:
            assert budget_ms is not None
            invariants.append(
                (
                    "inv_budget_within_limit",
                    (
                        z3.Sum(
                            [
                                z3.IntVal(d) * xv
                                for d, xv in zip(durations, x_vars, strict=True)
                            ]
                        )
                        <= z3.IntVal(budget_ms)
                    )
                    if x_vars
                    else z3.BoolVal(True),
                )
            )
            pinned_checks = [
                x_vars[i] == 1 for i, spec in enumerate(ordered) if spec.pinned
            ]
            invariants.append(
                (
                    "inv_pinned_tests_included",
                    z3.And(pinned_checks) if pinned_checks else z3.BoolVal(True),
                )
            )
            if tier == "tier-1":
                slow_checks = [
                    x_vars[i] == 0
                    for i, spec in enumerate(ordered)
                    if spec.is_slow
                ]
                invariants.append(
                    (
                        "inv_tier1_excludes_slow",
                        z3.And(slow_checks) if slow_checks else z3.BoolVal(True),
                    )
                )

        assumptions: list[z3.BoolRef] = []
        for label, expr in invariants:
            atom = z3.Bool(label)
            assumptions.append(atom)
            solver.add(z3.Implies(atom, expr))

        if solver.check(*assumptions) == z3.sat:
            return "SAT", ()
        core = tuple(sorted(str(c) for c in solver.unsat_core()))
        return "UNSAT", core

    def plan(
        self,
        *,
        tier: TierName,
        candidates: Sequence[TestCaseSpec],
        fail_closed_full_repo: bool = False,
    ) -> TestExecutionPlan:
        """Produce a deterministic Z3-verified execution plan for tier."""
        cold_start, telemetry_map = self._read_telemetry_snapshot()
        ordered = sorted(candidates, key=lambda c: (c.repo, c.nodeid))
        durations = [self._resolve_duration(c, telemetry_map) for c in ordered]

        if tier == "tier-3":
            all_indices = set(range(len(ordered)))
            status, core = self._verify_selected_plan_z3(
                ordered, durations, all_indices, tier="tier-3", budget_ms=None
            )
            return TestExecutionPlan(
                tier="tier-3",
                budget_ms=None,
                selected_nodeids=tuple(c.nodeid for c in ordered),
                skipped_nodeids=(),
                estimated_total_ms=sum(durations),
                total_risk_weight=sum(c.risk_weight for c in ordered),
                z3_status=status,
                unsat_core=core,
                cold_start=cold_start,
                fail_closed_full_repo=fail_closed_full_repo,
            )

        budget_ms = (
            self.budget_tier_1_ms if tier == "tier-1" else self.budget_tier_2_ms
        )
        exclude_slow = tier == "tier-1"

        unsat_core = self._verify_pinned_feasibility(
            ordered,
            durations,
            budget_ms=budget_ms,
            exclude_slow=exclude_slow,
        )
        if unsat_core:
            return TestExecutionPlan(
                tier=tier,
                budget_ms=budget_ms,
                selected_nodeids=(),
                skipped_nodeids=tuple(c.nodeid for c in ordered),
                estimated_total_ms=0,
                total_risk_weight=0,
                z3_status="UNSAT",
                unsat_core=tuple(unsat_core),
                cold_start=cold_start,
                fail_closed_full_repo=fail_closed_full_repo,
            )

        pinned_indices = {i for i, spec in enumerate(ordered) if spec.pinned}

        # Guarantee monotonic nesting tier-1 <= tier-2 by seeding tier-2 with tier-1
        forced_indices = set(pinned_indices)
        if tier == "tier-2" and self.budget_tier_1_ms <= self.budget_tier_2_ms:
            t1_unsat = self._verify_pinned_feasibility(
                ordered,
                durations,
                budget_ms=self.budget_tier_1_ms,
                exclude_slow=True,
            )
            if not t1_unsat:
                t1_selected = self._select_under_budget(
                    ordered,
                    durations,
                    budget_ms=self.budget_tier_1_ms,
                    exclude_slow=True,
                    forced_indices=pinned_indices,
                )
                if sum(durations[i] for i in t1_selected) <= budget_ms:
                    forced_indices |= t1_selected

        selected_indices = self._select_under_budget(
            ordered,
            durations,
            budget_ms=budget_ms,
            exclude_slow=exclude_slow,
            forced_indices=forced_indices,
        )
        status, core = self._verify_selected_plan_z3(
            ordered,
            durations,
            selected_indices,
            tier=tier,
            budget_ms=budget_ms,
        )
        selected_nodeids = tuple(
            ordered[i].nodeid for i in sorted(selected_indices)
        )
        skipped_nodeids = tuple(
            ordered[i].nodeid
            for i in range(len(ordered))
            if i not in selected_indices
        )
        return TestExecutionPlan(
            tier=tier,
            budget_ms=budget_ms,
            selected_nodeids=selected_nodeids,
            skipped_nodeids=skipped_nodeids,
            estimated_total_ms=sum(durations[i] for i in selected_indices),
            total_risk_weight=sum(
                ordered[i].risk_weight for i in selected_indices
            ),
            z3_status=status,
            unsat_core=core,
            cold_start=cold_start,
            fail_closed_full_repo=fail_closed_full_repo,
        )

    def plan_repo_changes(
        self,
        repo_root: Path | str,
        *,
        tier: TierName,
        changed_files: Sequence[str],
        repo_name: str | None = None,
    ) -> TestExecutionPlan:
        """Analyze changed_files via AST and build a Z3-verified repo plan."""
        root = Path(repo_root).resolve()
        resolved_repo = repo_name or root.name
        _, telemetry_map = self._read_telemetry_snapshot()

        if tier == "tier-3":
            all_cases = discover_repo_test_cases(
                root, repo_name=resolved_repo, telemetry_map=telemetry_map
            )
            return self.plan(
                tier="tier-3",
                candidates=all_cases,
                fail_closed_full_repo=False,
            )

        impact = analyze_ast_impact(root, changed_files)
        direct_tests = [
            rel for rel in impact.changed_files if _is_test_file(rel)
        ]

        if tier == "tier-1":
            cases = discover_repo_test_cases(
                root,
                repo_name=resolved_repo,
                test_files=impact.impacted_tests,
                directly_modified_tests=direct_tests,
                telemetry_map=telemetry_map,
            )
            return self.plan(
                tier="tier-1",
                candidates=cases,
                fail_closed_full_repo=impact.fail_closed_full_repo,
            )

        # tier-2: impacted tests plus critical fast smoke/contract tests
        all_cases = discover_repo_test_cases(
            root,
            repo_name=resolved_repo,
            directly_modified_tests=direct_tests,
            telemetry_map=telemetry_map,
        )
        impacted_prefixes = tuple(f"{rel}::" for rel in impact.impacted_tests)
        pool: list[TestCaseSpec] = []
        for spec in all_cases:
            is_impacted = spec.nodeid.startswith(impacted_prefixes)
            is_smoke = any(
                tok in spec.nodeid.lower() for tok in _SMOKE_PRIORITY_TOKENS
            )
            if is_impacted or is_smoke or impact.fail_closed_full_repo:
                boost = 25 if is_impacted else 0
                pool.append(
                    TestCaseSpec(
                        repo=spec.repo,
                        nodeid=spec.nodeid,
                        est_duration_ms=spec.est_duration_ms,
                        risk_weight=spec.risk_weight + boost,
                        is_slow=spec.is_slow,
                        pinned=spec.pinned,
                    )
                )
        return self.plan(
            tier="tier-2",
            candidates=pool,
            fail_closed_full_repo=impact.fail_closed_full_repo,
        )

    def plan_dynamic(
        self,
        *,
        candidates: Sequence[TestCaseSpec],
        budget_ms: int,
        risk_register: Sequence[RiskRegisterEntry] | None = None,
        impact: AstImpactResult | None = None,
        pin_flaky: bool = False,
        exclude_slow: bool = False,
    ) -> DynamicCoveragePlan:
        """Compute Z3 QF_LIA dynamic risk- and failure-driven coverage plan.

        Args:
            candidates: Candidate tests to select from.
            budget_ms: Hard millisecond execution budget.
            risk_register: Optional FMEA risk register; defaults to manifest.
            impact: Optional static AST impact analysis result.
            pin_flaky: When True, pin historically flaky tests mandatorily.
            exclude_slow: When True, exclude tests marked slow.

        Returns:
            Deterministic DynamicCoveragePlan with rationale or ESC-03 UNSAT.
        """
        cold_start, telemetry_map = self._read_detailed_telemetry()
        entries = (
            tuple(risk_register)
            if risk_register is not None
            else load_risk_register()
        )
        ordered = sorted(candidates, key=lambda c: (c.repo, c.nodeid))

        edges_by_test: dict[str, list[AstImpactEdge]] = {}
        impacted_test_set: set[str] = set()
        direct_test_set: set[str] = set()
        fail_closed_flag = False
        if impact is not None:
            fail_closed_flag = impact.fail_closed_full_repo
            impacted_test_set = set(impact.impacted_tests)
            direct_test_set = {
                rel for rel in impact.changed_files if _is_test_file(rel)
            }
            for edge in impact.impact_edges:
                edges_by_test.setdefault(edge.target_file, []).append(edge)

        durations: list[int] = []
        priorities: list[int] = []
        pinned_indices: set[int] = set()
        all_rationales: list[DynamicTestRationale] = []

        for idx, spec in enumerate(ordered):
            rec = telemetry_map.get((spec.repo, spec.nodeid))
            dur_ms = (
                int(spec.est_duration_ms)
                if spec.est_duration_ms is not None
                else (
                    rec.p95_duration_ms
                    if rec is not None
                    else self.default_duration_ms
                )
            )
            durations.append(dur_ms)

            test_file = spec.nodeid.split("::", 1)[0]
            node_edges = tuple(
                sorted(
                    edges_by_test.get(test_file, []),
                    key=lambda e: (
                        e.target_file,
                        e.source_file,
                        e.edge_kind,
                        e.symbol,
                    ),
                )
            )
            linked_sources = tuple(
                sorted(
                    {
                        e.source_file
                        for e in node_edges
                        if e.edge_kind != "direct_test"
                    }
                )
            )
            rpn_score, matched_risks = score_node_risk_rpn(
                spec.repo,
                spec.nodeid,
                entries,
                linked_sources=linked_sources,
            )

            if test_file in direct_test_set or any(
                e.edge_kind == "direct_test" for e in node_edges
            ):
                ast_bonus = AST_DIRECT_TEST_BONUS
            elif test_file in impacted_test_set or bool(node_edges):
                ast_bonus = AST_TRANSITIVE_IMPACT_BONUS
            else:
                ast_bonus = 0

            is_unhealed = rec.is_unhealed_failure if rec is not None else False
            is_flaky = rec.is_flaky if rec is not None else False
            flaky_bonus = FLAKY_PRIORITY_BONUS if is_flaky else 0
            priority_score = rpn_score + ast_bonus + flaky_bonus
            priorities.append(priority_score)

            is_pinned = spec.pinned or is_unhealed or (pin_flaky and is_flaky)
            pinned_reason: str | None = None
            if is_unhealed:
                pinned_reason = "unhealed_failure"
            elif spec.pinned:
                pinned_reason = "explicit_pin"
            elif pin_flaky and is_flaky:
                pinned_reason = "flaky_pin"
            if is_pinned:
                pinned_indices.add(idx)

            all_rationales.append(
                DynamicTestRationale(
                    repo=spec.repo,
                    nodeid=spec.nodeid,
                    est_duration_ms=dur_ms,
                    rpn_score=rpn_score,
                    ast_impact_bonus=ast_bonus,
                    flaky_bonus=flaky_bonus,
                    priority_score=priority_score,
                    matched_risk_ids=matched_risks,
                    matched_ast_edges=node_edges,
                    pinned=is_pinned,
                    pinned_reason=pinned_reason,
                    is_flaky=is_flaky,
                    last_outcome=rec.last_outcome if rec is not None else None,
                )
            )

        pinned_nodeids = tuple(
            ordered[i].nodeid for i in sorted(pinned_indices)
        )
        feas_core = self._verify_dynamic_feasibility(
            ordered,
            durations,
            pinned_indices,
            budget_ms=budget_ms,
            exclude_slow=exclude_slow,
        )
        if feas_core:
            pinned_total_ms = sum(durations[i] for i in pinned_indices)
            overflow_ms = max(0, pinned_total_ms - budget_ms)
            return DynamicCoveragePlan(
                budget_ms=budget_ms,
                selected_nodeids=(),
                skipped_nodeids=tuple(c.nodeid for c in ordered),
                pinned_failure_nodeids=pinned_nodeids,
                pinned_overflow_nodeids=(
                    pinned_nodeids if overflow_ms > 0 else ()
                ),
                estimated_total_ms=0,
                total_rpn_covered=0,
                total_priority_score=0,
                z3_status="UNSAT",
                unsat_core=feas_core,
                escalation_code="ESC-03",
                overflow_ms=overflow_ms,
                cold_start=cold_start,
                fail_closed_full_repo=fail_closed_flag,
            )

        selected_indices = self._select_dynamic_under_budget(
            ordered,
            durations,
            priorities,
            pinned_indices,
            budget_ms=budget_ms,
            exclude_slow=exclude_slow,
        )
        status, core = self._verify_selected_dynamic_plan_z3(
            ordered,
            durations,
            pinned_indices,
            selected_indices,
            budget_ms=budget_ms,
            exclude_slow=exclude_slow,
        )

        selected_sorted = sorted(selected_indices)
        selected_rationales = tuple(all_rationales[i] for i in selected_sorted)
        matched_risks_all = tuple(
            sorted(
                {
                    rid
                    for item in selected_rationales
                    for rid in item.matched_risk_ids
                }
            )
        )
        matched_edges_all = tuple(
            sorted(
                {
                    edge
                    for item in selected_rationales
                    for edge in item.matched_ast_edges
                },
                key=lambda e: (
                    e.target_file,
                    e.source_file,
                    e.edge_kind,
                    e.symbol,
                ),
            )
        )
        return DynamicCoveragePlan(
            budget_ms=budget_ms,
            selected_nodeids=tuple(ordered[i].nodeid for i in selected_sorted),
            skipped_nodeids=tuple(
                ordered[i].nodeid
                for i in range(len(ordered))
                if i not in selected_indices
            ),
            pinned_failure_nodeids=pinned_nodeids,
            estimated_total_ms=sum(durations[i] for i in selected_sorted),
            total_rpn_covered=sum(r.rpn_score for r in selected_rationales),
            total_priority_score=sum(
                r.priority_score for r in selected_rationales
            ),
            matched_risk_ids=matched_risks_all,
            matched_ast_edges=matched_edges_all,
            rationale=selected_rationales,
            z3_status=status,
            unsat_core=core,
            escalation_code="ESC-03" if status == "UNSAT" else None,
            cold_start=cold_start,
            fail_closed_full_repo=fail_closed_flag,
        )

    def plan_repo_dynamic(
        self,
        repo_root: Path | str,
        *,
        budget_ms: int | None = None,
        tier: TierName = "tier-1",
        changed_files: Sequence[str] = (),
        repo_name: str | None = None,
        risk_register: Sequence[RiskRegisterEntry] | None = None,
        pin_flaky: bool = False,
        exclude_slow: bool = False,
    ) -> DynamicCoveragePlan:
        """Analyze a repository and solve a dynamic risk-weighted test plan.

        Args:
            repo_root: Repository root directory path.
            budget_ms: Optional explicit millisecond budget override.
            tier: Tier used to derive default budget when budget_ms is None.
            changed_files: Optional repo-relative changed file paths.
            repo_name: Optional explicit repository name override.
            risk_register: Optional FMEA risk register override.
            pin_flaky: When True, pin historically flaky tests mandatorily.
            exclude_slow: When True, exclude slow-marked tests.

        Returns:
            Deterministic DynamicCoveragePlan covering the repo candidate pool.
        """
        root = Path(repo_root).resolve()
        resolved_repo = repo_name or root.name
        effective_budget = (
            int(budget_ms)
            if budget_ms is not None
            else (
                self.budget_tier_1_ms
                if tier == "tier-1"
                else self.budget_tier_2_ms
            )
        )
        _, simple_tmap = self._read_telemetry_snapshot()
        impact = analyze_ast_impact(root, changed_files)
        direct_tests = [
            rel for rel in impact.changed_files if _is_test_file(rel)
        ]
        all_cases = discover_repo_test_cases(
            root,
            repo_name=resolved_repo,
            directly_modified_tests=direct_tests,
            telemetry_map=simple_tmap,
        )
        return self.plan_dynamic(
            candidates=all_cases,
            budget_ms=effective_budget,
            risk_register=risk_register,
            impact=impact,
            pin_flaky=pin_flaky,
            exclude_slow=exclude_slow,
        )


def format_dynamic_plan_markdown(plan: DynamicCoveragePlan) -> str:
    """Render a DynamicCoveragePlan as a human-readable Markdown report.

    Args:
        plan: Solved DynamicCoveragePlan instance.

    Returns:
        Markdown document summarizing budget, risk coverage, and rationale.
    """
    lines: list[str] = [
        "# Dynamic Risk- & Failure-Driven Test Coverage Plan",
        "",
        f"- **Status:** `{plan.z3_status}` (`mode={plan.mode}`)",
        f"- **Budget:** `{plan.estimated_total_ms} ms` / `{plan.budget_ms} ms`",
        f"- **Selected / Skipped:** `{len(plan.selected_nodeids)}` / "
        f"`{len(plan.skipped_nodeids)}`",
        f"- **Total RPN Covered:** `{plan.total_rpn_covered}` "
        f"(Priority: `{plan.total_priority_score}`)",
        f"- **Pinned Failures:** `{len(plan.pinned_failure_nodeids)}` | "
        f"**AST Edges Matched:** `{len(plan.matched_ast_edges)}`",
        f"- **Cold Start:** `{plan.cold_start}` | "
        f"**Fail-Closed Full Repo:** `{plan.fail_closed_full_repo}`",
    ]
    if plan.z3_status == "UNSAT" or plan.escalation_code is not None:
        core_txt = ", ".join(plan.unsat_core) or "none"
        lines.extend(
            [
                "",
                "## Fail-Closed Escalation Diagnostics",
                "",
                f"- **Escalation Code:** `{plan.escalation_code or 'ESC-03'}`",
                f"- **Overflow:** `{plan.overflow_ms} ms`",
                f"- **UNSAT Core:** `{core_txt}`",
            ]
        )
        if plan.pinned_overflow_nodeids:
            lines.append("- **Pinned Overflow Nodes:**")
            for nid in plan.pinned_overflow_nodeids:
                lines.append(f"  - `{nid}`")
        return "\n".join(lines)

    lines.extend(
        [
            "",
            "| Node ID | Est (ms) | RPN | AST | Flaky | Priority | Pinned | Risks |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
        ]
    )
    for item in plan.rationale:
        risks_txt = ", ".join(item.matched_risk_ids) or "-"
        pin_txt = item.pinned_reason or ("yes" if item.pinned else "no")
        lines.append(
            f"| `{item.nodeid}` | {item.est_duration_ms} | {item.rpn_score} "
            f"| {item.ast_impact_bonus} | {item.flaky_bonus} "
            f"| {item.priority_score} | {pin_txt} | {risks_txt} |"
        )
    return "\n".join(lines)


def _cmd_ingest(args: argparse.Namespace) -> int:
    store = TestTelemetryStore(args.db)
    ingested: dict[str, int] = {}
    try:
        if args.junit_dir is not None:
            jdir = Path(args.junit_dir)
            for xml_file in sorted(jdir.glob("junit_*.xml")):
                stem = xml_file.stem.removeprefix("junit_")
                if stem.endswith("_after"):
                    continue
                cnt = store.ingest_junit_xml(
                    xml_file,
                    repo=stem,
                    run_id=args.run_id or f"baseline-{stem}",
                    git_sha=args.git_sha,
                    tier=args.tier,
                )
                ingested[stem] = cnt
        if args.junit_xml is not None:
            xml_path = Path(args.junit_xml)
            repo_name = args.repo or xml_path.stem.removeprefix("junit_")
            cnt = store.ingest_junit_xml(
                xml_path,
                repo=repo_name,
                run_id=args.run_id,
                git_sha=args.git_sha,
                tier=args.tier,
            )
            ingested[repo_name] = cnt
    finally:
        store.close()
    print(json.dumps({"ingested": ingested}, indent=2, sort_keys=True))
    return 0


def _cmd_pareto(args: argparse.Namespace) -> int:
    store = TestTelemetryStore(args.db)
    try:
        totals = store.get_repo_totals()
        top_tests = store.get_pareto_tests(repo=args.repo, limit=args.limit)
    finally:
        store.close()

    if args.format == "json":
        payload = {
            "repo_totals": [t.model_dump(mode="json") for t in totals],
            "top_slowest": [s.model_dump(mode="json") for s in top_tests],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    grand_ms = sum(t.total_duration_ms for t in totals)
    print(f"Cluster Total: {grand_ms / 1000.0:.2f}s ({len(totals)} repos)")
    for tot in totals:
        share = (tot.total_duration_ms / grand_ms * 100.0) if grand_ms else 0.0
        print(
            f"  {tot.repo:16s} {tot.total_duration_ms / 1000.0:7.2f}s "
            f"({share:5.1f}%) tests={tot.test_count} run={tot.run_id}"
        )
    print(f"\nTop-{len(top_tests)} Slowest Tests (p95):")
    for idx, item in enumerate(top_tests, start=1):
        print(
            f"  {idx:2d}. [{item.repo}] {item.p95_duration_ms / 1000.0:7.3f}s "
            f"{item.nodeid}"
        )
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    planner = TestCoveragePlanner(db_path=args.db)
    repo_root = Path(args.repo_root).resolve()
    if args.mode == "dynamic":
        dyn_plan = planner.plan_repo_dynamic(
            repo_root,
            budget_ms=args.budget_ms,
            tier=args.tier,
            changed_files=args.changed or [],
            repo_name=args.repo,
            pin_flaky=bool(args.pin_flaky),
            exclude_slow=bool(args.exclude_slow),
        )
        if args.format == "json":
            print(dyn_plan.model_dump_json(indent=2))
        elif args.format == "markdown":
            print(format_dynamic_plan_markdown(dyn_plan))
        else:
            print(
                f"[test-planner] mode=dynamic status={dyn_plan.z3_status} "
                f"selected={len(dyn_plan.selected_nodeids)} "
                f"skipped={len(dyn_plan.skipped_nodeids)} "
                f"est_ms={dyn_plan.estimated_total_ms}/{dyn_plan.budget_ms}ms "
                f"rpn={dyn_plan.total_rpn_covered} "
                f"cold_start={dyn_plan.cold_start}"
            )
            for nid in dyn_plan.selected_nodeids:
                print(nid)
        return 0 if dyn_plan.z3_status == "SAT" else 1

    plan = planner.plan_repo_changes(
        repo_root,
        tier=args.tier,
        changed_files=args.changed or [],
        repo_name=args.repo,
    )
    if args.format == "json":
        print(plan.model_dump_json(indent=2))
    elif args.format == "markdown":
        budget_txt = (
            f"{plan.budget_ms} ms" if plan.budget_ms is not None else "unbounded"
        )
        lines = [
            f"# Static Test Plan (`{plan.tier}`)",
            "",
            f"- **Status:** `{plan.z3_status}` | **Budget:** `{budget_txt}`",
            f"- **Selected:** `{len(plan.selected_nodeids)}` | "
            f"**Skipped:** `{len(plan.skipped_nodeids)}`",
        ]
        print("\n".join(lines))
    else:
        budget_txt = (
            f"{plan.budget_ms}ms" if plan.budget_ms is not None else "unbounded"
        )
        print(
            f"[test-planner] tier={plan.tier} status={plan.z3_status} "
            f"selected={len(plan.selected_nodeids)} "
            f"skipped={len(plan.skipped_nodeids)} "
            f"est_ms={plan.estimated_total_ms}/{budget_txt} "
            f"cold_start={plan.cold_start}"
        )
    return 0 if plan.z3_status == "SAT" else 1


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for test timing telemetry and Z3 coverage planner."""
    parser = argparse.ArgumentParser(
        description="DuckDB test telemetry collector and Z3 coverage planner."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ing = sub.add_parser("ingest", help="Ingest JUnit XML into DuckDB.")
    p_ing.add_argument("--db", type=Path, default=None, help="DuckDB path.")
    p_ing.add_argument(
        "--junit-dir", type=Path, default=None, help="Dir of junit_*.xml."
    )
    p_ing.add_argument(
        "--junit-xml", type=Path, default=None, help="Single JUnit XML file."
    )
    p_ing.add_argument("--repo", type=str, default=None, help="Repo name.")
    p_ing.add_argument("--run-id", type=str, default=None, help="Run ID.")
    p_ing.add_argument("--git-sha", type=str, default="HEAD", help="Git SHA.")
    p_ing.add_argument(
        "--tier",
        choices=("tier-1", "tier-2", "tier-3"),
        default="tier-3",
        help="Execution tier label.",
    )

    p_par = sub.add_parser("pareto", help="Show Pareto timing report.")
    p_par.add_argument("--db", type=Path, default=None, help="DuckDB path.")
    p_par.add_argument("--repo", type=str, default=None, help="Filter repo.")
    p_par.add_argument("--limit", type=int, default=25, help="Top-N rows.")
    p_par.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format.",
    )

    p_pln = sub.add_parser("plan", help="Compute Z3-verified test plan.")
    p_pln.add_argument("--db", type=Path, default=None, help="DuckDB path.")
    p_pln.add_argument(
        "--mode",
        choices=("static", "dynamic"),
        default="static",
        help="Planning mode: static tier or dynamic risk/failure.",
    )
    p_pln.add_argument(
        "--tier",
        choices=("tier-1", "tier-2", "tier-3"),
        default="tier-1",
        help="Execution tier.",
    )
    p_pln.add_argument(
        "--budget-ms",
        type=int,
        default=None,
        help="Optional millisecond budget override for dynamic mode.",
    )
    p_pln.add_argument(
        "--pin-flaky",
        action="store_true",
        help="Pin historically flaky tests in dynamic mode.",
    )
    p_pln.add_argument(
        "--exclude-slow",
        action="store_true",
        help="Exclude slow-marked tests in dynamic mode.",
    )
    p_pln.add_argument(
        "--changed",
        action="extend",
        nargs="+",
        default=[],
        help="Changed repo-relative file paths.",
    )
    p_pln.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="Repository root directory.",
    )
    p_pln.add_argument("--repo", type=str, default=None, help="Repo name.")
    p_pln.add_argument(
        "--format",
        choices=("text", "json", "markdown"),
        default="json",
        help="Output format.",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "ingest":
        return _cmd_ingest(args)
    if args.command == "pareto":
        return _cmd_pareto(args)
    return _cmd_plan(args)


if __name__ == "__main__":
    raise SystemExit(main())
