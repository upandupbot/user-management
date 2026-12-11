"""Planning the Ziflow side of a swap: every rule from the build plan, and
safe re-application."""
import json

import pytest

from swap_assignee.ziflow_client import ZiflowError
from swap_assignee import ziflow_plan as zp

OLD, NEW, BOT = "kate@dydx.digital", "moon@dydx.digital", "upandupbot@dydx.digital"


def member(mid, email, decided="in_progress", decision=True, **kw):
    return {"id": mid, "email": email, "decision": decision, "comment": True, "manage": False,
            "notification": "decisions", "decision_status": decided, **kw}


def stage(sid, status="in_progress", members=None, primary=OLD, primary_id=None):
    fsc = {"type": "primary_decision_maker", "reviewer_email": primary}
    if primary_id:
        fsc["reviewer_id"] = primary_id
    return {"id": sid, "name": f"Stage {sid}", "status": {"status": status},
            "final_status_calculation": fsc,
            "members": members if members is not None else [member(f"bot-{sid}", BOT), member(f"old-{sid}", OLD)]}


def proof(pid, stages, status="in_progress", card="1001", locked=False, archived=False):
    return {"id": pid, "name": f"dydxtest {pid}", "status": status, "locked": locked, "archived": archived,
            "pass_through_value": json.dumps({"card_id": card}) if card else None, "stages": stages}


def plan(proofs, **kw):
    return zp.plan_reviewer_swap(proofs, OLD, NEW, **kw)


# ---------- the swap body ----------

def test_body_keeps_others_drops_old_adds_new_with_same_rights_and_hands_over_primary():
    st = stage("s1", members=[member("b", BOT), member("o", OLD, manage=True), member("x", "simphiwe@dydx.digital")])
    body = zp.stage_swap_body(st, OLD, NEW)
    assert body["id"] == "s1"
    assert body["members"][:2] == [{"id": "b"}, {"id": "x"}]
    assert body["members"][2] == {"email": NEW, "comment": True, "decision": True, "manage": True}
    assert "notification" not in body["members"][2]  # the new person's own setting stands
    assert body["final_status_calculation"] == {"type": "primary_decision_maker", "reviewer_email": NEW}


def test_body_leaves_primary_alone_when_someone_else_is_primary():
    st = stage("s1", primary="simphiwe@dydx.digital",
               members=[member("b", BOT), member("o", OLD), member("x", "simphiwe@dydx.digital")])
    assert "final_status_calculation" not in zp.stage_swap_body(st, OLD, NEW)


def test_body_when_new_person_is_already_on_the_stage():
    st = stage("s1", members=[member("b", BOT), member("o", OLD), member("n", NEW)])
    body = zp.stage_swap_body(st, OLD, NEW)
    assert body["members"] == [{"id": "b"}, {"id": "n"}]  # not added twice
    # Ziflow refuses reviewer_id here (422 "reviewer email or id is missing"), so it's the email.
    assert body["final_status_calculation"] == {"type": "primary_decision_maker", "reviewer_email": NEW}


def test_body_refuses_primary_handover_to_someone_without_decision_rights():
    st = stage("s1", members=[member("b", BOT), member("o", OLD), member("n", NEW, decision=False)])
    with pytest.raises(ValueError):
        zp.stage_swap_body(st, OLD, NEW)


def test_primary_matched_by_member_id_too():
    st = stage("s1", primary="", primary_id="old-s1")
    assert "final_status_calculation" in zp.stage_swap_body(st, OLD, NEW)
    other = stage("s2", primary="", primary_id="someone-else")
    assert "final_status_calculation" not in zp.stage_swap_body(other, OLD, NEW)


# ---------- the rules ----------

def test_plans_open_stages_and_skips_the_rest_with_reasons():
    proofs = [
        proof("live", [stage("a"), stage("b", status="not_started"), stage("c", status="completed"),
                       stage("d", members=[member("b", BOT), member("o", OLD, decided="approved")])]),
        proof("done", [stage("e")], status="completed"),
        proof("lock", [stage("f")], locked=True),
        proof("arch", [stage("g")], archived=True),
        proof("nojob", [stage("h")], card=None),
        proof("other", [stage("i", members=[member("b", BOT), member("z", "someone@x.com")])]),
    ]
    p = plan(proofs)
    assert [(c.proof_id, c.stage_id, c.stage_status) for c in p.changes] == [
        ("live", "a", "in_progress"), ("live", "b", "not_started")]
    reasons = {(s.proof_id, s.stage_name or None): s.reason for s in p.skipped}
    assert reasons == {
        ("live", "Stage c"): zp.SKIP_STAGE_FINISHED,
        ("live", "Stage d"): zp.SKIP_DECIDED,
        ("done", None): zp.SKIP_PROOF_FINISHED,
        ("lock", None): zp.SKIP_PROOF_LOCKED,
        ("arch", None): zp.SKIP_PROOF_FINISHED,
        ("nojob", None): zp.SKIP_NO_JOB,
    }  # "other" isn't theirs, so it isn't listed at all
    s = p.summary()
    assert s["stages_to_change"] == 2 and s["proofs_to_change"] == 1 and s["in_progress"] == 1
    assert s["primary_handovers"] == 2 and s["skipped"] == 6


