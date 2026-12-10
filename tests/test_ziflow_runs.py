"""Ziflow in the app: the scan plans it, a board's Apply starts a background
run, progress and results come back, failures can be retried, and History
records each stage."""
import json
import time

import pytest

from swap_assignee import web, ziflow_runs
from swap_assignee.history_groups import change_mode, change_sentence, group_changes
from swap_assignee.ziflow_client import ZiflowError

from tests.test_web_operations import _client
from tests.test_ziflow_plan import BOT, member, proof, stage

OLD, NEW = "kate@dydx.digital", "robyn@dydx.digital"   # the users _client resolves


@pytest.fixture(autouse=True)
def _clean():
    ziflow_runs._reset_for_tests()
    yield
    ziflow_runs._reset_for_tests()


class FakeZiflow:
    """Search returns ``proofs``; reads and stage updates act on them."""

    def __init__(self, proofs, fail_stages=()):
        self.proofs = {p["id"]: p for p in proofs}
        self.fail_stages = set(fail_stages)
        self.puts = []

    def search_reviewer_proofs(self, email, **kw):
        return [json.loads(json.dumps(p)) for p in self.proofs.values()
                if any(any((m.get("email") or "") == email for m in s["members"]) for s in p["stages"])]

    def get_proof(self, pid):
        return json.loads(json.dumps(self.proofs[pid]))

    def update_stage(self, pid, sid, body):
        if sid in self.fail_stages:
            self.fail_stages.discard(sid)  # fails once, then works on retry
            raise ZiflowError("HTTP 503 down", status=503, retryable=True)
        self.puts.append((pid, sid))
        st = next(s for s in self.proofs[pid]["stages"] if s["id"] == sid)
        keep = {b["id"] for b in body["members"] if "id" in b}
        st["members"] = [m for m in st["members"] if m["id"] in keep] + [
            dict(b, id=f"new-{sid}", decision_status="in_progress") for b in body["members"] if "email" in b]
        return {"id": sid}


def _proofs():
    old_m = lambda sid: [member(f"b-{sid}", BOT), member(f"o-{sid}", OLD)]
    return [
        proof("p1", [stage("a", members=old_m("a"), primary=OLD), stage("b", status="not_started", members=old_m("b"), primary=OLD)], card="1001"),
        proof("p2", [stage("c", members=old_m("c"), primary=OLD)], card="2002"),   # on an unticked board
        proof("p3", [stage("d", members=old_m("d"), primary=OLD)], status="completed", card="1001"),
    ]


def _app(monkeypatch, fake, pause="0"):
    monkeypatch.setenv("ZIFLOW_TOKEN", "test-zf")
    monkeypatch.setenv("SWAP_ZIFLOW_PAUSE", pause)
    client = _client(monkeypatch)  # Creative is pipe "1"; users kate -> robyn
    monkeypatch.setattr(web, "build_ziflow_client", lambda cfg: fake)
    monkeypatch.setattr(web, "fetch_card_boards", lambda c, ids, unreadable=None: {"1001": "1", "1003": "1", "2002": "999"})
    return client


def _scan(client):
    resp = client.post("/api/wizard/scan/stream", json={
        "operation": "replace", "old_user": OLD, "new_user": NEW,
        "pipe_ids": ["1"], "exclude_phases_by_pipe": {"1": []},
    })
    return [json.loads(line) for line in resp.get_data(as_text=True).splitlines()]


