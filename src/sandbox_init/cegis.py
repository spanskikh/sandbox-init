from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import ValidationError

from sandbox_init.contracts import AllocationProposal, VerificationVerdict
from sandbox_init.store import AuditStore
from sandbox_init.topology import resolve_topology_config
from sandbox_init.verifier import verify_allocation


def resolve_ollama_url() -> str:
    """Resolve OLLAMA_URL dynamically at request time via topology config."""
    return resolve_topology_config().ollama_url


def resolve_ollama_model() -> str:
    """Resolve OLLAMA_MODEL dynamically at request time."""
    return os.getenv("OLLAMA_MODEL", "qwen2.5-coder:7b")


@dataclass(frozen=True)
class CegisResult:
    converged: bool
    iterations: int
    final_verdict: VerificationVerdict | None
    history: list[VerificationVerdict]


async def _propose_from_llm(
    client: httpx.AsyncClient,
    ollama_url: str,
    model: str,
    goal: str,
    feedback: list[str],
    seed: int = 42,
) -> AllocationProposal:
    """Query local Ollama for a schema-constrained AllocationProposal."""
    system_prompt = (
        "You are a cluster resource planner. Return ONLY a JSON object "
        "matching the schema. Allocate integer GiB for llm_ram_gb, "
        "db_ram_gb, total_budget_gb, and reserve_gb."
    )
    user_prompt = f"Goal: {goal}\n"
    if feedback:
        joined = "\n".join(f"- Iteration {i + 1} failed: {msg}" for i, msg in enumerate(feedback))
        user_prompt += f"\nPrevious Z3 counterexamples (fix these constraints):\n{joined}\n"

    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "format": AllocationProposal.model_json_schema(),
        "options": {
            "temperature": 0.0,
            "seed": seed,
            "num_ctx": 4096,
        },
    }

    resp = await client.post(f"{ollama_url}/api/chat", json=payload, timeout=120.0)
    resp.raise_for_status()
    raw_content = resp.json()["message"]["content"]
    return AllocationProposal.model_validate_json(raw_content)


async def run_cegis_loop(
    goal: str,
    db_path: str = ":memory:",
    max_iters: int = 5,
    ollama_url: str | None = None,
    model: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> CegisResult:
    """Closed-loop CEGIS verifier: LLM -> Pydantic -> Z3 -> DuckDB."""
    resolved_url = resolve_ollama_url() if ollama_url is None else ollama_url
    resolved_model = resolve_ollama_model() if model is None else model
    feedback: list[str] = []
    history: list[VerificationVerdict] = []
    store = AuditStore(db_path)

    try:
        async with httpx.AsyncClient(transport=transport) as client:
            for step in range(max_iters):
                try:
                    proposal = await _propose_from_llm(
                        client=client,
                        ollama_url=resolved_url,
                        model=resolved_model,
                        goal=goal,
                        feedback=feedback,
                        seed=42 + step,
                    )
                except (ValidationError, json.JSONDecodeError, KeyError) as exc:
                    feedback.append(f"Schema/JSON error: {exc}")
                    continue

                verdict = verify_allocation(proposal)
                store.record(verdict)
                history.append(verdict)

                if verdict.status == "SAT":
                    return CegisResult(
                        converged=True,
                        iterations=step + 1,
                        final_verdict=verdict,
                        history=history,
                    )

                feedback.append(verdict.counterexample or "UNSAT constraint violation")

        return CegisResult(
            converged=False,
            iterations=max_iters,
            final_verdict=history[-1] if history else None,
            history=history,
        )
    finally:
        store.close()


def main() -> None:
    """CLI smoke-test triggering an initial UNSAT before Z3 counterexample repair."""
    goal = (
        "Configure node 'rhino' (total_budget_gb=16, reserve_gb=4). "
        "Try allocating llm_ram_gb=10 and db_ram_gb=4 first; "
        "if rejected, reduce llm_ram_gb to fit."
    )
    default_db = str(resolve_topology_config().audit_db_path)
    res = asyncio.run(run_cegis_loop(goal=goal, db_path=default_db, max_iters=4))
    print(f"Converged: {res.converged} in {res.iterations} iteration(s)")
    for idx, v in enumerate(res.history, 1):
        print(
            f"  Iter {idx}: status={v.status} llm={v.proposal.llm_ram_gb}G "
            f"db={v.proposal.db_ram_gb}G slack={v.slack_gb} ce={v.counterexample}"
        )


if __name__ == "__main__":
    main()
