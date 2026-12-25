"""Background jobs: changes survive restarts and closed pages, two workers
never do the same work twice, and each copy of the app keeps to its own
queue."""
import threading
from datetime import timedelta

import pytest

from swap_assignee import jobs, web, worker
from swap_assignee.jobs import JobControl, JobInterrupted, JobLost, JobRunner, JobStore
from swap_assignee.swap_engine import CardPlan, PlannedAction, card_plan_from_dict, card_plan_to_dict
from swap_assignee.ziflow_plan import StageChange, ZiflowPlan, plan_from_dict, plan_to_dict

from tests._fakes import job_store, post_job, seed_preview, wait_job
from tests.test_assign_mode import NEW, _assign_client
from tests.test_ziflow_plan import BOT, member, proof, stage
from tests.test_ziflow_runs import OLD, FakeZiflow, _app, _scan, _wait
from tests.test_ziflow_runs import NEW as ROBYN

OP = "op@dydx.digital"


@pytest.fixture
def store(tmp_path):
    return JobStore.from_file(tmp_path / "j.sqlite", queue="live")


def _plan(card_id):
    return CardPlan(card_id=card_id, card_url="", title=f"Job {card_id}", phase_name="Doing",
                    actions=[PlannedAction("field:f", "f", [], [NEW], field_label="Role", mode="add_only")])


def _entry(*ids, **kw):
    return {"plans": [_plan(i) for i in ids], "throttle_ms": 0, "summary": {}, "pipe_id": "1",
            "pipe_name": "Creative", "old_user": "", "new_user": "Robyn <robyn@dydx.digital>", "new_user_id": NEW,
            "new_user_name": "Robyn", "new_user_email": "robyn@dydx.digital", "operation": "add", **kw}


def _age(store, job_id, **values):
    with store.engine.begin() as conn:
        conn.execute(store.jobs.update().where(store.jobs.c.id == job_id).values(**values))


def _queue(client, token="t", **body):
    """Queue an Apply with the app's own worker held back."""
    return client.post("/api/apply", json={"token": token, "operator_email": OP, **body}).get_json()["job_id"]


@pytest.fixture
def held(monkeypatch):
    """The app queues jobs but doesn't run them, as with a separate worker."""
    monkeypatch.setenv("SWAP_JOB_WORKER", "external")
    monkeypatch.setattr(web, "_build_job_store", lambda db, prefix: (
        JobStore.from_file("held.sqlite", queue="live"), False))


# ---------- the store ----------

def test_plans_round_trip():
    plan = CardPlan("1", "u", "t", "ph", [PlannedAction("card", None, ["a"], ["b"], "L", "swap", ["A"], ["B"])],
                    skipped_reason="x", client="c", product="p")
    assert card_plan_from_dict(card_plan_to_dict(plan)) == plan
    zf = ZiflowPlan("a@x", "b@x", [StageChange("p", "n", "1", "s", "st", "in_progress", True, False, {"m": [1]})], [], "add")
    assert plan_from_dict(plan_to_dict(zf)) == zf


def test_many_workers_never_claim_the_same_job(store):
    ids = {store.enqueue("k", {}, operator_email=OP, total=0) for _ in range(12)}
    got, lock = [], threading.Lock()

    def work(n):
        while (job := store.claim(f"w{n}")) is not None:
            with lock:
                got.append(job["id"])

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    while (job := store.claim("last")) is not None:  # a thread can stop early after losing every race
        got.append(job["id"])
    assert sorted(got) == sorted(ids)


def test_each_copy_keeps_to_its_own_queue(store):
    job_id = store.enqueue("k", {}, operator_email=OP, total=0)
    laptop = JobStore(store.engine, queue="live@laptop")
    assert laptop.claim("w") is None and laptop.active_for(OP) == []
    _age(store, job_id, status="running", heartbeat_at=jobs.utcnow() - timedelta(hours=1))
    assert laptop.recover_stale() == [] and store.recover_stale() == [job_id]


def test_a_worker_that_lost_its_job_stops_and_cannot_finish_it(store):
    store.enqueue("k", {}, operator_email=OP, total=0)
    first = store.claim("w1")
    _age(store, first["id"], heartbeat_at=jobs.utcnow() - timedelta(hours=1))
    store.recover_stale()
    second = store.claim("w1")  # even the same worker name gets a new claim
    with pytest.raises(JobLost):
        JobControl(store, first).cancelled()
    store.finish(first, "done", {"who": "first"})
    assert store.get(first["id"])["status"] == "running"
    store.finish(second, "done", {"who": "second"})
    assert store.get(first["id"])["result"] == {"who": "second"}