def test_only_ticked_boards():
    proofs = [proof("p1", [stage("a")], card="1001"), proof("p2", [stage("b")], card="2002"),
              proof("p3", [stage("c")], card="3003")]
    p = plan(proofs, card_boards={"1001": "305709782", "2002": "305787071"}, ticked_boards={"305709782"})
    assert [c.proof_id for c in p.changes] == ["p1"]
    assert {s.proof_id: s.reason for s in p.skipped} == {"p2": zp.SKIP_BOARD, "p3": zp.SKIP_BOARD}


def test_new_person_without_decision_rights_is_skipped_not_guessed():
    st = stage("a", members=[member("b", BOT), member("o", OLD), member("n", NEW, decision=False)])
    p = plan([proof("p", [st])])
    assert p.changes == [] and p.skipped[0].reason == zp.SKIP_NEW_CANT_DECIDE


@pytest.mark.parametrize("old,new", [(BOT, NEW), (OLD, BOT), (OLD, OLD), ("", NEW)])
def test_refuses_the_bot_or_nonsense_pairs(old, new):
    with pytest.raises(ValueError):
        zp.plan_reviewer_swap([], old, new)


# ---------- board lookup ----------

class FakePipefy:
    def __init__(self, boards):
        self.boards, self.queries = boards, []

    def execute(self, q, variables=None):
        assert q.startswith("query")
        self.queries.append(q)
        out = {}
        for i in range(30):
            key = f'c{i}: card(id: "'
            if key in q:
                cid = q.split(key, 1)[1].split('"', 1)[0]
                if cid in self.boards:
                    out[f"c{i}"] = {"id": cid, "pipe": {"id": self.boards[cid]}}
        return out


class DenyingPipefy(FakePipefy):
    """Refuses any query that touches a card we can't read, like Pipefy."""

    def __init__(self, boards, denied):
        super().__init__(boards)
        self.denied = denied

    def execute(self, q, variables=None):
        if any(f'"{d}"' in q for d in self.denied):
            self.queries.append(q)
            raise RuntimeError("Permission denied")
        return super().execute(q, variables)


def test_unreadable_cards_fall_back_one_by_one_and_are_reported():
    fake = DenyingPipefy({"1001": "305709782", "1002": "305787071"}, denied={"1003"})
    unreadable = set()
    got = zp.fetch_card_boards(fake, ["1001", "1002", "1003"], unreadable=unreadable)
    assert got == {"1001": "305709782", "1002": "305787071"} and unreadable == {"1003"}
    p = zp.plan_reviewer_swap([proof("p", [stage("a")], card="1003")], OLD, NEW, card_boards=got,
                              ticked_boards={"305709782"}, unreadable_cards=unreadable)
    assert p.changes == [] and p.skipped[0].reason == zp.SKIP_NO_ACCESS


def test_fetch_card_boards_batches_and_skips_unknown():
    fake = FakePipefy({str(1000 + i): "305709782" for i in range(30)})
    got = zp.fetch_card_boards(fake, [str(1000 + i) for i in range(30)] + ["9999", "", "abc"])
    assert len(got) == 30 and set(got.values()) == {"305709782"}
    assert len(fake.queries) == 2  # 31 numeric ids in batches of 25


# ---------- applying: re-read, re-check, then one PUT ----------

class FakeZiflow:
    def __init__(self, proof_):
        self.proof, self.puts = proof_, []

    def get_proof(self, pid):
        return json.loads(json.dumps(self.proof))

    def update_stage(self, pid, sid, body):
        self.puts.append((pid, sid, body))
        st = next(s for s in self.proof["stages"] if s["id"] == sid)
        st["members"] = [m for m in st["members"] if any(b.get("id") == m["id"] for b in body["members"])]
        st["members"] += [dict(b, id=f"new-{sid}", decision_status="in_progress") for b in body["members"] if "email" in b]
        return {"id": sid}


def test_apply_once_then_rerun_reports_already_done():
    pr = proof("p", [stage("a")])
    change = plan([pr]).changes[0]
    zf = FakeZiflow(pr)
    assert zp.apply_stage_change(zf, change, OLD, NEW)["result"] == zp.RESULT_DONE
    assert zp.apply_stage_change(zf, change, OLD, NEW) == {"result": zp.RESULT_ALREADY, "detail": "Already swapped"}
    assert len(zf.puts) == 1


@pytest.mark.parametrize("mutate,detail", [
    (lambda p: p.update(locked=True), zp.SKIP_PROOF_LOCKED),
    (lambda p: p.update(status="completed"), zp.SKIP_PROOF_FINISHED),
    (lambda p: p["stages"][0].update(status={"status": "completed"}), zp.SKIP_STAGE_FINISHED),
    (lambda p: p["stages"][0]["members"][1].update(decision_status="changes_required"), zp.SKIP_DECIDED),
    (lambda p: p["stages"].clear(), "Stage no longer exists"),
])
def test_apply_rechecks_and_skips_if_things_changed_since_the_scan(mutate, detail):
    pr = proof("p", [stage("a")])
    change = plan([pr]).changes[0]
    mutate(pr)
    zf = FakeZiflow(pr)
    assert zp.apply_stage_change(zf, change, OLD, NEW) == {"result": zp.RESULT_SKIPPED, "detail": detail}
    assert zf.puts == []


def test_apply_lets_ziflow_errors_through_for_the_caller():
    pr = proof("p", [stage("a")])
    change = plan([pr]).changes[0]

    class Refusing(FakeZiflow):
        def update_stage(self, *a):
            raise ZiflowError("HTTP 422 nope", status=422)

    with pytest.raises(ZiflowError):
        zp.apply_stage_change(Refusing(pr), change, OLD, NEW)
