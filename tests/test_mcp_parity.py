"""Red-phase PyTest and Z3 suites for sandbox_init.mcp_parity (CR-051)."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Literal

import pytest

from sandbox_init.manifest import load_cluster_manifest
from sandbox_init.mcp_parity import (
    GOVERNANCE_EXPECTED_TOOLS,
    SERVER_REGISTRY,
    ServerProbeResult,
    ServerSpec,
    ToolSchemaInfo,
    evaluate_parity,
    probe_server_stdio,
    run_mcp_parity_gate,
    validate_tool_schema,
    verify_mcp_disjointness_z3,
)

PROJECTS_ROOT = Path(__file__).resolve().parents[2]


def _pid_is_alive(pid: int) -> bool:
    """Return True if a process with pid exists and is not reaped.

    Args:
        pid: Operating system process identifier.

    Returns:
        True while the process exists, False once terminated and reaped.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _write_fake_stdio_server(
    repo_dir: Path,
    pkg_name: str,
    pid_file: Path,
    *,
    hang: bool = False,
) -> ServerSpec:
    """Create a minimal Python stdio JSON-RPC server fixture in tmp_path.

    Args:
        repo_dir: Synthetic repository directory inside tmp_path.
        pkg_name: Python package name containing server.py.
        pid_file: File where the spawned child records its PID.
        hang: When True, server blocks without answering to test timeouts.

    Returns:
        ServerSpec targeting the synthetic stdio server module.
    """
    src_pkg = repo_dir / "src" / pkg_name
    src_pkg.mkdir(parents=True, exist_ok=True)
    (src_pkg / "__init__.py").write_text("", encoding="utf-8")

    if hang:
        body = (
            "import os, pathlib, time\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(\n"
            "    str(os.getpid()), encoding='utf-8'\n"
            ")\n"
            "def _run_stdio() -> None:\n"
            "    time.sleep(30.0)\n"
            "class _HangMcp:\n"
            "    def run(self, **kwargs: object) -> None:\n"
            "        _run_stdio()\n"
            "mcp = _HangMcp()\n"
            "if __name__ == '__main__':\n"
            "    _run_stdio()\n"
        )
    else:
        body = (
            "import json, os, pathlib, sys\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(\n"
            "    str(os.getpid()), encoding='utf-8'\n"
            ")\n"
            "def _run_stdio() -> None:\n"
            "    for raw in sys.stdin:\n"
            "        line = raw.strip()\n"
            "        if not line:\n"
            "            continue\n"
            "        msg = json.loads(line)\n"
            "        method = msg.get('method')\n"
            "        req_id = msg.get('id')\n"
            "        if method == 'initialize':\n"
            "            resp = {\n"
            "                'jsonrpc': '2.0',\n"
            "                'id': req_id,\n"
            "                'result': {\n"
            "                    'protocolVersion': '2024-11-05',\n"
            "                    'capabilities': {'tools': {}},\n"
            "                    'serverInfo': {\n"
            "                        'name': 'mock-srv',\n"
            "                        'version': '0.1.0',\n"
            "                    },\n"
            "                },\n"
            "            }\n"
            "            sys.stdout.write(json.dumps(resp) + '\\n')\n"
            "            sys.stdout.flush()\n"
            "        elif method == 'notifications/initialized':\n"
            "            continue\n"
            "        elif method == 'tools/list':\n"
            "            resp = {\n"
            "                'jsonrpc': '2.0',\n"
            "                'id': req_id,\n"
            "                'result': {\n"
            "                    'tools': [\n"
            "                        {\n"
            "                            'name': 'demo_probe_tool',\n"
            "                            'description': 'Demo probe tool.',\n"
            "                            'inputSchema': {\n"
            "                                'type': 'object',\n"
            "                                'properties': {},\n"
            "                            },\n"
            "                        }\n"
            "                    ]\n"
            "                },\n"
            "            }\n"
            "            sys.stdout.write(json.dumps(resp) + '\\n')\n"
            "            sys.stdout.flush()\n"
            "class _OkMcp:\n"
            "    def run(self, **kwargs: object) -> None:\n"
            "        _run_stdio()\n"
            "mcp = _OkMcp()\n"
            "if __name__ == '__main__':\n"
            "    _run_stdio()\n"
        )
    (src_pkg / "server.py").write_text(body, encoding="utf-8")
    return ServerSpec(
        name=repo_dir.name,
        repo=repo_dir.name,
        module=f"{pkg_name}.server",
        suite="product",
        expected_tools=("demo_probe_tool",),
    )


