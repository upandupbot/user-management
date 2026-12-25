"""Shared database store (AWS Aurora / RDS MySQL) for history and saved changes.

Replaces the Google Sheet when [Database] is configured. It offers the same
methods as the two Sheet stores, so the rest of the app doesn't change:

- ``DbAuditSink``  like ``GoogleSheetSink``: ``append()`` and ``recent()``
- ``DbCoverStore`` like ``CoverStore``: ``record()``, ``list_batches()``,
  ``list_cards()`` and ``mark_cards_removed()``

Tables (created if missing, in the schema named in the URL):

- ``audit_log``     one row per change, columns as ``AUDIT_COLUMNS``
- ``cover_batches`` one row per saved co-assignee addition
- ``cover_cards``   one row per card in a saved addition

Text columns are utf8mb4 on MySQL so any name or title round-trips. Each
table has a nullable ``row_key``, unique, which the Sheet migration fills so
running it twice never copies a row twice. Rows the app writes leave it empty.

Uses SQLAlchemy Core, so tests run against SQLite and production against
MySQL (PyMySQL driver) without code changes.
"""
from __future__ import annotations

import hashlib
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from .audit import AUDIT_COLUMNS
from .cover_store import (
    BATCH_COLUMNS,
    CARD_COLUMNS,
    STATUS_ACTIVE,
    STATUS_ENDED,
    STATUS_REMOVED,
)

log = logging.getLogger("swap_assignee.db")

# Columns that can hold long text; the rest are short identifiers or labels.
_LONG_TEXT = {"title", "before", "after", "error", "card_url", "field_label", "name", "old_user", "new_user"}
_MYSQL = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}

_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value: Any) -> Optional[datetime]:
    """The app's ISO timestamps -> naive UTC datetime; None if unparseable."""
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ")
    except Exception:  # noqa: BLE001 - hand-edited or legacy rows
        return None


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def row_keys(rows: Iterable[Sequence[Any]], prefix: str) -> List[str]:
    """A stable key per row: a hash of its values plus how many identical
    rows came before it. Used by the migration so a rerun skips rows it
    already copied, while two genuinely identical rows are both kept."""
    seen: Dict[str, int] = {}
    out = []
    for values in rows:
        digest = hashlib.sha256("\x1f".join(_text(v) for v in values).encode("utf-8")).hexdigest()[:48]
        n = seen.get(digest, 0)
        seen[digest] = n + 1
        out.append(f"{prefix}:{digest}:{n}")
    return out


def _tables(metadata):
    from sqlalchemy import BigInteger, Column, DateTime, Index, Integer, String, Table, Text

    def col(name: str):
        return Column(name, Text if name in _LONG_TEXT else String(255), nullable=False, default="")

    id_type = BigInteger().with_variant(Integer, "sqlite")  # sqlite autoincrement needs INTEGER
    audit = Table(
        "audit_log", metadata,
        Column("id", id_type, primary_key=True, autoincrement=True),
        Column("row_key", String(100), unique=True, nullable=True),
        Column("ts_at", DateTime, nullable=True),
        *[col(c) for c in AUDIT_COLUMNS],
        Index("ix_audit_log_ts_at", "ts_at"),
        Index("ix_audit_log_run_id", "run_id"),
        **_MYSQL,
    )
    batches = Table(
        "cover_batches", metadata,
        Column("id", id_type, primary_key=True, autoincrement=True),
        Column("row_key", String(100), unique=True, nullable=True),
        *[col(c) for c in BATCH_COLUMNS],
        Index("ix_cover_batches_batch_id", "batch_id"),
        **_MYSQL,
    )
    cards = Table(
        "cover_cards", metadata,
        Column("id", id_type, primary_key=True, autoincrement=True),
        Column("row_key", String(100), unique=True, nullable=True),
        *[col(c) for c in CARD_COLUMNS],
        Index("ix_cover_cards_batch_id", "batch_id"),
        **_MYSQL,
    )
    return audit, batches, cards


