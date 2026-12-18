"""Concurrent live stdio FastMCP contract parity and Z3 disjointness gate."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import jsonschema
import z3
from pydantic import BaseModel, ConfigDict, Field

from sandbox_init.manifest import load_cluster_manifest

_MAX_TOOLS_LIST_PAGES = 10

SuiteKind = Literal["product", "governance"]

GOVERNANCE_EXPECTED_TOOLS: tuple[str, ...] = (
    "check_cr_preflight",
    "validate_escalation_brief",
    "verify_cluster_manifest",
)

_STDIO_RUNNER_SNIPPET = (
    "import importlib, inspect, sys\n"
    "mod_name = sys.argv[1]\n"
    "sys.argv = [mod_name]\n"
    "mod = importlib.import_module(mod_name)\n"
    "mcp_obj = getattr(mod, 'mcp', None)\n"
    "if mcp_obj is not None:\n"
    "    run_fn = mcp_obj.run\n"
    "    sig = inspect.signature(run_fn)\n"
    "    kw = {'transport': 'stdio'}\n"
    "    has_kw = any(\n"
    "        p.kind == inspect.Parameter.VAR_KEYWORD\n"
    "        for p in sig.parameters.values()\n"
    "    )\n"
    "    if 'show_banner' in sig.parameters or has_kw:\n"
    "        kw['show_banner'] = False\n"
    "    run_fn(**kw)\n"
    "elif hasattr(mod, 'main'):\n"
    "    mod.main()\n"
    "else:\n"
    "    raise RuntimeError(f'No mcp or main in {mod_name}')\n"
)


class ServerSpec(BaseModel):
    """Typed registry entry describing one stdio FastMCP server target."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    module: str = Field(min_length=1)
    suite: SuiteKind
    expected_tools: tuple[str, ...] | None = None


SERVER_REGISTRY: tuple[ServerSpec, ...] = (
    ServerSpec(
        name="sandbox-init",
        repo="sandbox-init",
        module="sandbox_init.server",
        suite="product",
    ),
    ServerSpec(
        name="abstract-ops",
        repo="abstract-ops",
        module="abstract_ops.server",
        suite="product",
    ),
    ServerSpec(
        name="interview-ops",
        repo="interview-ops",
        module="interview_ops.server",
        suite="product",
    ),
    ServerSpec(
        name="hostel-ops",
        repo="hostel-ops",
        module="hostel_ops.server",
        suite="product",
    ),
    ServerSpec(
        name="logistics-ops",
        repo="logistics-ops",
        module="logistics_ops.mcp_server",
        suite="product",
    ),
    ServerSpec(
        name="telemetry-ops",
        repo="telemetry-ops",
        module="telemetry_ops.mcp_server",
        suite="product",
    ),
    ServerSpec(
        name="fin-ops",
        repo="fin-ops",
        module="fin_ops.mcp_server",
        suite="product",
    ),
    ServerSpec(
        name="spanskikh-governance",
        repo="sandbox-init",
        module="sandbox_init.governance_mcp.server",
        suite="governance",
        expected_tools=GOVERNANCE_EXPECTED_TOOLS,
    ),
)


class ToolSchemaInfo(BaseModel):
    """Runtime MCP tool metadata returned by JSON-RPC tools/list."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    description: str
    input_schema: dict[str, Any]


class ServerProbeResult(BaseModel):
    """Probe verdict and discovered tool schemas for a single MCP server."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    server_name: str
    suite: SuiteKind
    passed: bool
    tools: list[ToolSchemaInfo]
    expected_tools: list[str]
    missing_tools: list[str]
    extra_tools: list[str]
    schema_violations: list[str]
    error: str | None = None
    elapsed_ms: float = 0.0
    protocol_version: str | None = None
    capabilities: dict[str, Any] = Field(default_factory=dict)