@pytest.mark.ac("AC-06")
@pytest.mark.asyncio
async def test_stdio_probe_lifecycle_and_zero_orphan_teardown(
    tmp_path: Path,
) -> None:
    """Verify stdio JSON-RPC handshake and clean child teardown on timeout."""
    ok_pid_file = tmp_path / "ok.pid"
    ok_spec = _write_fake_stdio_server(
        tmp_path / "ok-srv", "ok_srv", ok_pid_file, hang=False
    )
    ok_res = await probe_server_stdio(ok_spec, tmp_path, timeout_s=3.0)
    assert ok_res.passed is True
    assert [tool.name for tool in ok_res.tools] == ["demo_probe_tool"]
    assert ok_res.error is None
    ok_pid = int(ok_pid_file.read_text(encoding="utf-8").strip())
    time.sleep(0.05)
    assert not _pid_is_alive(ok_pid)

    hang_pid_file = tmp_path / "hang.pid"
    hang_spec = _write_fake_stdio_server(
        tmp_path / "hang-srv", "hang_srv", hang_pid_file, hang=True
    )
    hang_res = await probe_server_stdio(hang_spec, tmp_path, timeout_s=0.6)
    assert hang_res.passed is False
    assert hang_res.error is not None
    assert "timeout" in hang_res.error.lower()
    if hang_pid_file.is_file():
        hang_pid = int(hang_pid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.05)
        # INVARIANT: Timed-out child process must be terminated and reaped.
        assert not _pid_is_alive(hang_pid)


@pytest.mark.ac("AC-07")
@pytest.mark.asyncio
async def test_live_28_product_and_3_governance_parity_z3_disjointness() -> (
    None
):
    """Verify live stdio probe of 6 product (28) + governance (3) servers."""
    manifest = load_cluster_manifest()
    assert manifest.total_disjoint_tools == 28
    assert len(SERVER_REGISTRY) == 7
    assert tuple(sorted(GOVERNANCE_EXPECTED_TOOLS)) == (
        "check_cr_preflight",
        "validate_escalation_brief",
        "verify_cluster_manifest",
    )

    product_repos = manifest.product_repos()
    all_siblings_present = all(
        (PROJECTS_ROOT / repo / ".venv" / "bin" / "python").is_file()
        for repo in product_repos
    )
    if not all_siblings_present:
        pytest.skip("Full 6-product sibling venvs unavailable in standalone CI")

    report = await run_mcp_parity_gate(
        PROJECTS_ROOT,
        concurrency=4,
        timeout_s=5.0,
        include_governance=True,
    )
    assert report.passed is True
    assert report.product_tool_count == 28
    assert report.governance_tool_count == 3
    assert report.z3_disjointness.passed is True
    assert report.z3_disjointness.z3_status == "SAT"
    assert report.z3_disjointness.duplicate_tools == []
    assert report.governance_result is not None
    assert report.governance_result.passed is True
    gov_names = sorted(t.name for t in report.governance_result.tools)
    assert gov_names == list(GOVERNANCE_EXPECTED_TOOLS)
    for srv in [*report.product_results, report.governance_result]:
        assert srv.passed is True
        assert srv.missing_tools == []
        assert srv.extra_tools == []
        assert srv.schema_violations == []
        for tool in srv.tools:
            assert tool.description.strip() != ""
            assert tool.input_schema.get("type") == "object"


