"""The shared database store (Aurora / RDS MySQL in production, SQLite here)
behaves exactly like the Google Sheet stores it replaces, and the Sheet
migration copies everything once, safely."""
import configparser
import threading

import pytest

from swap_assignee import web
from swap_assignee.audit import AUDIT_COLUMNS
from swap_assignee.config import database_url_from, load_config
from swap_assignee.cover_store import BATCH_COLUMNS, BATCH_TAB, CARD_COLUMNS, CARD_TAB
from swap_assignee.db_store import Database, DbAuditSink, DbCoverStore, build_db_stores, row_keys
from swap_assignee.migrate_sheet_to_db import AUDIT_TAB, run

from tests.test_cover_undo import _batch, _rows

URL = "sqlite://"


@pytest.fixture
def db():
    return Database(URL)


def _rec(ts, card="C1", run_id="r1", **kw):
    rec = {c: "" for c in AUDIT_COLUMNS}
    rec.update(ts=ts, card_id=card, run_id=run_id, operator_email="op@dydx.digital",
               title="Job — “quotes” ✓", status="ok", **kw)
    return rec


# ---------- history ----------

def test_audit_append_and_recent_newest_first(db):
    sink = DbAuditSink(db)
    assert sink.append([_rec("2026-11-01T10:00:00Z", "C1"), _rec("2026-11-02T10:00:00Z", "C2")])
    rows = sink.recent(limit=0, days=None)
    assert [r["card_id"] for r in rows] == ["C2", "C1"]
    assert set(rows[0]) == set(AUDIT_COLUMNS)
    assert rows[0]["title"] == "Job — “quotes” ✓"  # full unicode round-trips


def test_audit_recent_days_and_limit(db):
    sink = DbAuditSink(db)
    sink.append([_rec("2020-01-01T00:00:00Z", "OLD"), _rec("not a date", "ODD"),
                 _rec("2999-01-01T00:00:00Z", "NEW")])
    cards = [r["card_id"] for r in sink.recent(limit=0, days=30)]
    assert "OLD" not in cards and set(cards) == {"NEW", "ODD"}  # unparseable kept, as the Sheet does
    assert len(sink.recent(limit=1, days=None)) == 1


def test_audit_order_is_by_time_not_insert_order(db):
    sink = DbAuditSink(db)
    sink.append([_rec("2026-11-05T00:00:00Z", "LATER")])
    sink.append([_rec("2026-11-01T00:00:00Z", "EARLIER")])  # e.g. copied from the Sheet afterwards
    assert [r["card_id"] for r in sink.recent(limit=0, days=None)] == ["LATER", "EARLIER"]