def test_a_job_that_keeps_stopping_its_worker_is_given_up(store):
    job_id = store.enqueue("k", {}, operator_email=OP, total=0)
    for _ in range(jobs.MAX_ATTEMPTS):
        assert store.claim("w")
        _age(store, job_id, heartbeat_at=jobs.utcnow() - timedelta(hours=1))
        store.recover_stale()
    job = store.get(job_id)
    assert job["status"] == "failed" and "Stopped after 3 tries" in job["result"]["error"]


def test_stopping_the_worker_hands_the_job_back_at_once(store):
    job_id = store.enqueue("k", {}, operator_email=OP, total=2)
    runner = None

    def handler(job, ctl):
        ctl.add_item("a", "ok", {})
        runner.request_stop()
        ctl.cancelled()
        raise AssertionError("should have stopped")

    runner = JobRunner(store, {"k": handler})
    runner.run_once()
    job = store.get(job_id)
    assert (job["status"], job["attempts"], store.count_items(job_id)) == ("queued", 0, 1)
    with pytest.raises(JobInterrupted):
        JobControl(store, job, stopping=lambda: True).cancelled()


def test_expired_and_used_plans_are_gone(store):
    token = store.put_plan("pipefy", {"plans": [1]}, ttl_seconds=-1)
    assert store.get_plan(token) is None and store.update_plan(token, lambda p: p) is None


# ---------- Apply ----------

def test_an_apply_carries_on_after_the_worker_dies(monkeypatch, held):
    client = _assign_client(monkeypatch, [])
    store, runner = job_store(client), client.application.extensions["swap_jobs"]["runner"]
    seed_preview(client, "t", _entry("C1", "C2", "C3"))
    written, audits = [], []

    class Killed(BaseException):
        pass

    def execute(c, plan, throttle_ms=0):
        if plan.card_id == "C2" and written == ["C1"]:
            written.append("killed")
            raise Killed()
        written.append(plan.card_id)
        return [(a, None) for a in plan.actions]

    monkeypatch.setattr(web, "execute_plan", execute)
    monkeypatch.setattr(web, "record_swap", lambda **kw: audits.append(kw["plan_dict"]["card_id"]))
    job_id = _queue(client)
    with pytest.raises(Killed):
        runner.run_once()
    assert store.get(job_id)["status"] == "running"
    _age(store, job_id, heartbeat_at=jobs.utcnow() - timedelta(minutes=5))
    store.recover_stale()
    runner.run_once()
    out = wait_job(client, job_id, {"operator_email": OP})["result"]
    assert written == ["C1", "killed", "C2", "C3"] and audits == ["C1", "C2", "C3"]
    assert out["cards_changed"] == 3 and [p["card_id"] for p in out["plans"]] == ["C1", "C2", "C3"]


def test_an_apply_that_waited_too_long_does_not_overwrite_newer_changes(monkeypatch, held):
    client = _assign_client(monkeypatch, [])
    store, runner = job_store(client), client.application.extensions["swap_jobs"]["runner"]
    seed_preview(client, "t", _entry("C1"))
    monkeypatch.setattr(web, "execute_plan", lambda *a, **k: pytest.fail("changed a card from an old scan"))
    job_id = _queue(client)
    _age(store, job_id, created_at=jobs.utcnow() - timedelta(hours=2))
    runner.run_once()
    job = wait_job(client, job_id, {"operator_email": OP})
    assert job["status"] == "failed" and "Find the jobs again" in job["error"]
    assert [p["status"] for p in job["result"]["plans"]] == ["planned"]


def test_sending_the_same_apply_twice_runs_it_once(monkeypatch, held):
    client = _assign_client(monkeypatch, [])
    seed_preview(client, "t", _entry("C1"))
    assert _queue(client, apply_id="a1") == _queue(client, apply_id="a1")
    # A different Apply can't take the same cards.
    assert client.post("/api/apply", json={"token": "t", "operator_email": OP, "apply_id": "a2"}).status_code == 400


