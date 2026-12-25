"""Ziflow for the add modes: Add co-assignee and Add to a client's cards add
the person to the Ziflow stages of the person they're added next to, and
undoing a saved addition takes them off exactly those stages again."""
import json

import pytest

from swap_assignee import web, ziflow_plan as zp, ziflow_runs
from swap_assignee.cover_store import BATCH_TAB, CARD_TAB
from swap_assignee.history_groups import change_mode, change_sentence, group_changes
from swap_assignee.user_resolver import User

from tests.test_assign_mode import _assign_client, _card as _job_card, _role_field
from tests.test_cover_undo import MemStore
from tests.test_ziflow_plan import BOT, member, proof, stage
from tests.test_ziflow_runs import FakeZiflow, _app, _wait

KATE, ROBYN, JO = "kate@dydx.digital", "robyn@dydx.digital", "jo@dydx.digital"


@pytest.fixture(autouse=True)
def _clean():
    ziflow_runs._reset_for_tests()
    yield
    ziflow_runs._reset_for_tests()


def _stage(sid, who=KATE, status="in_progress", primary=KATE, **kw):
    return stage(sid, status=status, primary=primary,
                 members=[member(f"b-{sid}", BOT), member(f"k-{sid}", who, comment=False, manage=True, **kw)])


# ---------- planning ----------

def test_add_joins_their_open_stages_with_the_same_rights_and_primary_stays():
    proofs = [
        proof("p1", [_stage("a"), _stage("b", status="not_started"), _stage("c", status="approved")], card="1001"),
        proof("p2", [_stage("d")], card="2002"),                      # unticked board
        proof("p3", [_stage("e")], status="completed", card="1001"),  # finished proof
    ]
    proofs[0]["stages"][1]["members"].append(member("r-b", ROBYN))   # already on stage b
    plan = zp.plan_reviewer_add({KATE: proofs}, ROBYN, card_boards={"1001": "1", "2002": "9"}, ticked_boards={"1"})
    assert plan.kind == zp.KIND_ADD and plan.old_email == KATE
    assert [(c.proof_id, c.stage_id) for c in plan.changes] == [("p1", "a")]
    body = plan.changes[0].body
    added = body["members"][-1]
    assert (added["email"], added["comment"], added["manage"], added["decision"]) == (ROBYN, False, True, True)
    assert {"id": "k-a"} in body["members"] and {"id": "b-a"} in body["members"]
    # Kate stays primary decision maker.
    assert body["final_status_calculation"] == {"type": "primary_decision_maker", "reviewer_email": KATE}
    reasons = {(s.proof_id, s.stage_name, s.reason) for s in plan.skipped}
    assert ("p1", "Stage b", zp.SKIP_ALREADY_ON) in reasons
    assert ("p1", "Stage c", zp.SKIP_STAGE_FINISHED) in reasons
    assert ("p2", "", zp.SKIP_BOARD) in reasons and ("p3", "", zp.SKIP_PROOF_FINISHED) in reasons


def test_add_for_client_cards_uses_each_jobs_own_people():
    kate_proofs = [proof("p1", [_stage("a")], card="C1"), proof("p9", [_stage("z")], card="C9")]
    jo_proofs = [proof("p2", [_stage("b", who=JO, primary=JO)], card="C2"),
                 proof("p1", [_stage("a")], card="C1")]  # Jo isn't on C1's stage
    plan = zp.plan_reviewer_add(
        {KATE: kate_proofs, JO: jo_proofs}, ROBYN,
        card_anchors={"C1": {KATE}, "C2": {JO}}, card_boards={"C1": "1", "C2": "1"}, ticked_boards={"1"})
    # p9 is Kate's but not a matched job: left out without a reason.
    assert sorted((c.proof_id, c.anchor_email) for c in plan.changes) == [("p1", KATE), ("p2", JO)]
    assert not plan.skipped and plan.old_email == ""


