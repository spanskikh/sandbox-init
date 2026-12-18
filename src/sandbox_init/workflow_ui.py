"""Thin zero-CDN Starlette ASGI UI for Z3-verified workflow RBAC."""

from __future__ import annotations

import html
import json
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from sandbox_init.workflow_rbac import WorkflowRbacSpec, verify_workflow_z3

_INLINE_CSS = (
    "body{font-family:monospace;margin:1.5rem;color:#111;background:#fafafa}"
    "table{border-collapse:collapse;width:100%}"
    "th,td{border:1px solid #ccc;padding:0.4rem 0.6rem;text-align:left}"
    "th{background:#eee}"
)


def _wants_html(request: Request) -> bool:
    """Return True when the caller requests HTML via query param or Accept."""
    fmt = request.query_params.get("format", "").strip().lower()
    if fmt == "html":
        return True
    if fmt == "json":
        return False
    accept = request.headers.get("accept", "").lower()
    return "text/html" in accept


def _render_html_table(
    title: str,
    headers: list[str],
    rows: list[list[str]],
) -> str:
    """Render a self-contained zero-CDN HTML table document."""
    esc_title = html.escape(title)
    th_html = "".join(f"<th>{html.escape(col)}</th>" for col in headers)
    body_rows: list[str] = []
    for row in rows:
        tds = "".join(f"<td>{html.escape(cell)}</td>" for cell in row)
        body_rows.append(f"<tr>{tds}</tr>")
    tbody_html = "".join(body_rows)
    return (
        "<!DOCTYPE html>"
        "<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<title>{esc_title}</title>"
        f"<style>{_INLINE_CSS}</style></head>"
        f"<body><h1>{esc_title}</h1>"
        f"<table><thead><tr>{th_html}</tr></thead>"
        f"<tbody>{tbody_html}</tbody></table>"
        "</body></html>"
    )