def _make_probe(
    server_name: str,
    tools: list[ToolSchemaInfo],
    expected: list[str],
    suite: str = "product",
) -> ServerProbeResult:
    """Construct a synthetic ServerProbeResult for negative mutation tests.

    Args:
        server_name: Logical MCP server identifier.
        tools: Simulated runtime tool schemas returned by tools/list.
        expected: Manifest-expected tool names for this server.
        suite: Either 'product' or 'governance'.

    Returns:
        ServerProbeResult fixture instance.
    """
    suite_lit: Literal["product", "governance"] = (
        "governance" if suite == "governance" else "product"
    )
    return ServerProbeResult(
        server_name=server_name,
        suite=suite_lit,
        passed=True,
        tools=tools,
        expected_tools=expected,
        missing_tools=[],
        extra_tools=[],
        schema_violations=[],
        error=None,
        elapsed_ms=10.0,
    )


def _valid_tool(name: str) -> ToolSchemaInfo:
    """Build a valid ToolSchemaInfo fixture for mutation baselines.

    Args:
        name: Tool name.

    Returns:
        Valid ToolSchemaInfo with non-empty description and object schema.
    """
    return ToolSchemaInfo(
        name=name,
        description=f"Verified tool {name}.",
        input_schema={"type": "object", "properties": {}},
    )


@pytest.mark.ac("AC-08")
def test_negative_mutation_tool_set_drift() -> None:
    """Verify missing or unregistered runtime tools fail closed."""
    expected_map = {
        "sandbox-init": ["tool_a", "tool_b"],
        "abstract-ops": ["tool_c"],
    }
    probed = [
        _make_probe(
            "sandbox-init",
            [_valid_tool("tool_a"), _valid_tool("rogue_tool")],
            ["tool_a", "tool_b"],
        ),
        _make_probe("abstract-ops", [_valid_tool("tool_c")], ["tool_c"]),
    ]
    report = evaluate_parity(probed, expected_map)
    assert report.passed is False
    sb_res = next(
        r for r in report.product_results if r.server_name == "sandbox-init"
    )
    assert sb_res.passed is False
    assert "tool_b" in sb_res.missing_tools
    assert "rogue_tool" in sb_res.extra_tools
    assert any("TOOL_SET_DRIFT" in v for v in report.violations)


@pytest.mark.ac("AC-08")
def test_negative_mutation_invalid_tool_schema() -> None:
    """Verify blank descriptions and invalid inputSchema fail closed."""
    bad_desc = ToolSchemaInfo(
        name="tool_a",
        description="   ",
        input_schema={"type": "object", "properties": {}},
    )
    bad_schema = ToolSchemaInfo(
        name="tool_b",
        description="Valid description.",
        input_schema={"type": "string"},
    )
    assert len(validate_tool_schema(bad_desc)) >= 1
    assert len(validate_tool_schema(bad_schema)) >= 1

    expected_map = {"sandbox-init": ["tool_a", "tool_b"]}
    probed = [
        _make_probe("sandbox-init", [bad_desc, bad_schema], ["tool_a", "tool_b"])
    ]
    report = evaluate_parity(probed, expected_map)
    assert report.passed is False
    assert any("SCHEMA_INVALID" in v for v in report.violations)


@pytest.mark.ac("AC-08")
def test_negative_mutation_cross_server_tool_collision_z3_unsat() -> None:
    """Verify duplicate tool names across servers trigger Z3 UNSAT."""
    z3_res = verify_mcp_disjointness_z3(
        {
            "sandbox-init": ["shared_tool", "unique_a"],
            "abstract-ops": ["shared_tool", "unique_b"],
        }
    )
    assert z3_res.passed is False
    assert z3_res.z3_status == "UNSAT"
    assert "shared_tool" in z3_res.duplicate_tools
    assert len(z3_res.unsat_core) >= 1

    expected_map = {
        "sandbox-init": ["shared_tool", "unique_a"],
        "abstract-ops": ["shared_tool", "unique_b"],
    }
    probed = [
        _make_probe(
            "sandbox-init",
            [_valid_tool("shared_tool"), _valid_tool("unique_a")],
            ["shared_tool", "unique_a"],
        ),
        _make_probe(
            "abstract-ops",
            [_valid_tool("shared_tool"), _valid_tool("unique_b")],
            ["shared_tool", "unique_b"],
        ),
    ]
    report = evaluate_parity(probed, expected_map)
    assert report.passed is False
    assert report.z3_disjointness.z3_status == "UNSAT"
    assert any("TOOL_COLLISION" in v for v in report.violations)