class DisjointnessZ3Result(BaseModel):
    """Formal Z3 SMT verdict proving global pairwise tool disjointness."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    z3_status: Literal["SAT", "UNSAT"]
    total_tools: int = Field(ge=0)
    duplicate_tools: list[str] = Field(default_factory=list)
    unsat_core: list[str] = Field(default_factory=list)


class McpParityReport(BaseModel):
    """Aggregated live FastMCP runtime parity and Z3 disjointness verdict."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    product_results: list[ServerProbeResult]
    governance_result: ServerProbeResult | None
    product_tool_count: int = Field(ge=0)
    governance_tool_count: int = Field(ge=0)
    z3_disjointness: DisjointnessZ3Result
    violations: list[str] = Field(default_factory=list)


def validate_tool_schema(tool: ToolSchemaInfo) -> list[str]:
    """Validate non-empty tool description and JSON Schema object structure.

    Args:
        tool: ToolSchemaInfo discovered from MCP tools/list.

    Returns:
        List of SCHEMA_INVALID violation strings (empty when valid).
    """
    violations: list[str] = []
    if not tool.name.strip():
        violations.append("SCHEMA_INVALID: tool name must be non-empty")
    if not tool.description.strip():
        violations.append(
            f"SCHEMA_INVALID: tool '{tool.name}' has blank description"
        )

    schema = tool.input_schema
    if not isinstance(schema, dict) or schema.get("type") != "object":
        violations.append(
            f"SCHEMA_INVALID: tool '{tool.name}' inputSchema.type != 'object'"
        )
    else:
        if "properties" in schema and not isinstance(
            schema["properties"], dict
        ):
            violations.append(
                f"SCHEMA_INVALID: tool '{tool.name}' properties must be object"
            )
        if "required" in schema:
            req = schema["required"]
            if not isinstance(req, list) or not all(
                isinstance(item, str) for item in req
            ):
                violations.append(
                    f"SCHEMA_INVALID: tool '{tool.name}' required must be list"
                )

    if isinstance(schema, dict):
        try:
            jsonschema.Draft202012Validator.check_schema(schema)
        except jsonschema.SchemaError as exc:
            violations.append(
                f"SCHEMA_INVALID: tool '{tool.name}' "
                f"Draft 2020-12 error: {exc.message}"
            )
    return violations


