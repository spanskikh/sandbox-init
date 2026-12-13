"""Offline unit and MCP stdio contract tests for governance_mcp (CR-041)."""

import subprocess
from pathlib import Path

import pytest

from sandbox_init.governance_mcp.render_agents import (
    main as render_main,
)
from sandbox_init.governance_mcp.render_agents import (
    render_agents_markdown,
)
from sandbox_init.governance_mcp.server import (
    check_cr_preflight,
    get_devprocess,
    get_escalation_template,
    get_hat_playbook,
    mcp,
    validate_escalation_brief,
    verify_cluster_manifest,
)

VALID_BRIEF_MD = """# ESCALATION BRIEF: CR-041 | telemetry-ops
- **Hat:** `SDET`
- **Trigger:** `ESC-01`
- **Baseline / Observed Test Time:** `10.0s / 12.0s`
- **Status:** `BLOCKED — AWAITING HITL`

## 1. Blocker Summary
Max flush latency 50ms conflicts with min batch size 100 at 10Hz input rate.

## 2. Evidence
~~~text
Z3 Unsat Core: [inv_max_flush_50ms, inv_min_batch_100, rate_10hz]
~~~

## 3. Options & Trade-Offs
* **Option A (Recommended):** Split flush trigger on OR condition
  * *Impact:* Preserves 50ms latency SLA with smaller frame batches
  * *Risk:* Slightly higher protobuf framing overhead
* **Option B:** Relax latency SLA to 10s
  * *Impact:* Keeps dense batching
  * *Risk:* Breaches cold-chain alarm SLA

## 4. HITL Question
Approve Option A and update Z3 invariant?

---

## 5. HITL Resolution
- **Selected Option:** `A`
- **Directive:** `Update flush trigger to elapsed_ms >= 50 or frames >= 100.`
- **Promote to ADR:** `true`
"""


@pytest.mark.ac("AC-03")
def test_validate_escalation_brief_accepts_valid_resolution() -> None:
    res = validate_escalation_brief(VALID_BRIEF_MD)
    assert res["valid"] is True
    assert res["error"] is None
    assert res["brief"]["cr_id"] == "CR-041"
    assert res["brief"]["resolution"]["selected_option"] == "A"
    assert res["brief"]["resolution"]["promote_to_adr"] is True


@pytest.mark.ac("AC-03")
@pytest.mark.parametrize(
    ("patch_from", "patch_to", "expected_err"),
    [
        ("Z3 Unsat Core:", "/" + "home/alice/secrets.txt", "Sanitization failed"),
        ("Z3 Unsat Core:", "api_key=sk-secret123456", "Sanitization failed"),
        (
            "- **Trigger:** `ESC-01`\n- **Baseline / Observed Test Time:** `10.0s / 12.0s`",
            "- **Trigger:** `ESC-03`\n- **Baseline / Observed Test Time:** `10.0s / 19.0s`",
            "2.0 * baseline",
        ),
    ],
)
def test_validate_escalation_brief_rejects_violations(
    patch_from: str, patch_to: str, expected_err: str
) -> None:
    broken = VALID_BRIEF_MD.replace(patch_from, patch_to)
    res = validate_escalation_brief(broken)
    assert res["valid"] is False
    assert expected_err in str(res["error"])


@pytest.mark.ac("AC-01")
def test_ssot_resources_and_hat_playbooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "docs" / "templates").mkdir(parents=True)
    (tmp_path / "DEVPROCESS.md").write_text("# SSoT DEVPROCESS CAPA-019", encoding="utf-8")
    (tmp_path / "docs" / "templates" / "ESCALATION_BRIEF.md").write_text(
        "# Template", encoding="utf-8"
    )
    monkeypatch.setenv("SPANSKIKH_ROOT", str(tmp_path))

    assert "CAPA-019" in get_devprocess()
    assert "# Template" in get_escalation_template()
    assert "Clarify-Gate" in get_hat_playbook("architect")
    with pytest.raises(ValueError, match="Unknown hat role"):
        get_hat_playbook("unknown")


@pytest.mark.ac("AC-04")
def test_check_cr_preflight_enforces_branch_clean_and_no_brief(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Tester"], check=True)
    (tmp_path / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "README.md"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    on_main = check_cr_preflight(str(tmp_path))
    assert on_main["passed"] is False
    assert on_main["branch_valid"] is False

    subprocess.run(
        ["git", "-C", str(tmp_path), "checkout", "-b", "feat/cr-041-gov"],
        check=True,
        capture_output=True,
    )
    clean_feat = check_cr_preflight(str(tmp_path))
    assert clean_feat["passed"] is True

    (tmp_path / "ESCALATION_BRIEF.md").write_text("blocked", encoding="utf-8")
    blocked_feat = check_cr_preflight(str(tmp_path))
    assert blocked_feat["passed"] is False
    assert blocked_feat["no_pending_brief"] is False


@pytest.mark.ac("AC-06")
def test_render_agents_cli_generates_clean_markdown(tmp_path: Path) -> None:
    ssot = tmp_path / "spanskikh"
    ssot.mkdir()
    (ssot / "DEVPROCESS.md").write_text("# Rules CAPA-019 ESCALATION_BRIEF.md", encoding="utf-8")
    out_file = tmp_path / "telemetry-ops" / "AGENTS.md"

    rc = render_main(
        ["--repo-name", "telemetry-ops", "--spanskikh-root", str(ssot), "--out", str(out_file)]
    )
    assert rc == 0
    rendered = out_file.read_text(encoding="utf-8")
    assert "telemetry-ops" in rendered
    assert "ESCALATION_BRIEF.md" in rendered
    assert ("/" + "home/") not in rendered
    assert render_agents_markdown("telemetry-ops", "") != rendered


@pytest.mark.ac("AC-03")
@pytest.mark.asyncio
async def test_verify_cluster_manifest_tool_registered_and_deterministic() -> None:
    tools = await mcp.list_tools()
    tool_names = sorted(t.name for t in tools)
    assert "verify_cluster_manifest" in tool_names

    res1 = verify_cluster_manifest()
    res2 = verify_cluster_manifest()
    assert res1 == res2
    assert res1["passed"] is True
    assert res1["schema_valid"] is True
    assert res1["z3_status"] == "SAT"
    assert res1["total_disjoint_tools"] == 28
    assert res1["total_offline_tests"] == 846
    assert ("/" + "home/") not in str(res1)


@pytest.mark.ac("AC-03")
def test_verify_cluster_manifest_tool_rejects_tampered_manifest() -> None:
    tmp_dir = Path(__file__).resolve().parents[2] / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    bad_file = tmp_dir / "cr046_gov_mcp_bad_manifest.json"
    try:
        bad_file.write_text('{"schema_version": "1.0.0"}', encoding="utf-8")
        res = verify_cluster_manifest(str(bad_file))
        assert res["passed"] is False
        assert res["schema_valid"] is False
        assert len(res["violations"]) >= 1
        assert ("/" + "home/") not in str(res)
    finally:
        if bad_file.exists():
            bad_file.unlink()