class Database:
    """One engine and the three tables. Thread-safe: SQLAlchemy pools
    connections, one per request thread."""

    def __init__(self, url: str, *, ssl_ca: Optional[str] = None, create: bool = True) -> None:
        from sqlalchemy import MetaData, create_engine

        kwargs: Dict[str, Any] = {"pool_pre_ping": True, "future": True}
        if url.startswith("sqlite"):
            # Tests only. An in-memory database lives in one connection, so it
            # must be shared (single-threaded use); a file database gets a
            # connection per thread, like MySQL.
            kwargs["connect_args"] = {"check_same_thread": False}
            if url in ("sqlite://", "sqlite:///:memory:"):
                from sqlalchemy.pool import StaticPool

                kwargs["poolclass"] = StaticPool
        else:
            # Aurora closes idle connections; recycle before that and keep the
            # pool small (gunicorn runs 1 worker with 4 threads).
            kwargs.update(pool_size=4, max_overflow=2, pool_recycle=280)
            if ssl_ca and url.startswith("mysql"):
                kwargs["connect_args"] = {"ssl": {"ca": ssl_ca}}
        self.engine = create_engine(url, **kwargs)
        self.metadata = MetaData()
        self.audit, self.batches, self.cards = _tables(self.metadata)
        if create:
            self.create_tables()

    def create_tables(self) -> None:
        self.metadata.create_all(self.engine)

    def describe(self) -> str:
        """Host and schema for logs, never the password."""
        u = self.engine.url
        return f"{u.get_backend_name()} {u.host or ''}/{u.database or ''}".strip()