def _slug(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", value).strip("_").lower()


def verify_mcp_disjointness_z3(
    tools_by_server: Mapping[str, Sequence[str]],
) -> DisjointnessZ3Result:
    """Prove global pairwise MCP tool name disjointness via Z3 SMT.

    Args:
        tools_by_server: Mapping of server name to discovered tool name list.

    Returns:
        DisjointnessZ3Result with SAT/UNSAT verdict, duplicate tool names,
        and minimal Z3 unsat_core labels.
    """
    all_names = [
        name
        for srv in sorted(tools_by_server)
        for name in tools_by_server[srv]
    ]
    freq = Counter(all_names)
    solver = z3.Solver()
    solver.set(unsat_core=True)

    for idx, tool_name in enumerate(sorted(freq)):
        count = freq[tool_name]
        occ_var = z3.Int(f"tool_occ_{idx}")
        solver.add(occ_var == z3.IntVal(count))
        label = f"inv_disjoint_{_slug(tool_name)}_{idx}"
        # INVARIANT: Each tool name must be registered by exactly one server.
        solver.assert_and_track(occ_var == z3.IntVal(1), label)

    if solver.check() == z3.sat:
        return DisjointnessZ3Result(
            passed=True,
            z3_status="SAT",
            total_tools=len(all_names),
            duplicate_tools=[],
            unsat_core=[],
        )

    core = sorted(str(item) for item in solver.unsat_core())
    duplicates = sorted(name for name, cnt in freq.items() if cnt > 1)
    return DisjointnessZ3Result(
        passed=False,
        z3_status="UNSAT",
        total_tools=len(all_names),
        duplicate_tools=duplicates,
        unsat_core=core,
    )


def evaluate_parity(
    probed_results: Sequence[ServerProbeResult],
    manifest_tools_by_repo: Mapping[str, Sequence[str]],
    *,
    governance_expected: Sequence[str] = GOVERNANCE_EXPECTED_TOOLS,
) -> McpParityReport:
    """Evaluate probed MCP servers against manifest tools, schemas, and Z3.

    Args:
        probed_results: Raw ServerProbeResult records from stdio probing.
        manifest_tools_by_repo: Canonical product tool lists per repository.
        governance_expected: Expected tool names for spanskikh-governance.

    Returns:
        McpParityReport with per-server drift, schema, and Z3 verdicts.
    """
    violations: list[str] = []
    product_results: list[ServerProbeResult] = []
    governance_result: ServerProbeResult | None = None
    tools_for_z3: dict[str, list[str]] = {}

    for raw in probed_results:
        if raw.suite == "governance":
            expected = sorted(governance_expected)
        else:
            expected = sorted(
                manifest_tools_by_repo.get(raw.server_name, raw.expected_tools)
            )

        actual_names = [tool.name for tool in raw.tools]
        tools_for_z3[raw.server_name] = actual_names

        missing = sorted(set(expected) - set(actual_names))
        extra = sorted(set(actual_names) - set(expected))
        schema_viols: list[str] = []
        for tool in raw.tools:
            schema_viols.extend(validate_tool_schema(tool))

        if raw.error is not None:
            violations.append(f"PROBE_ERROR[{raw.server_name}]: {raw.error}")
        if missing or extra:
            violations.append(
                f"TOOL_SET_DRIFT[{raw.server_name}]: "
                f"missing={missing}, extra={extra}"
            )
        for s_err in schema_viols:
            violations.append(f"{s_err} ({raw.server_name})")

        srv_passed = (
            raw.error is None
            and not missing
            and not extra
            and not schema_viols
        )
        updated = ServerProbeResult(
            server_name=raw.server_name,
            suite=raw.suite,
            passed=srv_passed,
            tools=list(raw.tools),
            expected_tools=expected,
            missing_tools=missing,
            extra_tools=extra,
            schema_violations=schema_viols,
            error=raw.error,
            elapsed_ms=raw.elapsed_ms,
            protocol_version=raw.protocol_version,
            capabilities=dict(raw.capabilities),
        )
        if raw.suite == "governance":
            governance_result = updated
        else:
            product_results.append(updated)

    probed_product_names = {r.server_name for r in product_results}
    for repo in sorted(manifest_tools_by_repo):
        if repo not in probed_product_names:
            violations.append(
                f"TOOL_SET_DRIFT[{repo}]: expected product server not probed"
            )

    z3_res = verify_mcp_disjointness_z3(tools_for_z3)
    if not z3_res.passed:
        violations.append(
            f"TOOL_COLLISION: duplicate MCP tools {z3_res.duplicate_tools}"
        )

    product_tool_count = sum(len(r.tools) for r in product_results)
    gov_tool_count = (
        len(governance_result.tools) if governance_result is not None else 0
    )
    overall_passed = (
        not violations
        and z3_res.passed
        and all(r.passed for r in product_results)
        and (governance_result is None or governance_result.passed)
    )
    return McpParityReport(
        passed=overall_passed,
        product_results=product_results,
        governance_result=governance_result,
        product_tool_count=product_tool_count,
        governance_tool_count=gov_tool_count,
        z3_disjointness=z3_res,
        violations=violations,
    )


async def _send_jsonrpc(
    writer: asyncio.StreamWriter, payload: Mapping[str, Any]
) -> None:
    encoded = (json.dumps(dict(payload)) + "\n").encode("utf-8")
    writer.write(encoded)
    await writer.drain()


async def _read_jsonrpc_response(
    reader: asyncio.StreamReader, expected_id: int
) -> dict[str, Any]:
    """Read newline-delimited JSON-RPC messages until matching id arrives."""
    while True:
        raw_line = await reader.readline()
        if not raw_line:
            msg = f"Unexpected EOF waiting for JSON-RPC id={expected_id}"
            raise RuntimeError(msg)
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            msg_obj = json.loads(text)
        except json.JSONDecodeError as exc:
            err = f"Non-JSON line on stdio stdout: {text[:120]!r}"
            raise RuntimeError(err) from exc
        if not isinstance(msg_obj, dict):
            continue
        if msg_obj.get("id") != expected_id:
            continue
        if "error" in msg_obj:
            err_msg = f"JSON-RPC error on id={expected_id}: {msg_obj['error']}"
            raise RuntimeError(err_msg)
        result = msg_obj.get("result")
        if not isinstance(result, dict):
            err_msg = f"Missing result object on JSON-RPC id={expected_id}"
            raise RuntimeError(err_msg)
        return result


async def _handshake_and_list_tools(
    proc: asyncio.subprocess.Process,
) -> tuple[list[ToolSchemaInfo], str | None, dict[str, Any]]:
    """Execute MCP initialize -> notifications/initialized -> tools/list."""
    assert proc.stdin is not None
    assert proc.stdout is not None

    await _send_jsonrpc(
        proc.stdin,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {
                    "name": "sandbox-init-mcp-parity",
                    "version": "1.0.0",
                },
            },
        },
    )
    init_res = await _read_jsonrpc_response(proc.stdout, expected_id=1)
    raw_proto = init_res.get("protocolVersion")
    protocol_version = (
        raw_proto if isinstance(raw_proto, str) and raw_proto.strip() else None
    )
    raw_caps = init_res.get("capabilities")
    capabilities = dict(raw_caps) if isinstance(raw_caps, dict) else {}

    await _send_jsonrpc(
        proc.stdin,
        {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        },
    )

    parsed: list[ToolSchemaInfo] = []
    seen_cursors: set[str] = set()
    cursor: str | None = None
    req_id = 2

    for page in range(_MAX_TOOLS_LIST_PAGES):
        params: dict[str, Any] = {}
        if cursor is not None:
            params["cursor"] = cursor
        await _send_jsonrpc(
            proc.stdin,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/list",
                "params": params,
            },
        )
        list_res = await _read_jsonrpc_response(
            proc.stdout, expected_id=req_id
        )
        req_id += 1
        raw_tools = list_res.get("tools", [])
        if not isinstance(raw_tools, list):
            msg = "tools/list response 'tools' field is not a list"
            raise RuntimeError(msg)

        for item in raw_tools:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", ""))
            desc = str(item.get("description") or "")
            raw_schema = item.get("inputSchema")
            schema = raw_schema if isinstance(raw_schema, dict) else {}
            parsed.append(
                ToolSchemaInfo(
                    name=name,
                    description=desc,
                    input_schema=schema,
                )
            )

        next_cursor = list_res.get("nextCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            break
        if next_cursor in seen_cursors:
            msg = f"Duplicate tools/list cursor detected: {next_cursor!r}"
            raise RuntimeError(msg)
        seen_cursors.add(next_cursor)
        if page + 1 >= _MAX_TOOLS_LIST_PAGES:
            msg = (
                f"tools/list pagination exceeded max "
                f"{_MAX_TOOLS_LIST_PAGES} pages"
            )
            raise RuntimeError(msg)
        cursor = next_cursor

    return sorted(parsed, key=lambda t: t.name), protocol_version, capabilities


async def _teardown_process(proc: asyncio.subprocess.Process) -> None:
    """Guarantee child stdin closure, terminate/kill escalation, and reap."""
    if proc.stdin is not None:
        try:
            proc.stdin.close()
            await proc.stdin.wait_closed()
        except OSError:
            pass

    if proc.returncode is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=0.5)
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
    else:
        await proc.wait()


