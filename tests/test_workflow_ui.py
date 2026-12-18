"""Red-phase Starlette ASGI tests for sandbox_init.workflow_ui (CR-052)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from typing import Any

import pytest
from starlette.testclient import TestClient

from sandbox_init.workflow_rbac import WorkflowRbacSpec
from sandbox_init.workflow_ui import create_workflow_app

_EXTERNAL_CDN_RE = re.compile(r"(?:https?://|//cdn\.)", re.IGNORECASE)


def _build_spec() -> WorkflowRbacSpec:
    """Construct a valid 3-state RBAC workflow spec for ASGI UI testing.

    Returns:
        Validated WorkflowRbacSpec instance.
    """
    payload: dict[str, Any] = {
        "workflow_id": "release_approval",
        "version": "1.0.0",
        "states": [
            {"id": "draft", "label": "Draft"},
            {"id": "in_review", "label": "In Review"},
            {"id": "approved", "label": "Approved"},
        ],
        "initial_state": "draft",
        "terminal_states": ["approved"],
        "roles": [
            {"id": "author", "label": "Author", "permissions": ["submit"]},
            {"id": "approver", "label": "Approver", "permissions": ["approve"]},
            {"id": "viewer", "label": "Viewer", "permissions": []},
        ],
        "transitions": [
            {
                "id": "t_submit",
                "source": "draft",
                "target": "in_review",
                "action": "submit",
                "allowed_roles": ["author"],
            },
            {
                "id": "t_approve",
                "source": "in_review",
                "target": "approved",
                "action": "approve",
                "allowed_roles": ["approver"],
            },
        ],
        "master_data": [
            {
                "id": "md_tier_1",
                "category": "tier",
                "value": "fast-impacted",
                "active": True,
            },
            {
                "id": "md_tier_3",
                "category": "tier",
                "value": "release-gate",
                "active": True,
            },
        ],
    }
    return WorkflowRbacSpec.model_validate(payload)


@pytest.mark.ac("AC-05")
def test_health_and_role_filtered_actions() -> None:
    """Verify /health and /actions?role=... enforce strict role filtering."""
    app = create_workflow_app(_build_spec())
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    health_data = health.json()
    assert health_data["status"] == "ok"
    assert health_data["workflow_id"] == "release_approval"
    assert health_data["current_state"] == "draft"

    author_resp = client.get("/actions", params={"role": "author"})
    assert author_resp.status_code == 200
    author_actions = author_resp.json()["allowed_actions"]
    assert [a["transition_id"] for a in author_actions] == ["t_submit"]

    viewer_resp = client.get("/actions", params={"role": "viewer"})
    assert viewer_resp.status_code == 200
    assert viewer_resp.json()["allowed_actions"] == []

    missing_role = client.get("/actions")
    assert missing_role.status_code == 400


@pytest.mark.ac("AC-05")
def test_unauthorized_transition_returns_403_and_preserves_state() -> None:
    """Verify unauthorized POST /transition returns 403 without mutating state."""
    app = create_workflow_app(_build_spec())
    client = TestClient(app)

    # INVARIANT: Viewer must receive 403 and state must remain draft.
    denied = client.post(
        "/transition",
        json={"role": "viewer", "transition_id": "t_submit"},
    )
    assert denied.status_code == 403
    denied_body = denied.json()
    assert denied_body["error"] == "FORBIDDEN"
    assert len(denied_body["unsat_cores"]) >= 1
    assert client.get("/health").json()["current_state"] == "draft"

    ok_submit = client.post(
        "/transition",
        json={"role": "author", "transition_id": "t_submit"},
    )
    assert ok_submit.status_code == 200
    assert ok_submit.json()["previous_state"] == "draft"
    assert ok_submit.json()["current_state"] == "in_review"

    # INVARIANT: Author cannot approve even when state is in_review.
    denied_approve = client.post(
        "/transition",
        json={"role": "author", "transition_id": "t_approve"},
    )
    assert denied_approve.status_code == 403
    assert client.get("/health").json()["current_state"] == "in_review"

    ok_approve = client.post(
        "/transition",
        json={"role": "approver", "transition_id": "t_approve"},
    )
    assert ok_approve.status_code == 200
    assert ok_approve.json()["current_state"] == "approved"


@pytest.mark.ac("AC-05")
def test_rbac_matrix_and_master_data_views() -> None:
    """Verify /rbac-matrix and /master-data return accurate JSON and HTML views."""
    app = create_workflow_app(_build_spec())
    client = TestClient(app)

    matrix_resp = client.get("/rbac-matrix")
    assert matrix_resp.status_code == 200
    matrix_data = matrix_resp.json()
    assert matrix_data["workflow_id"] == "release_approval"
    rows = {
        (row["role"], row["transition_id"]): row["allowed"]
        for row in matrix_data["matrix"]
    }
    assert rows[("author", "t_submit")] is True
    assert rows[("viewer", "t_submit")] is False
    assert rows[("approver", "t_approve")] is True
    assert rows[("author", "t_approve")] is False

    md_resp = client.get("/master-data")
    assert md_resp.status_code == 200
    md_items = md_resp.json()["master_data"]
    assert {item["id"] for item in md_items} == {"md_tier_1", "md_tier_3"}

    html_matrix = client.get("/rbac-matrix", params={"format": "html"})
    assert html_matrix.status_code == 200
    assert "text/html" in html_matrix.headers.get("content-type", "")

    html_md = client.get("/master-data", params={"format": "html"})
    assert html_md.status_code == 200
    assert "text/html" in html_md.headers.get("content-type", "")


@pytest.mark.ac("AC-05")
def test_zero_external_cdn_assets_across_endpoints() -> None:
    """Verify zero http://, https://, or //cdn URLs appear in any UI response."""
    app = create_workflow_app(_build_spec())
    client = TestClient(app)

    endpoints: tuple[tuple[str, dict[str, str]], ...] = (
        ("/health", {}),
        ("/actions", {"role": "author"}),
        ("/rbac-matrix", {}),
        ("/rbac-matrix", {"format": "html"}),
        ("/master-data", {}),
        ("/master-data", {"format": "html"}),
    )
    for path, params in endpoints:
        resp = client.get(path, params=params)
        assert resp.status_code == 200
        assert _EXTERNAL_CDN_RE.search(resp.text) is None, f"CDN leak in {path}"


