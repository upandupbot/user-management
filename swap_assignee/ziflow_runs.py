"""Background runs that move Ziflow reviewers after a swap is applied.

The scan plans the Ziflow side (``ziflow_plan``) and keeps it here under a
token. When a board's Apply succeeds, the page starts a run for that
board's proofs. The run goes one stage at a time in a background thread,
with a short pause between changes so Ziflow and Jean's tasking service
keep up, and records every stage (done, already done, skipped, failed).
The page polls the run for progress; failed stages can be retried.

State lives in this process's memory, like the scan previews: the app runs
one gunicorn worker. If the app restarts mid-run, the run stops; starting
it again is safe because each stage is re-checked before it's changed.
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .ziflow_client import ZiflowError
from .ziflow_plan import RESULT_ALREADY, RESULT_DONE, RESULT_SKIPPED, StageChange, ZiflowPlan, apply_stage_change

log = logging.getLogger("swap_assignee.ziflow_runs")

RESULT_FAILED = "failed"
PLAN_TTL_SECONDS = 4 * 3600
RUN_TTL_SECONDS = 24 * 3600

_LOCK = threading.Lock()
_PLANS: Dict[str, Dict[str, Any]] = {}
_RUNS: Dict[str, Dict[str, Any]] = {}


def _prune(now: float) -> None:
    for token in [t for t, p in _PLANS.items() if now - p["created_at"] > PLAN_TTL_SECONDS]:
        _PLANS.pop(token, None)
    for rid in [r for r, run in _RUNS.items()
                if run["status"] != "running" and now - run["started_at"] > RUN_TTL_SECONDS]:
        _RUNS.pop(rid, None)


def change_key(c: StageChange) -> str:
    return f"{c.proof_id}:{c.stage_id}"


def store_plan(plan: ZiflowPlan, *, card_boards: Dict[str, str], board_names: Dict[str, str],
               old_label: str, new_label: str) -> str:
    """Keep a scan's Ziflow plan; returns the token the page uses to run it."""
    token = secrets.token_urlsafe(16)
    now = time.time()
    with _LOCK:
        _prune(now)
        _PLANS[token] = {
            "created_at": now, "plan": plan, "card_boards": dict(card_boards),
            "board_names": dict(board_names), "old_label": old_label, "new_label": new_label,
            "started": set(),
        }
    return token


def plan_view(token: str) -> Dict[str, Any]:
    """What the scan shows: summary, changes per board, and what's left alone."""
    p = _PLANS[token]
    plan: ZiflowPlan = p["plan"]
    boards, names = p["card_boards"], p["board_names"]
    by_board: Dict[str, int] = {}
    changes = []
    for c in plan.changes:
        bid = boards.get(c.card_id, "")
        by_board[bid] = by_board.get(bid, 0) + 1
        changes.append({"proof": c.proof_name, "stage": c.stage_name, "status": c.stage_status,
                        "card_id": str(c.card_id or ""),
                        "primary": c.was_primary, "board_id": bid, "board": names.get(bid, "")})
    return {
        "token": token,
        "kind": plan.kind,
        "summary": plan.summary(),
        "by_board": by_board,
        "changes": changes,
        "skipped": [{"proof": s.proof_name, "stage": s.stage_name, "reason": s.reason} for s in plan.skipped],
        "old": p["old_label"], "new": p["new_label"],
    }


def board_of(token: str, change: StageChange) -> str:
    return _PLANS[token]["card_boards"].get(change.card_id, "")


def board_name(token: str, pipe_id: str) -> str:
    p = _PLANS.get(token)
    return (p or {}).get("board_names", {}).get(str(pipe_id), "")