async def probe_server_stdio(
    spec: ServerSpec,
    projects_root: Path,
    *,
    timeout_s: float = 5.0,
) -> ServerProbeResult:
    """Spawn a FastMCP stdio server, run JSON-RPC tools/list, and reap child.

    Args:
        spec: Typed ServerSpec identifying repo, module, and suite.
        projects_root: Workspace root containing target repository.
        timeout_s: Bounded per-server handshake timeout in seconds.

    Returns:
        ServerProbeResult with discovered tools, schema checks, and timing.
    """
    started = time.monotonic()
    root = Path(projects_root).resolve()
    repo_dir = root / spec.repo
    expected = sorted(spec.expected_tools) if spec.expected_tools else []

    if not repo_dir.is_dir():
        return ServerProbeResult(
            server_name=spec.name,
            suite=spec.suite,
            passed=False,
            tools=[],
            expected_tools=expected,
            missing_tools=expected,
            extra_tools=[],
            schema_violations=[],
            error=f"Repository directory missing: {spec.repo}",
            elapsed_ms=round((time.monotonic() - started) * 1000.0, 2),
            protocol_version=None,
            capabilities={},
        )

    venv_py = repo_dir / ".venv" / "bin" / "python"
    py_bin = str(venv_py) if venv_py.is_file() else sys.executable

    env = dict(os.environ)
    src_dir = repo_dir / "src"
    prev_pypath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{src_dir}{os.pathsep}{prev_pypath}" if prev_pypath else str(src_dir)
    )
    env["FASTMCP_SHOW_CLI_BANNER"] = "false"
    env["FASTMCP_LOG_LEVEL"] = "ERROR"
    env["LOGISTICS_OPS_AUDIT_DB"] = ":memory:"
    env["SPANSKIKH_ROOT"] = str(root / "spanskikh")
    env["PYTHONUNBUFFERED"] = "1"

    proc: asyncio.subprocess.Process | None = None
    try:
        # NOTE: Use 2 MiB stream limit for large multi-tool JSON-RPC replies.
        proc = await asyncio.create_subprocess_exec(
            py_bin,
            "-c",
            _STDIO_RUNNER_SNIPPET,
            spec.module,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(repo_dir),
            env=env,
            limit=2 * 1024 * 1024,
        )
        tools, protocol_version, capabilities = await asyncio.wait_for(
            _handshake_and_list_tools(proc),
            timeout=timeout_s,
        )
        actual_names = [t.name for t in tools]
        missing = (
            sorted(set(expected) - set(actual_names)) if expected else []
        )
        extra = sorted(set(actual_names) - set(expected)) if expected else []
        schema_viols: list[str] = []
        for tool in tools:
            schema_viols.extend(validate_tool_schema(tool))

        passed = not missing and not extra and not schema_viols
        return ServerProbeResult(
            server_name=spec.name,
            suite=spec.suite,
            passed=passed,
            tools=tools,
            expected_tools=expected,
            missing_tools=missing,
            extra_tools=extra,
            schema_violations=schema_viols,
            error=None,
            elapsed_ms=round((time.monotonic() - started) * 1000.0, 2),
            protocol_version=protocol_version,
            capabilities=capabilities,
        )
    except TimeoutError:
        return ServerProbeResult(
            server_name=spec.name,
            suite=spec.suite,
            passed=False,
            tools=[],
            expected_tools=expected,
            missing_tools=expected,
            extra_tools=[],
            schema_violations=[],
            error=f"Timeout after {timeout_s:.2f}s waiting for stdio server",
            elapsed_ms=round((time.monotonic() - started) * 1000.0, 2),
            protocol_version=None,
            capabilities={},
        )
    except Exception as exc:
        return ServerProbeResult(
            server_name=spec.name,
            suite=spec.suite,
            passed=False,
            tools=[],
            expected_tools=expected,
            missing_tools=expected,
            extra_tools=[],
            schema_violations=[],
            error=f"Probe failed ({type(exc).__name__}): {exc}",
            elapsed_ms=round((time.monotonic() - started) * 1000.0, 2),
            protocol_version=None,
            capabilities={},
        )
    finally:
        if proc is not None:
            # INVARIANT: Always terminate and reap child process on every path.
            await _teardown_process(proc)


