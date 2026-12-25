"""Background runs that move Ziflow reviewers after a swap is applied.

The scan plans the Ziflow side (``ziflow_plan``) and saves the plan in the
database under a token. When a board's Apply succeeds, a ``ziflow`` job is
added for that board's proofs (``jobs``). The worker goes one stage at a
time, with a short pause between changes so Ziflow and Jean's tasking
service keep up, and records every stage (done, already done, skipped,
failed). The page polls the run for progress; failed stages can be retried.

If the worker stops mid-run, the next one carries on from the first stage
without a recorded result. That's safe because each stage is re-checked
before it's changed.
"""
from __future__ import annotations

import logging
import time
from dataclasses import asdict
from typing import Any, Callable, Dict, List, Optional

from .jobs import JOB_CANCELLED, JOB_QUEUED, JOB_RUNNING, JobControl, JobStore
from .ziflow_client import ZiflowError
from .ziflow_plan import (
    RESULT_ALREADY, RESULT_DONE, RESULT_SKIPPED, StageChange, ZiflowPlan, apply_stage_change, change_from_dict,
    plan_from_dict, plan_to_dict,
)

log = logging.getLogger("swap_assignee.ziflow_runs")

JOB_KIND = "ziflow"
RESULT_FAILED = "failed"
PLAN_TTL_SECONDS = 4 * 3600

_EMPTY_COUNTS = {RESULT_DONE: 0, RESULT_ALREADY: 0, RESULT_SKIPPED: 0, RESULT_FAILED: 0}


def change_key(c: StageChange) -> str:
    return f"{c.proof_id}:{c.stage_id}"