def start_run(
    token: str,
    pipe_id: str,
    *,
    card_ids: Optional[set] = None,
    operator_email: str,
    client_factory: Callable[[], Any],
    on_item: Callable[[Dict[str, Any], StageChange, Dict[str, str]], None] = lambda run, change, res: None,
    pause: float = 1.0,
    only_keys: Optional[set] = None,
    retry_of: str = "",
    meta: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Start the Ziflow changes for one board's proofs (``pipe_id`` "" for
    every board, as an undo does). Returns the run id, or None if there is
    nothing (left) to do. ``card_ids`` limits it to proofs of those job
    cards: the cards the Apply actually changed, so unticked cards keep
    their reviewers. Each stage is started at most once per plan, unless
    retried. ``meta`` is kept on the run (and its retries) for the caller,
    e.g. the saved change an addition belongs to."""
    with _LOCK:
        p = _PLANS.get(token)
        if p is None:
            raise KeyError("This scan has expired. Find their jobs again.")
        plan: ZiflowPlan = p["plan"]
        todo = [c for c in plan.changes
                if (not pipe_id or p["card_boards"].get(c.card_id, "") == str(pipe_id))
                and (card_ids is None or str(c.card_id) in card_ids)
                and (only_keys is not None and change_key(c) in only_keys
                     or only_keys is None and change_key(c) not in p["started"])]
        if not todo:
            return None
        p["started"].update(change_key(c) for c in todo)
        run_id = secrets.token_hex(6)
        run = {
            "id": run_id, "token": token, "pipe_id": str(pipe_id or ""), "kind": plan.kind,
            "meta": dict(meta or {}),
            "board": p["board_names"].get(str(pipe_id), "") if pipe_id else "", "operator_email": operator_email,
            "old_email": plan.old_email, "new_email": plan.new_email,
            "old_label": p["old_label"], "new_label": p["new_label"],
            "status": "running", "started_at": time.time(), "finished_at": None, "retry_of": retry_of,
            "total": len(todo), "items": [], "counts": {RESULT_DONE: 0, RESULT_ALREADY: 0, RESULT_SKIPPED: 0, RESULT_FAILED: 0},
        }
        _RUNS[run_id] = run
    t = threading.Thread(target=_work, name=f"ziflow-run-{run_id}",
                         args=(run, todo, client_factory, on_item, pause), daemon=True)
    t.start()
    return run_id


def retry_failed(run_id: str, **kw) -> Optional[str]:
    """A new run with just the stages that failed in ``run_id``."""
    with _LOCK:
        run = _RUNS.get(run_id)
        if run is None:
            raise KeyError("That run is no longer available.")
        if run["status"] == "running":
            raise ValueError("That run is still going.")
        keys = {i["key"] for i in run["items"] if i["result"] == RESULT_FAILED}
    kw.setdefault("meta", run.get("meta"))
    return start_run(run["token"], run["pipe_id"], only_keys=keys, retry_of=run_id, **kw) if keys else None


def run_status(run_id: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        run = _RUNS.get(run_id)
        if run is None:
            return None
        out = {k: v for k, v in run.items() if k not in ("token", "meta")}
        out["items"] = list(run["items"])
        out["counts"] = dict(run["counts"])
        out["finished"] = len(run["items"])
        return out


def _work(run, todo: List[StageChange], client_factory, on_item, pause: float) -> None:
    try:
        client = client_factory()
    except Exception as exc:  # noqa: BLE001
        client = None
        start_error = f"Could not connect to Ziflow: {exc}"
    else:
        start_error = ""
    for i, change in enumerate(todo):
        if client is None:
            res = {"result": RESULT_FAILED, "detail": start_error}
        else:
            try:
                res = apply_stage_change(client, change, run["old_email"], run["new_email"])
            except ZiflowError as exc:
                res = {"result": RESULT_FAILED, "detail": str(exc)}
            except Exception as exc:  # noqa: BLE001 - one stage must not stop the run
                log.exception("ziflow stage change failed")
                res = {"result": RESULT_FAILED, "detail": f"Unexpected error: {exc}"}
        item = {"key": change_key(change), "proof": change.proof_name, "stage": change.stage_name,
                "card_id": change.card_id, **res}
        with _LOCK:
            run["items"].append(item)
            run["counts"][res["result"]] = run["counts"].get(res["result"], 0) + 1
        try:
            on_item(run, change, res)
        except Exception:  # noqa: BLE001 - recording must not stop the run
            log.exception("recording a ziflow stage failed")
        if res["result"] == RESULT_DONE and pause and i < len(todo) - 1:
            time.sleep(pause)
    with _LOCK:
        run["status"] = "done"
        run["finished_at"] = time.time()


def _reset_for_tests() -> None:
    with _LOCK:
        _PLANS.clear()
        _RUNS.clear()