def test_unticked_cards_stay_for_later(monkeypatch):
    client = _assign_client(monkeypatch, [])
    monkeypatch.setattr(web, "execute_plan", lambda c, plan, throttle_ms=0: [(a, None) for a in plan.actions])
    seed_preview(client, "t", _entry("C1", "C2"))
    out = post_job(client, "/api/apply", {"token": "t", "card_ids": ["C2"], "operator_email": OP})
    assert (out["cards_changed"], out["remaining"]) == (1, 1)
    assert {p["card_id"]: p["status"] for p in out["plans"]} == {"C2": "ok", "C1": "planned"}
    out = post_job(client, "/api/apply", {"token": "t", "operator_email": OP})
    assert (out["cards_changed"], out["remaining"]) == (1, 0)


def test_ziflow_follows_the_apply_without_the_page(monkeypatch):
    fake = FakeZiflow([proof("p1", [stage("a", members=[member("b", BOT), member("o", OLD)], primary=OLD)], card="1001")])
    client = _app(monkeypatch, fake)
    monkeypatch.setattr(web, "execute_plan", lambda c, plan, throttle_ms=0: [(a, None) for a in plan.actions])
    token = next(e for e in _scan(client) if e["type"] == "ziflow_plan")["token"]
    seed_preview(client, "t", _entry("1001", operation="replace"))
    out = post_job(client, "/api/apply", {"token": "t", "operator_email": OP, "ziflow": {"token": token}})
    assert _wait(client, out["ziflow_run_id"])["counts"]["done"] == 1
    assert ROBYN in {m["email"] for m in fake.proofs["p1"]["stages"][0]["members"]}


# ---------- coming back to the page ----------

def test_finished_changes_show_until_seen_and_only_to_their_owner(monkeypatch):
    client = _assign_client(monkeypatch, [])
    monkeypatch.setattr(web, "execute_plan", lambda c, plan, throttle_ms=0: [(a, None) for a in plan.actions])
    seed_preview(client, "t", _entry("C1"))
    job_id = _queue(client)
    wait_job(client, job_id, {"operator_email": OP})
    mine = client.post("/api/jobs", json={"operator_email": OP}).get_json()["jobs"]
    assert [(j["id"], j["changed"], j["label"]) for j in mine] == [(job_id, 1, "Creative")]
    other = {"operator_email": "someone@dydx.digital"}
    assert client.post("/api/jobs", json=other).get_json()["jobs"] == []
    assert client.post(f"/api/jobs/{job_id}", json=other).status_code == 404
    assert client.post(f"/api/jobs/{job_id}/seen", json=other).get_json()["ok"] is False

    with client.session_transaction() as sess:
        sess["operator_email"] = OP
    bell = lambda: [n["id"] for n in client.get("/api/notifications").get_json()["notifications"]]
    assert f"change:{job_id}" in bell()
    client.post(f"/api/jobs/{job_id}/seen", json={})
    assert client.post("/api/jobs", json={}).get_json()["jobs"] == [] and f"change:{job_id}" not in bell()


def test_a_missing_worker_is_reported(monkeypatch, held):
    client = _assign_client(monkeypatch, [])
    seed_preview(client, "t", _entry("C1"))
    job_id = _queue(client)
    view = lambda: client.post(f"/api/jobs/{job_id}", json={"operator_email": OP}).get_json()
    assert "worker_down" not in view()
    _age(job_store(client), job_id, created_at=jobs.utcnow() - timedelta(minutes=1))
    assert view()["worker_down"] is True
    job_store(client).worker_seen("w1")
    assert view()["worker_down"] is False


# ---------- which process runs the jobs ----------

def test_worker_and_web_share_a_queue_only_when_told_to(monkeypatch, tmp_path):
    from swap_assignee.db_store import Database

    db = Database(f"sqlite:///{(tmp_path / 'shared.sqlite').as_posix()}")
    store, here = web._build_job_store(db, "/user-management")
    assert here and store.queue.startswith("user-management@")   # a laptop: its own queue
    monkeypatch.setenv("SWAP_JOB_WORKER", "external")
    store, here = web._build_job_store(db, "/user-management")
    assert not here and store.queue == "user-management"
    assert web._build_job_store(db, "/user-management-staging")[0].queue == "user-management-staging"
    # Without the shared database the app runs its own jobs, whatever the setting.
    assert web._build_job_store(None, "/user-management")[1] is True


def test_worker_wont_start_without_the_shared_database(monkeypatch):
    monkeypatch.setattr("sys.argv", ["worker"])
    monkeypatch.setenv("SWAP_JOB_WORKER", "")
    with pytest.raises(SystemExit) as err:
        worker.main()
    assert err.value.code == web.GUNICORN_WORKER_BOOT_ERROR