def _wait(client, run_id, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        run = client.get(f"/api/ziflow/runs/{run_id}").get_json()
        if run["status"] != "running":
            return run
        time.sleep(0.05)
    raise AssertionError("run did not finish")


def test_scan_plans_ziflow_for_ticked_boards_only(monkeypatch):
    client = _app(monkeypatch, FakeZiflow(_proofs()))
    events = _scan(client)
    types = [e["type"] for e in events]
    assert "ziflow_checking" in types and types[-1] == "all_done"
    # The page learns Ziflow is on before any board is scanned, for the Ziflow column.
    assert types.index("ziflow_enabled") < types.index("pipe_start")
    zf = next(e for e in events if e["type"] == "ziflow_plan")
    assert zf["summary"]["stages_to_change"] == 2 and zf["by_board"] == {"1": 2}
    reasons = {(x["proof"], x["reason"]) for x in zf["skipped"]}
    assert ("dydxtest p2", "Job is on a board that wasn't ticked") in reasons
    assert ("dydxtest p3", "Proof is finished") in reasons
    assert zf["new"].startswith("Robyn")
    assert {c["card_id"] for c in zf["changes"]} == {"1001"}


def test_no_ziflow_without_a_token(monkeypatch):
    monkeypatch.delenv("ZIFLOW_TOKEN", raising=False)
    client = _client(monkeypatch)
    assert not [e for e in _scan(client) if e["type"].startswith("ziflow")]


def test_ziflow_problem_is_reported_and_the_scan_still_finishes(monkeypatch):
    class Broken(FakeZiflow):
        def search_reviewer_proofs(self, email, **kw):
            raise ZiflowError("HTTP 401 bad token", status=401)

    client = _app(monkeypatch, Broken([]))
    events = _scan(client)
    err = next(e for e in events if e["type"] == "ziflow_error")
    assert "401" in err["message"] and events[-1]["type"] == "all_done"


def test_run_moves_the_boards_stages_records_history_and_does_not_repeat(monkeypatch):
    fake = FakeZiflow(_proofs())
    client = _app(monkeypatch, fake)
    token = next(e for e in _scan(client) if e["type"] == "ziflow_plan")["token"]

    start = client.post("/api/ziflow/start", json={"token": token, "pipe_id": "1", "card_ids": ["1001"], "operator_email": "op@dydx.digital"}).get_json()
    run = _wait(client, start["run_id"])
    assert run["counts"]["done"] == 2 and run["total"] == 2
    assert sorted(fake.puts) == [("p1", "a"), ("p1", "b")]

    # Starting the same board again does nothing: those stages were started.
    again = client.post("/api/ziflow/start", json={"token": token, "pipe_id": "1", "card_ids": ["1001"], "operator_email": "op@dydx.digital"}).get_json()
    assert again["run_id"] is None

    rows = [r for r in web.AuditStore().recent(limit=0) if r.get("operation") == "ziflow"]
    assert len(rows) == 2 and {r["status"] for r in rows} == {"ok"}
    assert {r["phase"] for r in rows} == {"Stage a", "Stage b"} and rows[0]["card_id"] == "1001"
    assert "primary decision maker" in rows[0]["field_label"]
    groups = group_changes(rows)
    assert len(groups) == 1 and groups[0]["mode"] == "ziflow"
    assert "took over Kate's Ziflow reviews" in change_sentence(groups[0])

    # Your own finished Ziflow run reaches the bell (it ran in the background).
    with client.session_transaction() as sess:
        sess["operator_email"] = "op@dydx.digital"
    notes = client.get("/api/notifications").get_json()["notifications"]
    assert any(n["title"] == "Ziflow reviews moved" for n in notes)


def test_failed_stage_can_be_retried(monkeypatch):
    fake = FakeZiflow(_proofs(), fail_stages={"b"})
    client = _app(monkeypatch, fake)
    token = next(e for e in _scan(client) if e["type"] == "ziflow_plan")["token"]
    run = _wait(client, client.post("/api/ziflow/start", json={"token": token, "pipe_id": "1", "card_ids": ["1001"], "operator_email": "op@dydx.digital"}).get_json()["run_id"])
    assert run["counts"]["done"] == 1 and run["counts"]["failed"] == 1
    failed = next(i for i in run["items"] if i["result"] == "failed")
    assert "503" in failed["detail"]

    retry = client.post("/api/ziflow/retry", json={"run_id": run["id"], "operator_email": "op@dydx.digital"}).get_json()
    run2 = _wait(client, retry["run_id"])
    assert run2["total"] == 1 and run2["counts"]["done"] == 1
    assert run2["retry_of"] == run["id"]
    assert client.post("/api/ziflow/retry", json={"run_id": run2["id"], "operator_email": "op@dydx.digital"}).get_json()["run_id"] is None


def test_start_needs_a_signed_in_company_email_and_a_live_scan(monkeypatch):
    client = _app(monkeypatch, FakeZiflow(_proofs()))
    assert client.post("/api/ziflow/start", json={"token": "nope", "pipe_id": "1", "card_ids": ["1001"], "operator_email": "op@dydx.digital"}).status_code == 404
    other = web.create_app().test_client()  # not signed in, no email
    assert other.post("/api/ziflow/start", json={"token": "x", "pipe_id": "1"}).status_code in (401, 403)
    assert client.get("/api/ziflow/runs/unknown").status_code == 404


def test_only_the_applied_cards_move_in_ziflow(monkeypatch):
    """Unticked cards on the same board keep their Ziflow reviewers."""
    old_m = lambda sid: [member(f"b-{sid}", BOT), member(f"o-{sid}", OLD)]
    fake = FakeZiflow(_proofs() + [proof("p4", [stage("e", members=old_m("e"), primary=OLD)], card="1003")])
    client = _app(monkeypatch, fake)
    zf = next(e for e in _scan(client) if e["type"] == "ziflow_plan")
    assert zf["by_board"] == {"1": 3}
    op = "op@dydx.digital"

    # Apply changed only job 1001: p4 (job 1003) is left alone.
    run = _wait(client, client.post("/api/ziflow/start", json={
        "token": zf["token"], "pipe_id": "1", "card_ids": ["1001"], "operator_email": op}).get_json()["run_id"])
    assert run["total"] == 2 and sorted(fake.puts) == [("p1", "a"), ("p1", "b")]

    # A later Apply of job 1003 moves just that one.
    run = _wait(client, client.post("/api/ziflow/start", json={
        "token": zf["token"], "pipe_id": "1", "card_ids": ["1003"], "operator_email": op}).get_json()["run_id"])
    assert run["total"] == 1 and fake.puts[-1] == ("p4", "e")

    # No changed cards, or a missing list: nothing moves.
    none = client.post("/api/ziflow/start", json={
        "token": zf["token"], "pipe_id": "1", "card_ids": [], "operator_email": op}).get_json()
    assert none["run_id"] is None
    assert client.post("/api/ziflow/start", json={
        "token": zf["token"], "pipe_id": "1", "operator_email": op}).status_code == 400
    assert len(fake.puts) == 3


def test_pause_between_changes(monkeypatch):
    fake = FakeZiflow(_proofs())
    client = _app(monkeypatch, fake, pause="0.2")
    token = next(e for e in _scan(client) if e["type"] == "ziflow_plan")["token"]
    t = time.time()
    _wait(client, client.post("/api/ziflow/start", json={"token": token, "pipe_id": "1", "card_ids": ["1001"], "operator_email": "op@dydx.digital"}).get_json()["run_id"])
    assert time.time() - t >= 0.2  # one pause between the two changes


def test_history_mode_and_filter_option():
    assert change_mode({"operation": "ziflow"}) == "ziflow"
    page = web.render_index_html("/user-management", "")
    assert '<option value="ziflow">Ziflow reviews moved</option>' in page
    assert 'id="ziflowCard"' in page and "function maybeStartZiflow" in page
    assert 'id="zfConfirmCb"' in page and 'id="zfDevSkipped"' in page
    assert "Notify me in this browser" not in page and "Left alone (" not in page
