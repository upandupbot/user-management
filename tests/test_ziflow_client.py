"""Ziflow client against a fake Ziflow: paging, filters, the one-call stage
update, retries on slow or failing calls, and no retry on real refusals."""
import json
import logging

import pytest
import requests

from swap_assignee.config import load_config
from swap_assignee.ziflow_client import (
    SEARCH_FIELDS,
    ZiflowClient,
    ZiflowError,
    build_ziflow_client,
    find_member,
    primary_of,
    proof_card_id,
    status_of,
)

TOKEN = "zf-test-token-123"


class Resp:
    def __init__(self, status=200, data=None, headers=None, text=None):
        self.status_code = status
        self._data = data
        self.headers = headers or {}
        self.text = text if text is not None else (json.dumps(data) if data is not None else "")
        self.content = self.text.encode()

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class FakeSession:
    """Answers queued responses in order and records every request."""

    def __init__(self, *responses):
        self.queue = list(responses)
        self.calls = []

    def request(self, method, url, headers=None, json=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json})
        nxt = self.queue.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _client(*responses):
    sleeps = []
    s = FakeSession(*responses)
    return ZiflowClient(TOKEN, "https://zf.test/v1/", session=s, sleep=sleeps.append), s, sleeps


def _proof(pid, **kw):
    return {"id": pid, "name": f"dydxtest {pid}", "locked": False, "archived": False, **kw}


# ---------- search ----------

def test_search_pages_until_done_and_filters_locked_and_archived():
    c, s, _ = _client(
        Resp(200, {"proofs": [_proof("p1"), _proof("p2")], "has_more": True}),
        Resp(200, {"proofs": [_proof("p3")], "has_more": False}),
    )
    got = [p["id"] for p in c.search_reviewer_proofs("Kate@DYDX.digital")]
    assert got == ["p1", "p2", "p3"]
    assert [x["url"] for x in s.calls] == [
        "https://zf.test/v1/proofs/search?page=1&count=100",
        "https://zf.test/v1/proofs/search?page=2&count=100",
    ]
    body = s.calls[0]["json"]
    assert body["reviewer"] == [{"email": "Kate@DYDX.digital"}]
    assert body["locked"] == [False] and body["archived"] == [False]
    assert body["fields"] == SEARCH_FIELDS and "stages.members.*" in SEARCH_FIELDS
    assert s.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"


def test_search_can_include_locked():
    c, s, _ = _client(Resp(200, {"proofs": [], "has_more": False}))
    list(c.search_reviewer_proofs("k@x", include_locked=True))
    assert "locked" not in s.calls[0]["json"]


# ---------- read and update ----------

def test_get_proof_and_update_stage():
    stage_body = {"id": "s1", "members": [{"id": "m-bot"}, {"email": "moon@dydx.digital", "decision": True}],
                  "final_status_calculation": {"type": "primary_decision_maker", "reviewer_email": "moon@dydx.digital"}}
    c, s, _ = _client(Resp(200, _proof("p1")), Resp(200, {"id": "s1", "members": []}))
    assert c.get_proof("p1")["id"] == "p1"
    assert c.update_stage("p1", "s1", stage_body)["id"] == "s1"
    assert s.calls[1]["method"] == "PUT" and s.calls[1]["url"].endswith("/proofs/p1/stages/s1")
    assert s.calls[1]["json"] == stage_body


def test_update_stage_refuses_mismatched_body():
    c, s, _ = _client()
    with pytest.raises(ValueError):
        c.update_stage("p1", "s1", {"id": "s2", "members": []})
    assert s.calls == []


# ---------- retries ----------

def test_retries_5xx_and_timeouts_then_succeeds():
    c, s, sleeps = _client(
        Resp(502, text="bad gateway"),
        requests.Timeout("slow"),
        Resp(200, _proof("p1")),
    )
    assert c.get_proof("p1")["id"] == "p1"
    assert sleeps == [5.0, 20.0] and len(s.calls) == 3


def test_429_waits_for_retry_after():
    c, _, sleeps = _client(Resp(429, {"message": "slow down"}, headers={"Retry-After": "7"}), Resp(200, _proof("p1")))
    c.get_proof("p1")
    assert sleeps == [7.0]


def test_gives_up_after_three_retries():
    c, s, sleeps = _client(*[Resp(503, text="down")] * 4)
    with pytest.raises(ZiflowError) as e:
        c.get_proof("p1")
    assert e.value.status == 503 and e.value.retryable
    assert sleeps == [5.0, 20.0, 60.0] and len(s.calls) == 4


def test_no_response_at_all_raises_retryable_error():
    c, _, _ = _client(*[requests.ConnectionError("reset")] * 4)
    with pytest.raises(ZiflowError) as e:
        c.get_proof("p1")
    assert e.value.status == 0 and e.value.retryable


def test_422_is_not_retried_and_keeps_the_message():
    c, s, sleeps = _client(Resp(422, {"message": "Cannot remove primary decision maker"}))
    with pytest.raises(ZiflowError) as e:
        c.update_stage("p1", "s1", {"id": "s1", "members": []})
    assert e.value.status == 422 and not e.value.retryable
    assert "Cannot remove primary decision maker" in str(e.value)
    assert sleeps == [] and len(s.calls) == 1


def test_token_never_logged(caplog):
    c, _, _ = _client(Resp(500, text="oops"), Resp(404, {"message": "not found"}))
    with caplog.at_level(logging.DEBUG, logger="swap_assignee.ziflow"):
        with pytest.raises(ZiflowError) as e:
            c.get_proof("p1")
    assert TOKEN not in caplog.text and TOKEN not in str(e.value)


# ---------- helpers ----------

def test_helpers_read_the_api_shapes():
    stage = {"status": {"status": "not_started"}, "members": [{"id": "m1", "email": "Kate@dydx.digital"}],
             "final_status_calculation": {"type": "primary_decision_maker", "reviewer_email": "Kate@dydx.digital",
                                          "reviewer_id": "m1"}}
    assert status_of(stage) == "not_started" and status_of({"status": "in_progress"}) == "in_progress"
    assert status_of(None) == ""
    assert find_member(stage, "kate@DYDX.digital")["id"] == "m1"
    assert find_member(stage, "moon@dydx.digital") is None
    assert primary_of(stage) == {"type": "primary_decision_maker", "email": "kate@dydx.digital", "id": "m1"}


@pytest.mark.parametrize("raw,want", [
    ('{"card_id": "1478425111", "x": 1}', "1478425111"),
    ({"card_id": 1478425111}, "1478425111"),
    ("1478425111", "1478425111"),
    ("not json", ""),
    (None, ""),
])
def test_proof_card_id(raw, want):
    assert proof_card_id({"pass_through_value": raw}) == want


def test_settings_read_token_from_config(tmp_path, monkeypatch):
    monkeypatch.delenv("ZIFLOW_TOKEN", raising=False)
    (tmp_path / "c.ini").write_text("[Ziflow]\nziflow_token = abc123\n", encoding="utf-8")
    cfg = load_config(tmp_path / "c.ini")
    assert cfg.ziflow_token == "abc123" and cfg.ziflow_api_url == "https://api.ziflow.io/v1"
    assert build_ziflow_client(cfg) is not None
    assert build_ziflow_client(load_config(tmp_path / "none.ini")) is None