@pytest.mark.ac("AC-05")
def test_workflow_ui_rss_under_250_mb() -> None:
    """Verify isolated workflow_ui process stays strictly below 250 MB RSS."""
    spec_json = json.dumps(_build_spec().model_dump())
    probe_code = "\n".join(
        (
            "import json, pathlib, re, resource, sys",
            "from starlette.testclient import TestClient",
            "from sandbox_init.workflow_rbac import WorkflowRbacSpec",
            "from sandbox_init.workflow_ui import create_workflow_app",
            f"spec = WorkflowRbacSpec.model_validate(json.loads({spec_json!r}))",
            "client = TestClient(create_workflow_app(spec))",
            "assert client.get('/health').status_code == 200",
            "assert client.get('/actions?role=author').status_code == 200",
            "assert client.get('/rbac-matrix?format=html').status_code == 200",
            "assert client.get('/master-data?format=html').status_code == 200",
            "proc_status = pathlib.Path('/proc/self/status')",
            "hwm_kb = None",
            "if proc_status.is_file():",
            "    m = re.search(r'^VmHWM:\\s+(\\d+)\\s+kB$', proc_status.read_text(), re.M)",
            "    hwm_kb = int(m.group(1)) if m else None",
            "if hwm_kb is not None:",
            "    rss_mb = hwm_kb / 1024.0",
            "else:",
            "    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss",
            "    div = (1024.0 * 1024.0) if sys.platform == 'darwin' else 1024.0",
            "    rss_mb = raw / div",
            "print(f'{rss_mb:.2f}')",
        )
    )
    # WORKAROUND: Linux fork() inherits parent ru_maxrss across execve();
    # reading /proc/self/status VmHWM isolates true child peak RSS.
    out = subprocess.check_output(
        [sys.executable, "-c", probe_code],
        text=True,
    )
    rss_mb = float(out.strip())
    assert 0.0 < rss_mb < 250.0, f"Workflow UI RSS {rss_mb:.2f} MB >= 250 MB"
