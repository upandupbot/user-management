"""Test helpers: a fake Pipefy GraphQL client driven by a routing table."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def load_fixture(name: str) -> Dict[str, Any]:
    with open(FIXTURES / name, "r", encoding="utf-8") as fh:
        return json.load(fh)


class FakeClient:
    """A pluggable GraphQL client. You either provide a `router(query, variables) -> data`
    callable, or pre-stage responses keyed by a substring of the query."""

    def __init__(
        self,
        router: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
        responses: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.router = router
        self.responses = responses or {}
        self.calls: List[Dict[str, Any]] = []

    def execute(self, query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        v = variables or {}
        self.calls.append({"query": query, "variables": v})
        if self.router:
            return self.router(query, v)
        for key, val in self.responses.items():
            if key in query:
                return val() if callable(val) else val
        raise AssertionError(f"FakeClient: no response staged for query: {query[:80]}...")


# ---------- background jobs ----------

def job_store(client):
    return client.application.extensions["swap_jobs"]["store"]


def seed_preview(client, token, entry):
    """Save a board's scan, as the wizard does."""
    from swap_assignee.swap_engine import card_plan_to_dict

    job_store(client).put_plan(
        "pipefy", {**entry, "plans": [card_plan_to_dict(p) for p in entry["plans"]]}, ttl_seconds=1800, token=token)


def wait_job(client, job_id, body=None, timeout=10):
    """Poll a job like the page does, until it ends."""
    import time

    end = time.time() + timeout
    while time.time() < end:
        job = client.post(f"/api/jobs/{job_id}", json=body or {}).get_json()
        if job["status"] in ("done", "cancelled", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} didn't finish: {job}")


def post_job(client, path, body):
    """Send a change and wait for its result."""
    resp = client.post(path, json=body)
    assert resp.status_code == 200, resp.get_json()
    return wait_job(client, resp.get_json()["job_id"], body)["result"]