def create_workflow_app(
    spec: WorkflowRbacSpec,
    state_store: dict[str, Any] | None = None,
) -> Starlette:
    """Build a thin zero-CDN Starlette ASGI app enforcing Z3 workflow RBAC.

    Args:
        spec: Validated WorkflowRbacSpec governing states, roles, and actions.
        state_store: Optional mutable state dictionary shared with caller.

    Returns:
        Configured Starlette ASGI application exposing /health, /actions,
        /transition, /rbac-matrix, and /master-data.
    """
    store: dict[str, Any] = state_store if state_store is not None else {}
    store.setdefault("current_state", spec.initial_state)
    store.setdefault("history", [])

    tx_by_id = {tx.id: tx for tx in spec.transitions}

    async def health_endpoint(request: Request) -> Response:
        del request
        return JSONResponse(
            {
                "status": "ok",
                "workflow_id": spec.workflow_id,
                "version": spec.version,
                "current_state": str(store["current_state"]),
            }
        )

    async def actions_endpoint(request: Request) -> Response:
        role = request.query_params.get("role", "").strip()
        if not role:
            return JSONResponse(
                {
                    "error": "BAD_REQUEST",
                    "detail": "Missing required query parameter: role",
                },
                status_code=400,
            )
        current_state = str(store["current_state"])
        allowed_actions: list[dict[str, str]] = []
        for tx in spec.transitions:
            if tx.source != current_state:
                continue
            verdict = verify_workflow_z3(spec, role=role, transition_id=tx.id)
            if verdict.sat:
                allowed_actions.append(
                    {
                        "transition_id": tx.id,
                        "action": tx.action,
                        "source": tx.source,
                        "target": tx.target,
                    }
                )
        return JSONResponse(
            {
                "role": role,
                "current_state": current_state,
                "allowed_actions": allowed_actions,
            }
        )

    async def transition_endpoint(request: Request) -> Response:
        try:
            raw_body = await request.body()
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JSONResponse(
                {"error": "BAD_REQUEST", "detail": "Invalid JSON body"},
                status_code=400,
            )
        if not isinstance(payload, dict):
            return JSONResponse(
                {"error": "BAD_REQUEST", "detail": "JSON body must be object"},
                status_code=400,
            )

        role = str(payload.get("role", "")).strip()
        tx_id = str(payload.get("transition_id", "")).strip()
        action = str(payload.get("action", "")).strip()
        if not role:
            return JSONResponse(
                {"error": "BAD_REQUEST", "detail": "Missing role field"},
                status_code=400,
            )

        current_state = str(store["current_state"])
        tx = None
        if tx_id:
            tx = tx_by_id.get(tx_id)
            if tx is None:
                return JSONResponse(
                    {
                        "error": "NOT_FOUND",
                        "detail": f"Unknown transition: {tx_id}",
                    },
                    status_code=404,
                )
        elif action:
            matches = [
                cand
                for cand in spec.transitions
                if cand.source == current_state and cand.action == action
            ]
            if not matches:
                return JSONResponse(
                    {
                        "error": "NOT_FOUND",
                        "detail": f"No transition for action: {action}",
                    },
                    status_code=404,
                )
            if len(matches) > 1:
                return JSONResponse(
                    {
                        "error": "CONFLICT",
                        "detail": f"Ambiguous action: {action}",
                    },
                    status_code=409,
                )
            tx = matches[0]
        else:
            return JSONResponse(
                {
                    "error": "BAD_REQUEST",
                    "detail": "Specify transition_id or action",
                },
                status_code=400,
            )

        # INVARIANT: Fail-closed Z3 RBAC check before any state mutation.
        verdict = verify_workflow_z3(spec, role=role, transition_id=tx.id)
        if not verdict.sat:
            return JSONResponse(
                {
                    "error": "FORBIDDEN",
                    "detail": "; ".join(verdict.violations),
                    "unsat_cores": verdict.unsat_cores,
                },
                status_code=403,
            )

        if tx.source != current_state:
            return JSONResponse(
                {
                    "error": "CONFLICT",
                    "detail": (
                        f"Transition {tx.id} expects {tx.source}, "
                        f"current state is {current_state}"
                    ),
                },
                status_code=409,
            )

        previous_state = current_state
        store["current_state"] = tx.target
        history_obj = store.setdefault("history", [])
        if isinstance(history_obj, list):
            history_obj.append(
                {
                    "transition_id": tx.id,
                    "role": role,
                    "previous_state": previous_state,
                    "current_state": tx.target,
                }
            )
            history_count = len(history_obj)
        else:
            history_count = 1

        return JSONResponse(
            {
                "previous_state": previous_state,
                "current_state": tx.target,
                "transition_id": tx.id,
                "role": role,
                "history_count": history_count,
            }
        )

    async def rbac_matrix_endpoint(request: Request) -> Response:
        matrix: list[dict[str, Any]] = []
        for role_def in spec.roles:
            for tx in spec.transitions:
                verdict = verify_workflow_z3(
                    spec, role=role_def.id, transition_id=tx.id
                )
                matrix.append(
                    {
                        "role": role_def.id,
                        "transition_id": tx.id,
                        "action": tx.action,
                        "source": tx.source,
                        "target": tx.target,
                        "allowed": verdict.sat,
                    }
                )
        if _wants_html(request):
            html_rows = [
                [
                    str(item["role"]),
                    str(item["transition_id"]),
                    str(item["action"]),
                    str(item["source"]),
                    str(item["target"]),
                    "ALLOW" if item["allowed"] else "DENY",
                ]
                for item in matrix
            ]
            doc = _render_html_table(
                f"RBAC Matrix: {spec.workflow_id}",
                ["Role", "Transition", "Action", "Source", "Target", "Access"],
                html_rows,
            )
            return HTMLResponse(doc)
        return JSONResponse(
            {
                "workflow_id": spec.workflow_id,
                "roles": [r.id for r in spec.roles],
                "matrix": matrix,
            }
        )

    async def master_data_endpoint(request: Request) -> Response:
        items = [
            {
                "id": entry.id,
                "category": entry.category,
                "value": entry.value,
                "active": entry.active,
            }
            for entry in spec.master_data
        ]
        if _wants_html(request):
            html_rows = [
                [
                    str(item["id"]),
                    str(item["category"]),
                    str(item["value"]),
                    "true" if item["active"] else "false",
                ]
                for item in items
            ]
            doc = _render_html_table(
                f"Master Data: {spec.workflow_id}",
                ["ID", "Category", "Value", "Active"],
                html_rows,
            )
            return HTMLResponse(doc)
        return JSONResponse(
            {
                "workflow_id": spec.workflow_id,
                "master_data": items,
            }
        )

    routes = [
        Route("/health", health_endpoint, methods=["GET"]),
        Route("/actions", actions_endpoint, methods=["GET"]),
        Route("/transition", transition_endpoint, methods=["POST"]),
        Route("/rbac-matrix", rbac_matrix_endpoint, methods=["GET"]),
        Route("/master-data", master_data_endpoint, methods=["GET"]),
    ]
    return Starlette(debug=False, routes=routes)