async def run_mcp_parity_gate(
    projects_root: Path,
    *,
    concurrency: int = 4,
    timeout_s: float = 5.0,
    include_governance: bool = True,
    registry: Sequence[ServerSpec] | None = None,
) -> McpParityReport:
    """Concurrently probe registered FastMCP stdio servers and verify parity.

    Args:
        projects_root: Workspace root containing cluster repositories.
        concurrency: Max concurrent stdio subprocesses via asyncio.Semaphore.
        timeout_s: Per-server JSON-RPC probe timeout in seconds.
        include_governance: When True, also probe spanskikh-governance.
        registry: Optional custom ServerSpec list; defaults to SERVER_REGISTRY.

    Returns:
        McpParityReport with product/governance verdicts and Z3 disjointness.
    """
    root = Path(projects_root).resolve()
    manifest_file = root / "spanskikh" / "cluster_manifest.json"
    manifest = (
        load_cluster_manifest(manifest_file, prefer_sibling=True)
        if manifest_file.is_file()
        else load_cluster_manifest()
    )

    all_specs = list(SERVER_REGISTRY if registry is None else registry)
    specs = [
        spec
        for spec in all_specs
        if include_governance or spec.suite != "governance"
    ]
    semaphore = asyncio.Semaphore(max(1, concurrency))

    async def _bounded_probe(spec: ServerSpec) -> ServerProbeResult:
        async with semaphore:
            return await probe_server_stdio(spec, root, timeout_s=timeout_s)

    probed = await asyncio.gather(*(_bounded_probe(spec) for spec in specs))

    if registry is None:
        manifest_tools = {
            repo: list(manifest.repos[repo].mcp_tools)
            for repo in manifest.product_repos()
        }
    else:
        manifest_tools = {
            spec.name: (
                list(spec.expected_tools)
                if spec.expected_tools is not None
                else list(manifest.repos[spec.repo].mcp_tools)
                if spec.repo in manifest.repos
                else []
            )
            for spec in specs
            if spec.suite == "product"
        }

    return evaluate_parity(
        probed,
        manifest_tools,
        governance_expected=GOVERNANCE_EXPECTED_TOOLS,
    )


