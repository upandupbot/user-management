"""Work out which Ziflow stages a swap changes, and apply one safely.

``plan_reviewer_swap()`` takes the proofs from
``ZiflowClient.search_reviewer_proofs(old_email)`` and returns the stage
swaps to make, plus every proof or stage it leaves alone and why. It makes
no calls, so the scan can show exactly what will change before Apply.

The rules (agreed in the build plan, checked live on 9 Dec 2026):

- Only open proofs: a proof that is completed, approved, locked or archived
  is left alone. Ziflow doesn't refuse changes to a locked proof, so this
  check is ours.
- Only proofs whose job card is on a ticked board (from the proof's
  pass-through card id). A proof with no job card is listed, not changed.
- Only stages that are in progress or not started yet. A finished stage is
  left alone.
- A stage where the person has already made their decision is left alone,
  so their decision stands.
- The new person gets the same rights as the old one on that stage. If the
  old person was the primary decision maker, the new person becomes it.
- The bot account is never added, removed or made primary.

``apply_stage_change()`` reads the proof again just before writing and
re-plans that one stage, so running a swap twice never makes a change
twice: a stage that's already swapped is reported as done.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from .ziflow_client import find_member, member_email, primary_of, proof_card_id, status_of

BOT_EMAIL = "upandupbot@dydx.digital"

OPEN_PROOF = {"in_progress", "not_started"}
OPEN_STAGE = {"in_progress", "not_started"}
# A member's decision_status while they haven't decided yet.
UNDECIDED = {"", "in_progress", "not_started", "none", "pending"}
# Rights copied from the old member to the new one. Not "notification":
# Ziflow keeps one notification setting per person across all their
# stages, so copying it would change the new person's own preference.
RIGHTS = ("comment", "decision", "manage", "share")

# Skip reasons, worded for people (they show in the scan and History).
SKIP_PROOF_FINISHED = "Proof is finished"
SKIP_PROOF_LOCKED = "Proof is locked"
SKIP_NO_JOB = "Proof isn't linked to a job"
SKIP_BOARD = "Job is on a board that wasn't ticked"
SKIP_NO_ACCESS = "Job card can't be read in Pipefy"
SKIP_STAGE_FINISHED = "Stage is finished"
SKIP_DECIDED = "They've already made their decision on this stage"
SKIP_NEW_CANT_DECIDE = "New person is on this stage without decision rights"


@dataclass
class StageChange:
    proof_id: str
    proof_name: str
    card_id: str
    stage_id: str
    stage_name: str
    stage_status: str
    was_primary: bool
    new_already_on_stage: bool
    body: Dict[str, Any]


@dataclass
class Skip:
    proof_id: str
    proof_name: str
    card_id: str
    reason: str
    stage_name: str = ""


@dataclass
class ZiflowPlan:
    old_email: str
    new_email: str
    changes: List[StageChange] = field(default_factory=list)
    skipped: List[Skip] = field(default_factory=list)

    @property
    def proof_ids(self) -> List[str]:
        return sorted({c.proof_id for c in self.changes})

    def summary(self) -> Dict[str, Any]:
        reasons: Dict[str, int] = {}
        for s in self.skipped:
            reasons[s.reason] = reasons.get(s.reason, 0) + 1
        return {
            "stages_to_change": len(self.changes),
            "proofs_to_change": len(self.proof_ids),
            "in_progress": sum(1 for c in self.changes if c.stage_status == "in_progress"),
            "primary_handovers": sum(1 for c in self.changes if c.was_primary),
            "skipped": len(self.skipped),
            "skipped_by_reason": reasons,
        }


def _norm(email: str) -> str:
    return (email or "").strip().lower()


def stage_swap_body(stage: Dict[str, Any], old_email: str, new_email: str) -> Optional[Dict[str, Any]]:
    """The one-call PUT body that swaps old for new on this stage, or None
    if there is nothing to do (old person not on it). Raises ValueError if
    the new person is already there without decision rights but has to
    take over as primary."""
    old_email, new_email = _norm(old_email), _norm(new_email)
    old = find_member(stage, old_email)
    if old is None:
        return None
    new = find_member(stage, new_email)
    members: List[Dict[str, Any]] = [{"id": m["id"]} for m in stage.get("members") or []
                                     if member_email(m) != old_email]
    if new is None:
        added = {"email": new_email}
        for right in RIGHTS:
            if right in old and old[right] is not None:
                added[right] = old[right]
        added.setdefault("decision", True)
        members.append(added)
    body: Dict[str, Any] = {"id": stage["id"], "members": members}
    pr = primary_of(stage)
    was_primary = pr["type"] == "primary_decision_maker" and (
        pr["email"] == old_email or (pr["id"] and pr["id"] == str(old.get("id"))))
    if was_primary:
        if new is None:
            body["final_status_calculation"] = {"type": "primary_decision_maker", "reviewer_email": new_email}
        elif new.get("decision"):
            # Already on the stage: point at their own entry here, not by email.
            body["final_status_calculation"] = {"type": "primary_decision_maker", "reviewer_id": new["id"]}
        else:
            raise ValueError(SKIP_NEW_CANT_DECIDE)
    return body


def plan_reviewer_swap(
    proofs: Iterable[Dict[str, Any]],
    old_email: str,
    new_email: str,
    *,
    card_boards: Optional[Dict[str, str]] = None,
    ticked_boards: Optional[Set[str]] = None,
    unreadable_cards: Optional[Set[str]] = None,
) -> ZiflowPlan:
    """Plan the swap across ``proofs``. ``card_boards`` maps job card id ->
    board (pipe) id; with ``ticked_boards`` set, only proofs whose job is on
    a ticked board are changed."""
    old_email, new_email = _norm(old_email), _norm(new_email)
    if BOT_EMAIL in (old_email, new_email):
        raise ValueError("The bot account can't be swapped in or out")
    if not old_email or not new_email or old_email == new_email:
        raise ValueError("Need two different people")
    plan = ZiflowPlan(old_email, new_email)
    card_boards = {str(k): str(v) for k, v in (card_boards or {}).items()}
    ticked = {str(b) for b in ticked_boards} if ticked_boards is not None else None
    unreadable = {str(c) for c in unreadable_cards or ()}

    for proof in proofs:
        pid, name = str(proof.get("id") or ""), str(proof.get("name") or "")
        card = proof_card_id(proof)

        def skip(reason, stage_name=""):
            plan.skipped.append(Skip(pid, name, card, reason, stage_name))

        stages = [s for s in proof.get("stages") or [] if find_member(s, old_email)]
        if not stages:
            continue  # not actually on it
        if proof.get("locked"):
            skip(SKIP_PROOF_LOCKED); continue
        if proof.get("archived") or status_of(proof) not in OPEN_PROOF:
            skip(SKIP_PROOF_FINISHED); continue
        if not card:
            skip(SKIP_NO_JOB); continue
        if card in unreadable:
            skip(SKIP_NO_ACCESS); continue
        if ticked is not None and card_boards.get(card) not in ticked:
            skip(SKIP_BOARD); continue
        for stage in stages:
            sname, sstatus = str(stage.get("name") or ""), status_of(stage)
            if sstatus not in OPEN_STAGE:
                skip(SKIP_STAGE_FINISHED, sname); continue
            old = find_member(stage, old_email)
            if str(old.get("decision_status") or "").strip().lower() not in UNDECIDED:
                skip(SKIP_DECIDED, sname); continue
            try:
                body = stage_swap_body(stage, old_email, new_email)
            except ValueError as exc:
                skip(str(exc), sname); continue
            plan.changes.append(StageChange(
                proof_id=pid, proof_name=name, card_id=card, stage_id=str(stage["id"]),
                stage_name=sname, stage_status=sstatus,
                was_primary="final_status_calculation" in body,
                new_already_on_stage=find_member(stage, new_email) is not None,
                body=body,
            ))
    return plan


# ---------- boards of the proofs' job cards (Pipefy, read-only) ----------

def _card_boards_query(pipefy_client: Any, chunk: Sequence[str]) -> Dict[str, str]:
    parts = [f'c{i}: card(id: "{cid}") {{ id pipe {{ id }} }}' for i, cid in enumerate(chunk)]
    data = pipefy_client.execute("query { " + " ".join(parts) + " }") or {}
    out = {}
    for i, cid in enumerate(chunk):
        pid = (((data.get(f"c{i}") or {}).get("pipe")) or {}).get("id")
        if pid:
            out[cid] = str(pid)
    return out


def fetch_card_boards(
    pipefy_client: Any,
    card_ids: Sequence[str],
    *,
    batch_size: int = 25,
    unreadable: Optional[Set[str]] = None,
) -> Dict[str, str]:
    """{card id: board (pipe) id} for the proofs' job cards. Read-only: one
    aliased Pipefy query per ``batch_size`` cards.

    Pipefy refuses a whole batch if any card in it can't be read with our
    token ("Permission denied", e.g. a board we have no access to). Then
    that batch is looked up one card at a time, and cards that still can't
    be read are added to ``unreadable`` (if given) and left out."""
    ids = sorted({str(c) for c in card_ids if str(c).isdigit()})
    out: Dict[str, str] = {}
    for start in range(0, len(ids), batch_size):
        chunk = ids[start:start + batch_size]
        try:
            out.update(_card_boards_query(pipefy_client, chunk))
            continue
        except Exception:  # noqa: BLE001 - one unreadable card spoils the batch
            pass
        for cid in chunk:
            try:
                out.update(_card_boards_query(pipefy_client, [cid]))
            except Exception:  # noqa: BLE001 - this card can't be read
                if unreadable is not None:
                    unreadable.add(cid)
    return out


# ---------- applying one change ----------

RESULT_DONE = "done"
RESULT_ALREADY = "already done"
RESULT_SKIPPED = "skipped"


def apply_stage_change(ziflow_client: Any, change: StageChange, old_email: str, new_email: str) -> Dict[str, str]:
    """Read the proof again, re-check the rules for this stage, then make
    the one-call swap. Returns {"result", "detail"}. Ziflow errors (e.g. a
    422) are raised as ZiflowError for the caller to record."""
    proof = ziflow_client.get_proof(change.proof_id)
    if proof.get("locked"):
        return {"result": RESULT_SKIPPED, "detail": SKIP_PROOF_LOCKED}
    if proof.get("archived") or status_of(proof) not in OPEN_PROOF:
        return {"result": RESULT_SKIPPED, "detail": SKIP_PROOF_FINISHED}
    stage = next((s for s in proof.get("stages") or [] if str(s.get("id")) == change.stage_id), None)
    if stage is None:
        return {"result": RESULT_SKIPPED, "detail": "Stage no longer exists"}
    if status_of(stage) not in OPEN_STAGE:
        return {"result": RESULT_SKIPPED, "detail": SKIP_STAGE_FINISHED}
    old = find_member(stage, old_email)
    if old is None:
        if find_member(stage, new_email) is not None:
            return {"result": RESULT_ALREADY, "detail": "Already swapped"}
        return {"result": RESULT_SKIPPED, "detail": "Old person is no longer on this stage"}
    if str(old.get("decision_status") or "").strip().lower() not in UNDECIDED:
        return {"result": RESULT_SKIPPED, "detail": SKIP_DECIDED}
    try:
        body = stage_swap_body(stage, old_email, new_email)
    except ValueError as exc:
        return {"result": RESULT_SKIPPED, "detail": str(exc)}
    ziflow_client.update_stage(change.proof_id, change.stage_id, body)
    return {"result": RESULT_DONE, "detail": "Swapped" + (" and made primary" if "final_status_calculation" in body else "")}