class DbAuditSink:
    """History rows in ``audit_log``. Same interface as ``GoogleSheetSink``."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def append(self, records: Sequence[Dict[str, Any]]) -> bool:
        records = list(records or [])
        if not records:
            return False
        rows = [
            {**{c: _text(r.get(c)) for c in AUDIT_COLUMNS}, "ts_at": _parse_ts(r.get("ts"))}
            for r in records
        ]
        with self.db.engine.begin() as conn:
            conn.execute(self.db.audit.insert(), rows)
        return True

    def recent(self, *, limit: int = 300, days: Optional[int] = 30) -> List[Dict[str, Any]]:
        """Newest first. Rows with an unparseable timestamp are always kept,
        as the Sheet store does."""
        from sqlalchemy import or_, select

        t = self.db.audit
        # Newest by timestamp, so rows copied from the Sheet after the app
        # started writing here still sort by when they happened.
        q = select(*[t.c[c] for c in AUDIT_COLUMNS]).order_by(t.c.ts_at.desc(), t.c.id.desc())
        if days:
            cutoff = datetime.fromtimestamp(
                datetime.now(timezone.utc).timestamp() - days * 86400, timezone.utc
            ).replace(tzinfo=None)
            q = q.where(or_(t.c.ts_at >= cutoff, t.c.ts_at.is_(None)))
        if limit and limit > 0:
            q = q.limit(limit)
        with self.db.engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(q)]


class DbCoverStore:
    """Saved co-assignee additions. Same interface and rules as ``CoverStore``."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def record(self, batch: Dict[str, Any], card_rows: Sequence[Dict[str, Any]]) -> int:
        from sqlalchemy import select

        card_rows = list(card_rows or [])
        if not card_rows:
            return 0
        b, c = self.db.batches, self.db.cards
        with _LOCK, self.db.engine.begin() as conn:
            exists = conn.execute(select(b.c.id).where(b.c.batch_id == batch["batch_id"]).limit(1)).first()
            if not exists:
                rec = dict(batch)
                rec.setdefault("created_ts", _now_iso())
                rec.setdefault("status", STATUS_ACTIVE)
                conn.execute(b.insert(), [{k: _text(rec.get(k)) for k in BATCH_COLUMNS}])
            ts = _now_iso()
            rows = []
            for r in card_rows:
                r.setdefault("ts", ts)
                r.setdefault("status", STATUS_ACTIVE)
                r["batch_id"] = batch["batch_id"]
                rows.append({k: _text(r.get(k)) for k in CARD_COLUMNS})
            conn.execute(c.insert(), rows)
        return len(card_rows)

    def _batches(self, conn) -> List[Dict[str, Any]]:
        from sqlalchemy import select

        b = self.db.batches
        return [dict(r._mapping) for r in conn.execute(select(*[b.c[k] for k in BATCH_COLUMNS]).order_by(b.c.id))]

    def _cards(self, conn, batch_id: Optional[str] = None) -> List[Dict[str, Any]]:
        from sqlalchemy import select

        c = self.db.cards
        q = select(c.c.id, *[c.c[k] for k in CARD_COLUMNS]).order_by(c.c.id)
        if batch_id is not None:
            q = q.where(c.c.batch_id == batch_id)
        return [dict(r._mapping) for r in conn.execute(q)]

    def list_batches(self, *, status: Optional[str] = STATUS_ACTIVE) -> List[Dict[str, Any]]:
        with self.db.engine.connect() as conn:
            batches = self._batches(conn)
            if status:
                batches = [x for x in batches if (x.get("status") or STATUS_ACTIVE) == status]
            if not batches:
                return []
            cards = self._cards(conn)
        by_batch: Dict[str, Dict[str, Any]] = {}
        for card in cards:
            if (card.get("scope") or "") == "ziflow":
                continue  # Ziflow stages saved with a card aren't extra cards
            agg = by_batch.setdefault(card["batch_id"], {"active": 0, "removed": 0, "pipes": set()})
            key = "active" if (card.get("status") or STATUS_ACTIVE) == STATUS_ACTIVE else "removed"
            agg[key] += 1
            if card.get("pipe_name"):
                agg["pipes"].add(card["pipe_name"])
        out = []
        for x in batches:
            agg = by_batch.get(x["batch_id"], {"active": 0, "removed": 0, "pipes": set()})
            rec = dict(x)
            rec["cards_active"] = agg["active"]
            rec["cards_removed"] = agg["removed"]
            rec["pipe_names"] = sorted(agg["pipes"])
            out.append(rec)
        return out

    def list_cards(self, batch_id: str, *, status: Optional[str] = STATUS_ACTIVE) -> List[Dict[str, Any]]:
        with self.db.engine.connect() as conn:
            rows = self._cards(conn, batch_id)
        if status:
            rows = [r for r in rows if (r.get("status") or STATUS_ACTIVE) == status]
        return [{k: v for k, v in r.items() if k != "id"} for r in rows]

    def mark_cards_removed(self, batch_id: str, card_ids: Set[str]) -> bool:
        """Mark card rows removed; end the batch when none stay active.
        Returns True when the batch was ended."""
        from sqlalchemy import update

        wanted = {str(x) for x in card_ids}
        b, c = self.db.batches, self.db.cards
        with _LOCK, self.db.engine.begin() as conn:
            remove_ids, remaining = [], 0
            for r in self._cards(conn, batch_id):
                if (r.get("status") or STATUS_ACTIVE) != STATUS_ACTIVE:
                    continue
                if str(r.get("card_id")) in wanted:
                    remove_ids.append(r["id"])
                else:
                    remaining += 1
            if remove_ids:
                conn.execute(update(c).where(c.c.id.in_(remove_ids)).values(status=STATUS_REMOVED))
            if remaining == 0:
                res = conn.execute(
                    update(b)
                    .where(b.c.batch_id == batch_id)
                    .where((b.c.status == STATUS_ACTIVE) | (b.c.status == ""))
                    .values(status=STATUS_ENDED)
                )
                return bool(res.rowcount)
        return False


def build_db_stores(url: Optional[str], *, ssl_ca: Optional[str] = None):
    """(DbAuditSink, DbCoverStore), or (None, None) if not configured or the
    database can't be reached. Never raises: the app then falls back to the
    Google Sheet, or to this server's local history."""
    if not url:
        return None, None
    try:
        db = Database(url, ssl_ca=ssl_ca)
        with db.engine.connect():
            pass
        log.info("Shared database connected: %s", db.describe())
        return DbAuditSink(db), DbCoverStore(db)
    except Exception as exc:  # noqa: BLE001 - never block app start
        # The driver's own message (e.g. "Can't connect to MySQL server on
        # 'host'"), which never includes the password.
        reason = str(getattr(exc, "orig", None) or exc).splitlines()[0][:200]
        log.warning("Could not connect to the shared database, falling back: %s", reason)
        return None, None