def test_audit_append_from_many_threads(tmp_path):
    # A file database, so each thread gets its own connection, as on MySQL.
    sink = DbAuditSink(Database(f"sqlite:///{tmp_path / 'threads.db'}"))
    threads = [threading.Thread(target=sink.append, args=([_rec("2026-11-01T00:00:00Z", f"C{i}")],))
               for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(sink.recent(limit=0, days=None)) == 8


# ---------- saved co-assignee additions: same rules as the Sheet store ----------

def test_cover_record_writes_batch_once_across_applies(db):
    store = DbCoverStore(db)
    store.record(_batch(), _rows(("C1",)))
    store.record(_batch(), _rows(("C2",)))
    batches = store.list_batches()
    assert len(batches) == 1 and batches[0]["cards_active"] == 2
    assert batches[0]["pipe_names"] == ["Creative"]
    assert set(BATCH_COLUMNS) <= set(batches[0])


def test_cover_partial_then_full_removal(db):
    store = DbCoverStore(db)
    store.record(_batch(), _rows(("C1", "C2")))
    assert store.mark_cards_removed("b1", {"C1"}) is False
    assert [c["card_id"] for c in store.list_cards("b1")] == ["C2"]
    assert store.list_batches()[0]["cards_removed"] == 1
    assert store.mark_cards_removed("b1", {"C2"}) is True
    assert store.list_batches() == []
    assert store.list_batches(status=None)[0]["status"] == "ended"
    assert set(store.list_cards("b1", status=None)[0]) == set(CARD_COLUMNS)


# ---------- settings ----------

def _section(text):
    p = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    p.read_string(text)
    return p["Database"]


def test_url_built_from_parts_escapes_the_password():
    url = database_url_from(_section(
        "[Database]\nhost = cluster.abc.af-south-1.rds.amazonaws.com\nport = 3306\n"
        "user = um_app\npassword = p@ss/w%rd:1\n"))
    assert url.startswith("mysql+pymysql://um_app:")
    assert "@cluster.abc.af-south-1.rds.amazonaws.com:3306/user_management" in url
    assert "charset=utf8mb4" in url
    from sqlalchemy.engine import make_url
    assert make_url(url).password == "p@ss/w%rd:1"


def test_password_env_var_overrides_file(monkeypatch):
    monkeypatch.setenv("SWAP_DB_PASSWORD", "from-env")
    from sqlalchemy.engine import make_url
    url = database_url_from(_section("[Database]\nhost = h\nuser = u\npassword = from-file\n"))
    assert make_url(url).password == "from-env"


def test_no_database_section_means_no_url(tmp_path):
    assert load_config(tmp_path / "missing.ini").database_url is None


def test_unknown_engine_is_refused():
    with pytest.raises(SystemExit):
        database_url_from(_section("[Database]\nhost = h\nengine = oracle\n"))


# ---------- the app picks the database, or falls back ----------

def test_app_uses_database_when_configured(monkeypatch):
    monkeypatch.setenv("SWAP_DB_URL", URL)
    called = []
    monkeypatch.setattr(web, "build_sheet_sink", lambda *a, **k: called.append("sheet"))
    client = web.create_app().test_client()
    data = client.get("/api/history").get_json()
    assert data["source"] == "database" and called == []
    assert client.get("/api/covers").get_json()["enabled"] is True


def test_unreachable_database_falls_back_without_crashing(monkeypatch):
    monkeypatch.setenv("SWAP_DB_URL", "mysql+pymysql://u:secret-pw@127.0.0.1:1/user_management")
    assert build_db_stores("mysql+pymysql://u:secret-pw@127.0.0.1:1/x") == (None, None)
    client = web.create_app().test_client()
    assert client.get("/api/history").get_json()["source"] == "local"


# ---------- migration ----------

class FakeSheet:
    def __init__(self, tabs):
        self.tabs = tabs
        self.reads = 0

    def tab(self, name, columns):
        self.reads += 1
        return [{c: r.get(c, "") for c in columns if c in r} for r in self.tabs.get(name, [])]


class Cfg:
    database_url = None
    database_ssl_ca = None
    audit_sheet_id = "sheet-123"


def _sheet():
    audit = [_rec("2026-10-01T09:00:00Z", "A1"), _rec("2026-10-02T09:00:00Z", "A2"),
             _rec("2026-10-02T09:00:00Z", "A2")]  # an identical row: both kept
    for r in audit[:1]:
        del r["run_id"]  # older rows had no run_id column
    batches = [dict(_batch(), created_ts="2026-10-01T00:00:00Z", status="active")]
    cards = [dict(r, batch_id="b1", ts="2026-10-01T00:00:00Z", status="active") for r in _rows(("C1", "C2"))]
    return {AUDIT_TAB: audit, BATCH_TAB: batches, CARD_TAB: cards}


def _cfg(tmp_path):
    cfg = Cfg()
    cfg.database_url = f"sqlite:///{tmp_path / 'm.db'}"
    return cfg


def test_dry_run_changes_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    s = run(cfg, FakeSheet(_sheet()), apply=False, out=lambda *_: None)
    assert s[AUDIT_TAB]["to_copy"] == 3 and s[CARD_TAB]["to_copy"] == 2
    from sqlalchemy import create_engine, inspect
    assert inspect(create_engine(cfg.database_url)).get_table_names() == []


def test_apply_copies_everything_and_rerun_copies_nothing(tmp_path):
    cfg = _cfg(tmp_path)
    s = run(cfg, FakeSheet(_sheet()), apply=True, out=lambda *_: None)
    assert {t: v["copied"] for t, v in s.items()} == {AUDIT_TAB: 3, BATCH_TAB: 1, CARD_TAB: 2}
    assert all(v["verified"] == v["in_sheet"] for v in s.values())
    again = run(cfg, FakeSheet(_sheet()), apply=True, out=lambda *_: None)
    assert all(v["copied"] == 0 for v in again.values())

    db = Database(cfg.database_url)
    hist = DbAuditSink(db).recent(limit=0, days=None)
    assert [r["card_id"] for r in hist] == ["A2", "A2", "A1"] and hist[-1]["run_id"] == ""
    assert DbCoverStore(db).list_batches()[0]["cards_active"] == 2


def test_rerun_picks_up_new_rows_and_forward_status_changes_only(tmp_path):
    cfg = _cfg(tmp_path)
    sheet = _sheet()
    run(cfg, FakeSheet(sheet), apply=True, out=lambda *_: None)
    db = Database(cfg.database_url)
    store = DbCoverStore(db)

    # In the Sheet: C1 undone and a new history row, before the app switched.
    sheet[CARD_TAB][0]["status"] = "removed"
    sheet[AUDIT_TAB].append(_rec("2026-10-03T09:00:00Z", "A3"))
    s = run(cfg, FakeSheet(sheet), apply=True, out=lambda *_: None)
    assert s[AUDIT_TAB]["copied"] == 1 and s[CARD_TAB]["copied"] == 0 and s[CARD_TAB]["status_updates"] == 1
    assert [c["card_id"] for c in store.list_cards("b1")] == ["C2"]

    # After the switch the app removes C2 in the database; a later rerun with
    # the Sheet still saying "active" must not bring it back.
    store.mark_cards_removed("b1", {"C2"})
    s = run(cfg, FakeSheet(sheet), apply=True, out=lambda *_: None)
    assert s[CARD_TAB]["status_updates"] == 0
    assert store.list_cards("b1") == [] and store.list_batches() == []


def test_row_keys_are_stable_and_count_duplicates():
    rows = [["a", "b"], ["a", "b"], ["c", ""]]
    k1, k2 = row_keys(rows, "p"), row_keys(rows, "p")
    assert k1 == k2 and len(set(k1)) == 3 and k1[0].endswith(":0") and k1[1].endswith(":1")