class ZiflowRuns:
    def __init__(self, store: JobStore) -> None:
        self.store = store

    # ---------- plans ----------
    def store_plan(self, plan: ZiflowPlan, *, card_boards: Dict[str, str], board_names: Dict[str, str],
                   old_label: str, new_label: str, operator_email: str = "") -> str:
        """Keep a scan's Ziflow plan; returns the token the page uses to run it."""
        return self.store.put_plan("ziflow", {
            "plan": plan_to_dict(plan),
            "card_boards": {str(k): str(v) for k, v in card_boards.items()},
            "board_names": {str(k): str(v) for k, v in board_names.items()},
            "old_label": old_label, "new_label": new_label, "started": [],
        }, ttl_seconds=PLAN_TTL_SECONDS, operator_email=operator_email)

    def plan_view(self, token: str) -> Dict[str, Any]:
        """What the scan shows: summary, changes per board, and what's left alone."""
        p = self.store.get_plan(token)
        if p is None:
            raise KeyError("This scan has expired. Find their jobs again.")
        plan = plan_from_dict(p["plan"])
        boards, names = p["card_boards"], p["board_names"]
        by_board: Dict[str, int] = {}
        changes = []
        for c in plan.changes:
            bid = boards.get(str(c.card_id), "")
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

    # ---------- runs ----------
    def start_run(self, token: str, pipe_id: str, *, card_ids: Optional[set] = None, operator_email: str,
                  meta: Optional[Dict[str, Any]] = None, client_ref: str = "") -> Optional[str]:
        """Add a job for one board's proofs (``pipe_id`` "" for every board,
        as an undo does). Returns the run id, or None if there is nothing
        (left) to do. ``card_ids`` limits it to proofs of those job cards:
        the cards the Apply actually changed, so unticked cards keep their
        reviewers. Each stage is started at most once per plan, unless
        retried. ``meta`` is kept on the run (and its retries) for the
        caller, e.g. the saved change an addition belongs to."""
        picked: List[StageChange] = []

        def claim(p: Dict[str, Any]) -> Dict[str, Any]:
            plan = plan_from_dict(p["plan"])
            started = set(p.get("started") or [])
            picked.clear()
            picked.extend(c for c in plan.changes
                          if (not pipe_id or p["card_boards"].get(str(c.card_id), "") == str(pipe_id))
                          and (card_ids is None or str(c.card_id) in card_ids)
                          and change_key(c) not in started)
            p["started"] = sorted(started | {change_key(c) for c in picked})
            return p

        payload = self.store.update_plan(token, claim)
        if payload is None:
            raise KeyError("This scan has expired. Find their jobs again.")
        if not picked:
            return None
        plan = plan_from_dict(payload["plan"])
        boards = {str(c.card_id): payload["card_boards"].get(str(c.card_id), "") for c in picked}
        return self._enqueue({
            "changes": [_change_to_dict(c) for c in picked],
            "pipe_id": str(pipe_id or ""), "kind": plan.kind,
            "board": payload["board_names"].get(str(pipe_id), "") if pipe_id else "",
            "boards": boards, "board_names": {b: payload["board_names"].get(b, "") for b in set(boards.values())},
            "old_email": plan.old_email, "new_email": plan.new_email,
            "old_label": payload["old_label"], "new_label": payload["new_label"],
            "meta": dict(meta or {}),
        }, operator_email=operator_email, plan_token=token, client_ref=client_ref)

    def _enqueue(self, params: Dict[str, Any], *, operator_email: str, plan_token: str = "",
                 retry_of: str = "", client_ref: str = "") -> str:
        where = params["board"] or "Ziflow"
        return self.store.enqueue(
            JOB_KIND, params, operator_email=operator_email, total=len(params["changes"]),
            label=f"Ziflow reviews, {where}" if params["board"] else "Ziflow reviews",
            plan_token=plan_token, retry_of=retry_of, client_ref=client_ref)

    def retry_failed(self, run_id: str, *, operator_email: str,
                     meta: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """A new run with just the stages that failed in ``run_id``."""
        job = self.store.get(run_id)
        if job is None or job["kind"] != JOB_KIND:
            raise KeyError("That run is no longer available.")
        if job["status"] in (JOB_QUEUED, JOB_RUNNING):
            raise ValueError("That run is still going.")
        failed = {i["key"] for i in self.store.items(run_id) if i["result"] == RESULT_FAILED}
        params = dict(job["params"])
        params["changes"] = [c for c in params.get("changes") or [] if change_key(change_from_dict(c)) in failed]
        if meta is not None:
            params["meta"] = dict(meta)
        if not params["changes"]:
            return None
        return self._enqueue(params, operator_email=operator_email, plan_token=job["plan_token"], retry_of=run_id)

    def run_status(self, run_id: str) -> Optional[Dict[str, Any]]:
        job = self.store.get(run_id)
        if job is None or job["kind"] != JOB_KIND:
            return None
        p = job["params"]
        items = self.store.items(run_id)
        counts = dict(_EMPTY_COUNTS)
        for i in items:
            counts[i["result"]] = counts.get(i["result"], 0) + 1
        going = job["status"] in (JOB_QUEUED, JOB_RUNNING)
        out = {
            "id": run_id, "pipe_id": p.get("pipe_id", ""), "kind": p.get("kind", "swap"), "board": p.get("board", ""),
            "operator_email": job["operator_email"], "old_email": p.get("old_email", ""), "new_email": p.get("new_email", ""),
            "old_label": p.get("old_label", ""), "new_label": p.get("new_label", ""),
            "status": "running" if going else "done", "waiting": job["status"] == JOB_QUEUED,
            "started_at": job["started_at"] or job["created_at"], "finished_at": job["finished_at"],
            "retry_of": job["retry_of"], "total": job["total"], "items": items, "counts": counts, "finished": len(items),
        }
        if job["status"] == JOB_CANCELLED:
            out["cancelled"] = True
        if (job["result"] or {}).get("error"):
            out["error"] = job["result"]["error"]
        return out

    def run_job(self, job: Dict[str, Any], ctl: JobControl, *, client_factory: Callable[[], Any],
                on_item: Callable[[Dict[str, Any], StageChange, Dict[str, str]], None] = lambda run, change, res: None,
                pause: float = 1.0) -> Dict[str, Any]:
        """The worker's side of a run (resumes if some stages are done)."""
        p = job["params"]
        run = {"id": job["id"], "operator_email": job["operator_email"], **p}
        todo = [c for c in (change_from_dict(c) for c in p["changes"]) if change_key(c) not in ctl.done]
        start_error = ""
        client = None
        try:
            client = client_factory()
        except Exception as exc:  # noqa: BLE001
            start_error = f"Could not connect to Ziflow: {exc}"
        for i, change in enumerate(todo):
            if ctl.cancelled():
                break
            if client is None:
                res = {"result": RESULT_FAILED, "detail": start_error}
            else:
                try:
                    res = apply_stage_change(client, change, p["old_email"], p["new_email"])
                except ZiflowError as exc:
                    res = {"result": RESULT_FAILED, "detail": str(exc)}
                except Exception as exc:  # noqa: BLE001 - one stage must not stop the run
                    log.exception("ziflow stage change failed")
                    res = {"result": RESULT_FAILED, "detail": f"Unexpected error: {exc}"}
            try:
                on_item(run, change, res)
            except Exception:  # noqa: BLE001 - recording must not stop the run
                log.exception("recording a ziflow stage failed")
            ctl.add_item(change_key(change), res["result"], {
                "proof": change.proof_name, "stage": change.stage_name, "card_id": change.card_id, **res})
            if res["result"] == RESULT_DONE and pause and i < len(todo) - 1:
                time.sleep(pause)
        counts = dict(_EMPTY_COUNTS)
        for item in ctl.done.values():
            counts[item["result"]] = counts.get(item["result"], 0) + 1
        return {"counts": counts}


def _change_to_dict(c: StageChange) -> Dict[str, Any]:
    return asdict(c)
