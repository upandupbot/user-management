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

``plan_reviewer_add()`` does the same for the add modes (Add co-assignee
and Add to a client's cards): the new person joins the open stages of the
person they're added next to, with the same rights. Primary decision maker
never changes, and a stage they're already on is left as is.

``plan_reviewer_remove()`` undoes a saved addition: it takes the person off
exactly the stages this tool added them to. A finished stage, one they've
already decided on, or one where they've become primary is left alone.

``apply_stage_change()`` reads the proof again just before writing and
re-plans that one stage, so running a change twice never makes it twice:
a stage that's already changed is reported as done.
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
SKIP_ALREADY_ON = "Already a reviewer on this stage"
SKIP_IS_PRIMARY = "They're primary decision maker on this stage"

# What a change does to a stage.
KIND_SWAP = "swap"      # replace: old person out, new person in
KIND_ADD = "add"        # add modes: new person joins next to someone
KIND_REMOVE = "remove"  # undo of a saved addition: person comes off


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
    kind: str = KIND_SWAP
    # KIND_ADD: whose rights the new person copies on this stage.
    anchor_email: str = ""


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
    kind: str = KIND_SWAP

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
            # Already on the stage: Ziflow wants the email here, not their id.
            body["final_status_calculation"] = {"type": "primary_decision_maker", "reviewer_email": new_email}
        else:
            raise ValueError(SKIP_NEW_CANT_DECIDE)
    return body


def _keep_primary(stage: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The stage's primary decision maker, stated again so a members
    update can't drop it. None if the stage has no primary. Ziflow wants
    the reviewer's email here (it refuses an id with a 422)."""
    pr = primary_of(stage)
    if pr["type"] != "primary_decision_maker":
        return None
    email = pr["email"] or next((member_email(m) for m in stage.get("members") or []
                                 if pr["id"] and str(m.get("id")) == pr["id"]), "")
    return {"type": "primary_decision_maker", "reviewer_email": email} if email else None


def _is_primary(stage: Dict[str, Any], member: Dict[str, Any], email: str) -> bool:
    pr = primary_of(stage)
    return pr["type"] == "primary_decision_maker" and (
        pr["email"] == email or bool(pr["id"] and pr["id"] == str(member.get("id"))))


def stage_add_body(stage: Dict[str, Any], anchor_email: str, new_email: str) -> Optional[Dict[str, Any]]:
    """The PUT body that adds ``new_email`` to this stage with the same
    rights as ``anchor_email``, or None if there's nothing to do (the
    anchor isn't on it, or the new person already is). Primary stays."""
    anchor_email, new_email = _norm(anchor_email), _norm(new_email)
    anchor = find_member(stage, anchor_email)
    if anchor is None or find_member(stage, new_email) is not None:
        return None
    members: List[Dict[str, Any]] = [{"id": m["id"]} for m in stage.get("members") or []]
    added = {"email": new_email}
    for right in RIGHTS:
        if right in anchor and anchor[right] is not None:
            added[right] = anchor[right]
    added.setdefault("decision", True)
    members.append(added)
    body: Dict[str, Any] = {"id": stage["id"], "members": members}
    keep = _keep_primary(stage)
    if keep:
        body["final_status_calculation"] = keep
    return body


def stage_remove_body(stage: Dict[str, Any], email: str) -> Optional[Dict[str, Any]]:
    """The PUT body that takes ``email`` off this stage, or None if they're
    not on it. Raises ValueError if they're its primary decision maker."""
    email = _norm(email)
    who = find_member(stage, email)
    if who is None:
        return None
    if _is_primary(stage, who, email):
        raise ValueError(SKIP_IS_PRIMARY)
    body: Dict[str, Any] = {"id": stage["id"], "members": [
        {"id": m["id"]} for m in stage.get("members") or [] if member_email(m) != email]}
    keep = _keep_primary(stage)
    if keep:
        body["final_status_calculation"] = keep
    return body


def plan_to_dict(plan: ZiflowPlan) -> Dict[str, Any]:
    """A plan as plain JSON, to keep it in the database (``plan_from_dict``)."""
    from dataclasses import asdict

    return asdict(plan)


def change_from_dict(d: Dict[str, Any]) -> StageChange:
    names = {f for f in StageChange.__dataclass_fields__}
    return StageChange(**{k: v for k, v in d.items() if k in names})


def plan_from_dict(d: Dict[str, Any]) -> ZiflowPlan:
    skip_names = {f for f in Skip.__dataclass_fields__}
    return ZiflowPlan(
        old_email=d.get("old_email") or "", new_email=d.get("new_email") or "",
        changes=[change_from_dict(c) for c in d.get("changes") or []],
        skipped=[Skip(**{k: v for k, v in s.items() if k in skip_names}) for s in d.get("skipped") or []],
        kind=d.get("kind") or KIND_SWAP,
    )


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


def plan_reviewer_add(
    proofs_by_anchor: Dict[str, Iterable[Dict[str, Any]]],
    new_email: str,
    *,
    card_anchors: Optional[Dict[str, Set[str]]] = None,
    card_boards: Optional[Dict[str, str]] = None,
    ticked_boards: Optional[Set[str]] = None,
    unreadable_cards: Optional[Set[str]] = None,
) -> ZiflowPlan:
    """Plan adding ``new_email`` to the open stages of the people they're
    added next to. ``proofs_by_anchor`` maps each of those people's email to
    the proofs they review.

    Add co-assignee: one anchor, every proof of theirs on a ticked board.
    Add to a client's cards: ``card_anchors`` maps each matched job card to
    the people in the chosen role on it; only those cards' proofs count,
    and only stages that card's people are on."""
    new_email = _norm(new_email)
    if not new_email:
        raise ValueError("Need the person to add")
    if new_email == BOT_EMAIL:
        raise ValueError("The bot account can't be added")
    by_anchor: Dict[str, List[Dict[str, Any]]] = {}
    for a, proofs in proofs_by_anchor.items():
        if _norm(a) and _norm(a) not in (BOT_EMAIL, new_email):
            by_anchor.setdefault(_norm(a), []).extend(proofs or [])
    anchors = sorted(by_anchor)
    plan = ZiflowPlan(anchors[0] if len(anchors) == 1 and card_anchors is None else "", new_email, kind=KIND_ADD)
    card_boards = {str(k): str(v) for k, v in (card_boards or {}).items()}
    ticked = {str(b) for b in ticked_boards} if ticked_boards is not None else None
    unreadable = {str(c) for c in unreadable_cards or ()}
    wanted = None if card_anchors is None else {
        str(k): {_norm(e) for e in v} for k, v in card_anchors.items()}
    planned: Set[tuple] = set()
    skipped_seen: Set[tuple] = set()

    for anchor in anchors:
        for proof in by_anchor[anchor]:
            pid, name = str(proof.get("id") or ""), str(proof.get("name") or "")
            card = proof_card_id(proof)

            def skip(reason, stage_name=""):
                key = (pid, stage_name, reason)
                if key not in skipped_seen:
                    skipped_seen.add(key)
                    plan.skipped.append(Skip(pid, name, card, reason, stage_name))

            stages = [s for s in proof.get("stages") or [] if find_member(s, anchor)]
            if not stages:
                continue
            if wanted is not None and anchor not in wanted.get(card, ()):
                continue  # not one of the matched jobs, or not this job's person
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
                sid, sname, sstatus = str(stage["id"]), str(stage.get("name") or ""), status_of(stage)
                if (pid, sid) in planned:
                    continue
                if sstatus not in OPEN_STAGE:
                    skip(SKIP_STAGE_FINISHED, sname); continue
                if find_member(stage, new_email) is not None:
                    skip(SKIP_ALREADY_ON, sname); continue
                body = stage_add_body(stage, anchor, new_email)
                if body is None:
                    continue
                planned.add((pid, sid))
                plan.changes.append(StageChange(
                    proof_id=pid, proof_name=name, card_id=card, stage_id=sid,
                    stage_name=sname, stage_status=sstatus, was_primary=False,
                    new_already_on_stage=False, body=body, kind=KIND_ADD, anchor_email=anchor,
                ))
    return plan


def plan_reviewer_remove(stages: Iterable[Dict[str, Any]], email: str) -> ZiflowPlan:
    """Undo a saved addition: take ``email`` off the stages listed, each
    {proof_id, stage_id, proof_name, stage_name, card_id}. Nothing is read
    here; each stage is checked just before it changes."""
    email = _norm(email)
    if not email or email == BOT_EMAIL:
        raise ValueError("Need the person to take off")
    plan = ZiflowPlan(email, "", kind=KIND_REMOVE)
    seen: Set[tuple] = set()
    for s in stages:
        pid, sid = str(s.get("proof_id") or ""), str(s.get("stage_id") or "")
        if not pid or not sid or (pid, sid) in seen:
            continue
        seen.add((pid, sid))
        plan.changes.append(StageChange(
            proof_id=pid, proof_name=str(s.get("proof_name") or ""), card_id=str(s.get("card_id") or ""),
            stage_id=sid, stage_name=str(s.get("stage_name") or ""), stage_status="",
            was_primary=False, new_already_on_stage=False, body={}, kind=KIND_REMOVE,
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
    if change.kind == KIND_ADD:
        return _apply_add(ziflow_client, change, stage, change.anchor_email or old_email, new_email)
    if change.kind == KIND_REMOVE:
        return _apply_remove(ziflow_client, change, stage, old_email)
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


def _apply_add(ziflow_client: Any, change: StageChange, stage: Dict[str, Any],
               anchor_email: str, new_email: str) -> Dict[str, str]:
    if find_member(stage, new_email) is not None:
        return {"result": RESULT_ALREADY, "detail": "Already on this stage"}
    if find_member(stage, anchor_email) is None:
        return {"result": RESULT_SKIPPED, "detail": "The person they were added next to is no longer on this stage"}
    body = stage_add_body(stage, anchor_email, new_email)
    ziflow_client.update_stage(change.proof_id, change.stage_id, body)
    return {"result": RESULT_DONE, "detail": "Added"}


def _apply_remove(ziflow_client: Any, change: StageChange, stage: Dict[str, Any], email: str) -> Dict[str, str]:
    who = find_member(stage, email)
    if who is None:
        return {"result": RESULT_ALREADY, "detail": "Already off this stage"}
    if str(who.get("decision_status") or "").strip().lower() not in UNDECIDED:
        return {"result": RESULT_SKIPPED, "detail": SKIP_DECIDED}
    try:
        body = stage_remove_body(stage, email)
    except ValueError as exc:
        return {"result": RESULT_SKIPPED, "detail": str(exc)}
    ziflow_client.update_stage(change.proof_id, change.stage_id, body)
    return {"result": RESULT_DONE, "detail": "Removed"}