def test_add_rechecks_before_writing_and_never_repeats():
    fake = FakeZiflow([proof("p1", [_stage("a")], card="1001")])
    plan = zp.plan_reviewer_add({KATE: fake.search_reviewer_proofs(KATE)}, ROBYN,
                                card_boards={"1001": "1"}, ticked_boards={"1"})
    first = zp.apply_stage_change(fake, plan.changes[0], plan.old_email, plan.new_email)
    again = zp.apply_stage_change(fake, plan.changes[0], plan.old_email, plan.new_email)
    assert first["result"] == "done" and again == {"result": "already done", "detail": "Already on this stage"}
    assert fake.puts == [("p1", "a")]


def test_remove_takes_them_off_but_leaves_decided_and_primary_stages():
    p = proof("p1", [_stage("a"), _stage("b"), _stage("c")], card="1001")
    p["stages"][0]["members"].append(member("r-a", ROBYN))
    p["stages"][1]["members"].append(member("r-b", ROBYN, decided="approved"))
    p["stages"][2]["members"].append(member("r-c", ROBYN))
    p["stages"][2]["final_status_calculation"] = {"type": "primary_decision_maker", "reviewer_id": "r-c"}
    fake = FakeZiflow([p])
    plan = zp.plan_reviewer_remove([{"proof_id": "p1", "stage_id": s, "card_id": "1001"} for s in "abc"]
                                   + [{"proof_id": "p1", "stage_id": "a"}], ROBYN)
    assert plan.kind == zp.KIND_REMOVE and len(plan.changes) == 3
    res = [zp.apply_stage_change(fake, c, plan.old_email, plan.new_email)["result"] for c in plan.changes]
    assert res == ["done", "skipped", "skipped"]
    stage_a = fake.proofs["p1"]["stages"][0]
    assert ROBYN not in {m["email"] for m in stage_a["members"]} and KATE in {m["email"] for m in stage_a["members"]}
    assert zp.apply_stage_change(fake, plan.changes[0], ROBYN, "")["detail"] == "Already off this stage"


# ---------- in the app ----------

def _coassign_scan(client):
    resp = client.post("/api/wizard/scan/stream", json={
        "operation": "add", "old_user": KATE, "new_user": ROBYN,
        "pipe_ids": ["1"], "exclude_phases_by_pipe": {"1": []},
    })
    return [json.loads(line) for line in resp.get_data(as_text=True).splitlines()]


