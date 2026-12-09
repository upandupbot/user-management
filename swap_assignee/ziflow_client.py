"""Ziflow API calls used to move reviewers when someone is swapped.

Three calls cover the whole swap (checked live on a dydxtest proof, 9 Dec 2026):

- ``search_reviewer_proofs(email)``: every open proof the person reviews,
  with stages, statuses, primary decision makers and members, in one paged
  search (100 a page). It includes proofs where the person is only on a
  stage that hasn't started.
- ``get_proof(id)``: one proof, read again just before changing it.
- ``update_stage(proof_id, stage_id, body)``: one PUT that adds the new
  person, makes them primary decision maker and removes the old person.
  Jean's tasking service then closes the old review task (No decision) and
  creates the new one, within about 15 seconds.

Ziflow does NOT refuse changes to a locked proof, so callers must skip
locked proofs themselves (the search leaves them out by default).

Slow or failing calls are retried after 5 s, 20 s and 60 s on a timeout,
a dropped connection, HTTP 429 (respecting Retry-After) or a 5xx. Other
errors (e.g. 422) are raised at once as ``ZiflowError``: retrying won't
change the answer. The token is never logged.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence

import requests

log = logging.getLogger("swap_assignee.ziflow")

DEFAULT_API_URL = "https://api.ziflow.io/v1"

# What the search returns per proof: enough to plan a swap without reading
# each proof again. Checked against the live API.
SEARCH_FIELDS = ",".join((
    "id", "name", "version", "locked", "archived", "status", "pass_through_value",
    "stages.id", "stages.name", "stages.status.*", "stages.final_status_calculation.*",
    "stages.members.*",
))

RETRY_WAITS = (5.0, 20.0, 60.0)
MAX_RETRY_AFTER = 120.0


class ZiflowError(Exception):
    """A Ziflow call failed. ``status`` is the HTTP status (0 when no
    response arrived); ``retryable`` says whether trying later may work."""

    def __init__(self, message: str, *, status: int = 0, retryable: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def _is_retryable(status: int) -> bool:
    return status == 429 or status >= 500


def _retry_after(resp) -> Optional[float]:
    try:
        return min(MAX_RETRY_AFTER, max(0.0, float(resp.headers.get("Retry-After"))))
    except (TypeError, ValueError):
        return None


def _error_text(resp) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            return str(data.get("message") or data.get("error") or data)[:300]
    except ValueError:
        pass
    return (resp.text or "")[:300]


class ZiflowClient:
    """Small Ziflow API client. Use one per thread (the HTTP session isn't
    shared safely between threads)."""

    def __init__(
        self,
        token: str,
        base_url: str = DEFAULT_API_URL,
        *,
        session: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 60.0,
        retry_waits: Sequence[float] = RETRY_WAITS,
    ) -> None:
        if not token:
            raise ValueError("Ziflow token is required")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retry_waits = tuple(retry_waits)
        self._sleep = sleep
        self._session = session or requests.Session()
        self._headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        }

    # ---------- transport ----------

    def _request(self, method: str, path: str, *, body: Any = None, what: str = "") -> Any:
        url = self.base_url + path
        label = what or f"{method} {path}"
        attempts = len(self.retry_waits) + 1
        for attempt in range(1, attempts + 1):
            wait = self.retry_waits[attempt - 1] if attempt <= len(self.retry_waits) else None
            try:
                resp = self._session.request(method, url, headers=self._headers, json=body, timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as exc:
                if wait is None:
                    raise ZiflowError(f"{label}: no response from Ziflow ({type(exc).__name__})", retryable=True)
                log.warning("Ziflow %s: %s, retrying in %ss (attempt %d of %d)",
                            label, type(exc).__name__, wait, attempt, attempts)
                self._sleep(wait)
                continue
            status = resp.status_code
            if status < 400:
                if not resp.content:
                    return {}
                try:
                    return resp.json()
                except ValueError:
                    return {}
            if _is_retryable(status) and wait is not None:
                wait = _retry_after(resp) if status == 429 and _retry_after(resp) is not None else wait
                log.warning("Ziflow %s: HTTP %s, retrying in %ss (attempt %d of %d)",
                            label, status, wait, attempt, attempts)
                self._sleep(wait)
                continue
            raise ZiflowError(f"{label}: HTTP {status} {_error_text(resp)}".strip(),
                              status=status, retryable=_is_retryable(status))
        raise ZiflowError(f"{label}: gave up after {attempts} attempts", retryable=True)  # pragma: no cover

    # ---------- calls ----------

    def search_reviewer_proofs(
        self,
        email: str,
        *,
        include_locked: bool = False,
        include_archived: bool = False,
        page_size: int = 100,
        fields: str = SEARCH_FIELDS,
    ) -> Iterator[Dict[str, Any]]:
        """Every proof where ``email`` is a reviewer on any stage, page by
        page. Locked and archived proofs are left out unless asked for."""
        body: Dict[str, Any] = {"reviewer": [{"email": email}], "fields": fields}
        if not include_locked:
            body["locked"] = [False]
        if not include_archived:
            body["archived"] = [False]
        page = 1
        while True:
            data = self._request("POST", f"/proofs/search?page={page}&count={int(page_size)}",
                                 body=body, what=f"search proofs for {email} (page {page})")
            for proof in (data.get("proofs") or []) if isinstance(data, dict) else []:
                yield proof
            if not (isinstance(data, dict) and data.get("has_more")):
                return
            page += 1

    def get_proof(self, proof_id: str) -> Dict[str, Any]:
        return self._request("GET", f"/proofs/{proof_id}", what=f"read proof {proof_id}")

    def update_stage(self, proof_id: str, stage_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        """One PUT to a stage. ``body["id"]`` must be the stage id; members
        listed by ``{"id": ...}`` are kept, ``{"email": ...}`` ones added,
        and any left out are removed."""
        if body.get("id") != stage_id:
            raise ValueError("stage body id must match stage_id")
        return self._request("PUT", f"/proofs/{proof_id}/stages/{stage_id}", body=body,
                             what=f"update stage {stage_id} of proof {proof_id}")


# ---------- helpers for reading what the API returns ----------

def status_of(obj: Optional[Dict[str, Any]]) -> str:
    """A proof's or stage's status ("in_progress", "not_started",
    "completed", ...). The API returns it as a string or as {"status": ...}."""
    if not obj:
        return ""
    st = obj.get("status")
    if isinstance(st, dict):
        st = st.get("status")
    return str(st or "")


def member_email(member: Dict[str, Any]) -> str:
    return str(member.get("email") or "").strip().lower()


def find_member(stage: Dict[str, Any], email: str) -> Optional[Dict[str, Any]]:
    email = email.strip().lower()
    return next((m for m in stage.get("members") or [] if member_email(m) == email), None)


def primary_of(stage: Dict[str, Any]) -> Dict[str, str]:
    """{"type", "email", "id"} of the stage's decision rule."""
    fsc = stage.get("final_status_calculation") or {}
    return {
        "type": str(fsc.get("type") or ""),
        "email": str(fsc.get("reviewer_email") or "").strip().lower(),
        "id": str(fsc.get("reviewer_id") or ""),
    }


def proof_card_id(proof: Dict[str, Any]) -> str:
    """The Slipstream job card a proof belongs to, from its pass-through
    value (JSON with card_id, or the card id itself). "" if none."""
    raw = proof.get("pass_through_value")
    if not raw:
        return ""
    if isinstance(raw, dict):
        return str(raw.get("card_id") or "")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return str(raw).strip() if str(raw).strip().isdigit() else ""
    if isinstance(data, dict):
        return str(data.get("card_id") or "")
    return str(data) if str(data).isdigit() else ""


def build_ziflow_client(cfg) -> Optional[ZiflowClient]:
    """A client from the app's settings, or None when no token is set."""
    token = getattr(cfg, "ziflow_token", None)
    if not token:
        return None
    return ZiflowClient(token, getattr(cfg, "ziflow_api_url", None) or DEFAULT_API_URL)