def _format_summary(report: McpParityReport) -> str:
    gov_ok = (
        report.governance_result.passed
        if report.governance_result is not None
        else True
    )
    return (
        f"[mcp_parity] passed={report.passed} "
        f"product_tools={report.product_tool_count} "
        f"governance_tools={report.governance_tool_count} "
        f"governance_ok={gov_ok} "
        f"z3={report.z3_disjointness.z3_status} "
        f"violations={len(report.violations)}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for live stdio FastMCP contract parity verification.

    Args:
        argv: Optional CLI argument sequence; defaults to sys.argv when None.

    Returns:
        Exit code 0 when live parity and Z3 disjointness pass, 1 otherwise.
    """
    parser = argparse.ArgumentParser(
        description="Verify live stdio FastMCP contract parity across cluster."
    )
    parser.add_argument(
        "--projects-root",
        type=Path,
        default=Path(__file__).resolve().parents[3],
        help="Workspace root containing cluster repositories.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="Maximum concurrent stdio probe subprocesses (default: 4).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="Per-server JSON-RPC timeout in seconds (default: 5.0).",
    )
    parser.add_argument(
        "--no-governance",
        action="store_true",
        help="Skip probing the 3-tool spanskikh-governance server.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "summary"),
        default="json",
        help="Output format: 'json' or one-line 'summary'.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = asyncio.run(
        run_mcp_parity_gate(
            args.projects_root,
            concurrency=int(args.concurrency),
            timeout_s=float(args.timeout),
            include_governance=not bool(args.no_governance),
        )
    )
    if args.format == "summary":
        print(_format_summary(report))
    else:
        print(report.model_dump_json(indent=2))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