def test_coassign_adds_reviews_saves_them_and_undo_takes_them_off(monkeypatch):
    store = MemStore()
    monkeypatch.setattr(web, "build_cover_store", lambda *a, **kw: store)
    fake = FakeZiflow([proof("p1", [_stage("a"), _stage("b", status="not_started")], card="1001")])
    client = _app(monkeypatch, fake)

    events = _coassign_scan(client)
    types = [e["type"] for e in events]
    assert types.index("ziflow_enabled") < types.index("pipe_start")
    zf = next(e for e in events if e["type"] == "ziflow_plan")
    assert zf["kind"] == "add" and zf["summary"]["stages_to_change"] == 2
    assert zf["old"].startswith("Kate") and zf["new"].startswith("Robyn")

    # The Pipefy apply saved the addition for undo; the Ziflow run adds to it.
    store.record({"batch_id": "b1", "name": "Robyn covering Kate", "cover_user_id": "300222",
                  "cover_user_name": "Robyn", "cover_user_email": ROBYN},
                 [{"pipe_id": "1", "pipe_name": "Creative", "card_id": "1001", "title": "Job 1001",
                   "scope": "field:creative_specialist", "field_id": "creative_specialist",
                   "field_label": "Creative Specialist"}])
    start = client.post("/api/ziflow/start", json={
        "token": zf["token"], "pipe_id": "1", "card_ids": ["1001"],
        "operator_email": "op@dydx.digital", "cover_batch": "b1"}).get_json()
    run = _wait(client, start["run_id"])
    assert run["kind"] == "add" and run["counts"]["done"] == 2
    st = fake.proofs["p1"]["stages"]
    assert all(KATE in {m["email"] for m in s["members"]} and ROBYN in {m["email"] for m in s["members"]} for s in st)

    saved = [r for r in store.tabs[CARD_TAB] if r["scope"] == "ziflow"]
    assert sorted(r["field_id"] for r in saved) == ["p1:a", "p1:b"]
    assert {r["field_label"] for r in saved} == {"Ziflow: Stage a", "Ziflow: Stage b"}
    # Saved stages don't count as extra cards.
    assert store.list_batches()[0]["cards_active"] == 1

    rows = [r for r in web.AuditStore().recent(limit=0) if r.get("operation") == "ziflow_add"]
    assert len(rows) == 2 and rows[0]["field_label"] == "Ziflow reviewer (added)"
    group = group_changes(rows)[0]
    assert change_mode(rows[0]) == "ziflow_add"
    assert change_sentence(group) == "Robyn was added to Ziflow reviews on 1 job in Creative."

    # Undo: the job card is gone from Pipefy, and the saved stages come off in Ziflow.
    monkeypatch.setattr(web, "fetch_card", lambda c, cid: None)
    out = client.post("/api/covers/remove", json={"batch_id": "b1", "operator_email": "op@dydx.digital"}).get_json()
    assert out["ziflow_total"] == 2 and out["ziflow_run_id"]
    undo = _wait(client, out["ziflow_run_id"])
    assert undo["kind"] == "remove" and undo["counts"]["done"] == 2
    assert all(ROBYN not in {m["email"] for m in s["members"]} for s in fake.proofs["p1"]["stages"])
    assert all(KATE in {m["email"] for m in s["members"]} for s in fake.proofs["p1"]["stages"])
    assert {r["status"] for r in store.tabs[CARD_TAB]} == {"removed"}
    assert store.tabs[BATCH_TAB][0]["status"] == "ended"
    off = [r for r in web.AuditStore().recent(limit=0) if r.get("operation") == "ziflow_remove"]
    assert len(off) == 2 and off[0]["pipe_name"] == "Creative"
    assert change_sentence(group_changes(off)[0]) == "Robyn was taken off Ziflow reviews on 1 job in Creative (undoing a saved change)."

    # Your own background runs reach the bell.
    with client.session_transaction() as sess:
        sess["operator_email"] = "op@dydx.digital"
    titles = {n["title"] for n in client.get("/api/notifications").get_json()["notifications"]}
    assert {"Added to Ziflow reviews", "Taken off Ziflow reviews"} <= titles


def test_client_cards_scan_plans_ziflow_from_the_people_in_the_role(monkeypatch):
    monkeypatch.setenv("ZIFLOW_TOKEN", "test-zf")
    kate = User(id="300111", name="Kate", email=KATE)
    fake = FakeZiflow([proof("p1", [_stage("a")], card="C1"),
                       proof("p2", [_stage("b")], card="C7")])  # Kate's, but not an Acme job
    card = _job_card(title="Acme — Q3 banners", fields=[_role_field([("300111", "Kate")])])
    client = _assign_client(monkeypatch, [card])
    monkeypatch.setattr(web, "build_ziflow_client", lambda cfg: fake)
    monkeypatch.setattr(web, "fetch_pipe_context",
                        lambda c, pid, **kw: {"pipe_id": pid, "org_id": "9", "members": [kate]})
    resp = client.post("/api/assign/scan/stream", json={
        "user": ROBYN, "match_text": "acme", "pipe_ids": ["1"],
        "roles_by_pipe": {"1": ["creative specialist"]}, "exclude_phases_by_pipe": {"1": []},
    })
    events = [json.loads(line) for line in resp.get_data(as_text=True).splitlines()]
    types = [e["type"] for e in events]
    assert types.index("ziflow_enabled") < types.index("pipe_start") and types[-1] == "all_done"
    zf = next(e for e in events if e["type"] == "ziflow_plan")
    assert zf["kind"] == "add" and [c["card_id"] for c in zf["changes"]] == ["C1"]
    assert zf["old"] == "client match “acme”"


def test_page_has_the_add_mode_ziflow_parts(monkeypatch):
    page = web.render_index_html("/user-management", "")
    assert 'id="zfConfirmTitle"' in page and 'id="coverZfStatus"' in page
    assert "Also add them to Ziflow reviews" in page
    assert '<option value="ziflow_add">' in page and '<option value="ziflow_remove">' in page
