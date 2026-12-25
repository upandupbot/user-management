"""Background jobs kept in the database, and the worker loop that runs them.

Changes (an Apply, an undo, a Ziflow run) used to run inside the web
request or in a thread of the one gunicorn worker, with their state in that
process's memory. A restart lost them, and the app could only run one
worker. Now:

- The web app saves a scan's plan (``job_plans``) and, on Apply, adds a row
  to ``jobs`` and returns its id at once.
- A worker (``python -m swap_assignee.worker``, or a thread inside the web
  app on a laptop) claims the job and runs it, writing one ``job_items``
  row per card or Ziflow stage as it goes.
- The page polls the job. Closing the page doesn't stop it.
- If the worker stops mid-job, the job's heartbeat goes stale and the next
  worker puts it back in the queue. Items already done are skipped, so the
  job carries on from the first card it hadn't finished.

Claiming is a conditional UPDATE (``WHERE status = 'queued'``) whose row
count says who won, so it works the same on MySQL and SQLite and any number
of workers can share the queue. Each claim has its own token: a worker whose
job was given to another one notices and stops.

Jobs belong to a named ``queue``, one per copy of the app, so a staging or
laptop copy pointed at the live database can never run live jobs.

The app's database login can SELECT, INSERT, UPDATE and CREATE but not
DELETE, so nothing here deletes rows: an expired plan has its payload
emptied, and finished jobs stay as a record.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

log = logging.getLogger("swap_assignee.jobs")

JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_CANCELLED = "cancelled"
JOB_FAILED = "failed"
_PLACEHOLDER = "cancel-pending"   # a cancel that arrived before its job
FINISHED = (JOB_DONE, JOB_CANCELLED, JOB_FAILED)

HEARTBEAT_SECONDS = 20
STALE_AFTER_SECONDS = 180      # no heartbeat for this long: the worker died
MAX_ATTEMPTS = 3               # a job that kills its worker 3 times is stopped
UNSEEN_DAYS = 7                # how long a finished, unseen job stays in the bell

_MYSQL = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_unicode_ci"}


class JobInterrupted(Exception):
    """The worker is shutting down; the job goes back in the queue."""


class JobLost(Exception):
    """Another worker has taken this job over; stop without touching it."""


def _retry(fn: Callable[[], Any], tries: int = 4) -> Any:
    """Run a database call again after a short database hiccup."""
    from sqlalchemy.exc import OperationalError

    for i in range(tries):
        try:
            return fn()
        except OperationalError:
            if i == tries - 1:
                raise
            time.sleep(0.5 * 2 ** i)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _epoch(dt: Optional[datetime]) -> Optional[float]:
    return dt.replace(tzinfo=timezone.utc).timestamp() if dt else None


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), default=str)


def _loads(text: Optional[str], default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except ValueError:
        return default


def job_tables(metadata):
    from sqlalchemy import Column, DateTime, Index, Integer, String, Table, Text, UniqueConstraint
    from sqlalchemy.dialects import mysql

    long_text = Text().with_variant(mysql.LONGTEXT(), "mysql")   # plans can pass 64 KB
    plans = Table(
        "job_plans", metadata,
        Column("token", String(64), primary_key=True),
        Column("kind", String(20), nullable=False, default=""),
        Column("operator_email", String(255), nullable=False, default=""),
        Column("created_at", DateTime, nullable=False),
        Column("expires_at", DateTime, nullable=False),
        Column("version", Integer, nullable=False, default=0),
        Column("payload", long_text, nullable=False, default=""),
        **_MYSQL,
    )
    jobs = Table(
        "jobs", metadata,
        Column("id", String(32), primary_key=True),
        Column("queue", String(100), nullable=False, default=""),
        Column("kind", String(20), nullable=False, default=""),
        Column("status", String(20), nullable=False, default=JOB_QUEUED),
        Column("operator_email", String(255), nullable=False, default=""),
        Column("client_ref", String(64), nullable=False, default=""),
        Column("plan_token", String(64), nullable=False, default=""),
        Column("retry_of", String(32), nullable=False, default=""),
        Column("label", String(255), nullable=False, default=""),
        Column("total", Integer, nullable=False, default=0),
        Column("created_at", DateTime, nullable=False),
        Column("started_at", DateTime, nullable=True),
        Column("finished_at", DateTime, nullable=True),
        Column("heartbeat_at", DateTime, nullable=True),
        Column("cancel_requested", Integer, nullable=False, default=0),
        Column("attempts", Integer, nullable=False, default=0),
        Column("claimed_by", String(100), nullable=False, default=""),
        Column("seen", Integer, nullable=False, default=0),
        Column("params", long_text, nullable=False, default=""),
        Column("result", long_text, nullable=False, default=""),
        Index("ix_jobs_status", "status"),
        Index("ix_jobs_operator", "operator_email"),
        Index("ix_jobs_client_ref", "client_ref"),
        **_MYSQL,
    )
    items = Table(
        "job_items", metadata,
        Column("id", Integer, primary_key=True, autoincrement=True),
        Column("job_id", String(32), nullable=False),
        Column("item_key", String(255), nullable=False),
        Column("result", String(20), nullable=False, default=""),
        Column("payload", long_text, nullable=False, default=""),
        Column("created_at", DateTime, nullable=False),
        UniqueConstraint("job_id", "item_key", name="uq_job_items_job_key"),
        Index("ix_job_items_job", "job_id"),
        **_MYSQL,
    )
    workers = Table(
        "job_workers", metadata,
        Column("worker_id", String(100), primary_key=True),
        Column("queue", String(100), nullable=False, default=""),
        Column("started_at", DateTime, nullable=False),
        Column("seen_at", DateTime, nullable=False),
        **_MYSQL,
    )
    return plans, jobs, items, workers


class JobStore:
    """Plans, jobs and their items in one database (MySQL live, SQLite on a
    laptop and in tests). Safe to share between threads and processes."""

    def __init__(self, engine, *, queue: str = "default") -> None:
        from sqlalchemy import MetaData

        self.engine = engine
        self.queue = queue[:100]
        self.metadata = MetaData()
        self.plans, self.jobs, self.job_items, self.workers = job_tables(self.metadata)
        try:
            self.metadata.create_all(engine)
        except Exception:  # noqa: BLE001 - the web app and worker starting together both create them
            time.sleep(1)
            self.metadata.create_all(engine)
        self._wake: List[Callable[[], None]] = []

    # ---------- construction ----------
    @classmethod
    def from_file(cls, path, *, queue: str = "default") -> "JobStore":
        """A SQLite file on this machine, when no shared database is set up."""
        from pathlib import Path

        from sqlalchemy import create_engine

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        return cls(create_engine(f"sqlite:///{path.as_posix()}", future=True,
                                 connect_args={"check_same_thread": False, "timeout": 30}), queue=queue)

    def on_enqueue(self, fn: Callable[[], None]) -> None:
        """Call ``fn`` when a job is added (wakes a worker in this process)."""
        self._wake.append(fn)

    def describe(self) -> str:
        u = self.engine.url
        return f"{u.get_backend_name()} {u.host or ''}/{u.database or ''}".strip()

    # ---------- plans ----------
    def put_plan(self, kind: str, payload: Dict[str, Any], *, ttl_seconds: int,
                 operator_email: str = "", token: str = "") -> str:
        token = token or secrets.token_urlsafe(16)
        now = utcnow()
        with self.engine.begin() as conn:
            conn.execute(self.plans.insert().values(
                token=token, kind=kind, operator_email=operator_email or "", created_at=now,
                expires_at=now + timedelta(seconds=ttl_seconds), version=0, payload=_dumps(payload)))
        self.prune_plans()
        return token

    def get_plan(self, token: str) -> Optional[Dict[str, Any]]:
        """The plan's payload, or None if unknown, expired or used up."""
        if not token:
            return None
        with self.engine.connect() as conn:
            row = conn.execute(self.plans.select().where(self.plans.c.token == str(token))).mappings().first()
        if row is None or not row["payload"] or row["expires_at"] < utcnow():
            return None
        return _loads(row["payload"])

    def update_plan(self, token: str, fn: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]], *,
                    extend_seconds: Optional[int] = None, revive: bool = False) -> Optional[Dict[str, Any]]:
        """Change a plan safely when two requests race: ``fn`` gets the
        current payload and returns the new one (None empties it). Returns
        what ``fn`` returned, or None if the plan is gone. ``revive`` lets
        ``fn`` run on a used-up plan (``{}``), to give cancelled cards back."""
        from sqlalchemy import and_

        for _ in range(8):
            with self.engine.connect() as conn:
                row = conn.execute(self.plans.select().where(self.plans.c.token == str(token))).mappings().first()
            if row is None:
                return None
            expired = row["expires_at"] < utcnow()
            if (not row["payload"] or expired) and not revive:
                return None
            current = _loads(row["payload"], {}) if not expired else {}
            new = fn(dict(current))
            values: Dict[str, Any] = {"version": row["version"] + 1, "payload": _dumps(new) if new else ""}
            if extend_seconds:
                values["expires_at"] = utcnow() + timedelta(seconds=extend_seconds)
            with self.engine.begin() as conn:
                res = conn.execute(self.plans.update().where(and_(
                    self.plans.c.token == str(token), self.plans.c.version == row["version"])).values(**values))
            if res.rowcount == 1:
                return new
            time.sleep(0.02)
        raise RuntimeError("The plan kept changing; try again.")

    def prune_plans(self) -> None:
        """Empty expired plans (the login can't delete rows)."""
        try:
            with self.engine.begin() as conn:
                conn.execute(self.plans.update().where(
                    (self.plans.c.expires_at < utcnow()) & (self.plans.c.payload != "")).values(payload=""))
        except Exception:  # noqa: BLE001 - housekeeping only
            log.exception("pruning expired plans failed")

    # ---------- jobs ----------
    def enqueue(self, kind: str, params: Dict[str, Any], *, operator_email: str, total: int,
                label: str = "", client_ref: str = "", plan_token: str = "", retry_of: str = "") -> str:
        job_id = secrets.token_hex(6)
        cancel = 1 if client_ref and self._take_placeholder(client_ref) else 0
        with self.engine.begin() as conn:
            conn.execute(self.jobs.insert().values(
                id=job_id, queue=self.queue, kind=kind, status=JOB_QUEUED, operator_email=operator_email or "",
                client_ref=client_ref or "", plan_token=plan_token or "", retry_of=retry_of or "",
                label=(label or "")[:255], total=int(total), created_at=utcnow(), cancel_requested=cancel,
                attempts=0, claimed_by="", seen=0, params=_dumps(params), result=""))
        for fn in list(self._wake):
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("waking the worker failed")
        return job_id

    def _take_placeholder(self, client_ref: str) -> bool:
        with self.engine.begin() as conn:
            res = conn.execute(self.jobs.update().where(
                (self.jobs.c.client_ref == client_ref) & (self.jobs.c.status == _PLACEHOLDER)
            ).values(status=JOB_CANCELLED, finished_at=utcnow()))
        return res.rowcount > 0

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        if not job_id:
            return None
        with self.engine.connect() as conn:
            row = conn.execute(self.jobs.select().where(self.jobs.c.id == str(job_id))).mappings().first()
        return self._job(row) if row is not None and row["status"] != _PLACEHOLDER else None

    def by_ref(self, client_ref: str, operator_email: str) -> Optional[Dict[str, Any]]:
        """The job a page already added under its own id, so sending the
        same Apply twice (a lost reply, a Retry) finds the first one."""
        if not client_ref:
            return None
        with self.engine.connect() as conn:
            row = conn.execute(self.jobs.select().where(
                (self.jobs.c.client_ref == client_ref) & (self.jobs.c.operator_email == operator_email)
                & (self.jobs.c.queue == self.queue) & (self.jobs.c.kind != ""))).mappings().first()
        return self._job(row) if row is not None else None

    def has_unfinished(self) -> bool:
        with self.engine.connect() as conn:
            return conn.execute(self.jobs.select().where(
                (self.jobs.c.queue == self.queue)
                & self.jobs.c.status.in_((JOB_QUEUED, JOB_RUNNING))).limit(1)).first() is not None

    def _job(self, row) -> Dict[str, Any]:
        job = dict(row)
        job["params"] = _loads(row["params"], {})
        job["result"] = _loads(row["result"], {})
        for k in ("created_at", "started_at", "finished_at", "heartbeat_at"):
            job[k] = _epoch(row[k])
        return job

    def claim(self, worker_id: str) -> Optional[Dict[str, Any]]:
        """Take the oldest queued job, or None. Safe with many workers."""
        from sqlalchemy import select

        with self.engine.connect() as conn:
            ids = [r[0] for r in conn.execute(
                select(self.jobs.c.id).where(
                    (self.jobs.c.queue == self.queue) & (self.jobs.c.status == JOB_QUEUED))
                .order_by(self.jobs.c.created_at).limit(5))]
        for job_id in ids:
            now = utcnow()
            claim_token = f"{worker_id[:80]}#{secrets.token_hex(4)}"
            with self.engine.begin() as conn:
                res = conn.execute(self.jobs.update().where(
                    (self.jobs.c.id == job_id) & (self.jobs.c.status == JOB_QUEUED)
                ).values(status=JOB_RUNNING, claimed_by=claim_token, heartbeat_at=now,
                         attempts=self.jobs.c.attempts + 1))
                if res.rowcount == 1:
                    conn.execute(self.jobs.update().where(
                        (self.jobs.c.id == job_id) & (self.jobs.c.started_at.is_(None))).values(started_at=now))
            if res.rowcount == 1:
                return self.get(job_id)
        return None

    def heartbeat(self, claims: Iterable[str]) -> None:
        claims = list(claims)
        if not claims:
            return
        with self.engine.begin() as conn:
            conn.execute(self.jobs.update().where(
                self.jobs.c.claimed_by.in_(claims) & (self.jobs.c.status == JOB_RUNNING)
            ).values(heartbeat_at=utcnow()))

    def release(self, job: Dict[str, Any]) -> None:
        """Put a job back because its worker is shutting down. Doesn't
        count as a failed try."""
        with self.engine.begin() as conn:
            conn.execute(self.jobs.update().where(
                (self.jobs.c.id == job["id"]) & (self.jobs.c.claimed_by == job["claimed_by"])
                & (self.jobs.c.status == JOB_RUNNING)
            ).values(status=JOB_QUEUED, claimed_by="", attempts=self.jobs.c.attempts - 1))

    def add_item(self, job_id: str, key: str, result: str, payload: Dict[str, Any]) -> bool:
        """Record one card or stage. False if it was already recorded."""
        from sqlalchemy.exc import IntegrityError

        try:
            with self.engine.begin() as conn:
                conn.execute(self.job_items.insert().values(
                    job_id=str(job_id), item_key=str(key)[:255], result=str(result or "")[:20],
                    payload=_dumps(payload), created_at=utcnow()))
            return True
        except IntegrityError:
            return False

    def items(self, job_id: str) -> List[Dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(self.job_items.select().where(self.job_items.c.job_id == str(job_id))
                                .order_by(self.job_items.c.id)).mappings().all()
        return [{"key": r["item_key"], "result": r["result"], **_loads(r["payload"], {})} for r in rows]

    def count_items(self, job_id: str) -> int:
        from sqlalchemy import func, select

        with self.engine.connect() as conn:
            return int(conn.execute(select(func.count()).select_from(self.job_items)
                                    .where(self.job_items.c.job_id == str(job_id))).scalar() or 0)

    def set_result(self, job_id: str, result: Dict[str, Any]) -> None:
        """Save part of the result before the job ends, e.g. a marker that a
        one-off step (saving for undo) is done, so a resumed job skips it."""
        with self.engine.begin() as conn:
            conn.execute(self.jobs.update().where(self.jobs.c.id == str(job_id)).values(result=_dumps(result)))

    def finish(self, job: Dict[str, Any], status: str, result: Dict[str, Any]) -> None:
        with self.engine.begin() as conn:
            conn.execute(self.jobs.update().where(
                (self.jobs.c.id == job["id"]) & (self.jobs.c.claimed_by == job["claimed_by"])
            ).values(status=status, finished_at=utcnow(), result=_dumps(result)))

    def request_cancel(self, job_id: str) -> bool:
        with self.engine.begin() as conn:
            res = conn.execute(self.jobs.update().where(
                (self.jobs.c.id == str(job_id)) & self.jobs.c.status.in_((JOB_QUEUED, JOB_RUNNING))
            ).values(cancel_requested=1))
        return res.rowcount > 0

    def cancel_by_ref(self, client_ref: str, operator_email: str) -> bool:
        """Cancel the job the page knows by its own id. If the job hasn't
        been added yet (the click beat the request), leave a placeholder so
        it starts cancelled. Returns True if a running job was flagged."""
        with self.engine.begin() as conn:
            mine = self.jobs.c.client_ref == client_ref
            if operator_email:  # empty only in local no-password mode
                mine = mine & (self.jobs.c.operator_email == operator_email)
            res = conn.execute(self.jobs.update().where(
                mine & self.jobs.c.status.in_((JOB_QUEUED, JOB_RUNNING))).values(cancel_requested=1))
            if res.rowcount:
                return True
            known = conn.execute(self.jobs.select().where(self.jobs.c.client_ref == client_ref)).first()
            if known is None:
                conn.execute(self.jobs.insert().values(
                    id=secrets.token_hex(6), queue=self.queue, kind="", status=_PLACEHOLDER,
                    operator_email=operator_email or "",
                    client_ref=client_ref, created_at=utcnow(), cancel_requested=1, params="", result=""))
        return False

    def claim_state(self, job_id: str) -> tuple:
        """(cancel requested, current claim token) for a running job."""
        from sqlalchemy import select

        with self.engine.connect() as conn:
            row = conn.execute(select(self.jobs.c.cancel_requested, self.jobs.c.claimed_by)
                               .where(self.jobs.c.id == str(job_id))).first()
        return (bool(row[0]), row[1]) if row else (False, "")

    def recover_stale(self, *, stale_seconds: int = STALE_AFTER_SECONDS) -> List[str]:
        """Put jobs whose worker stopped back in the queue (or stop them
        after ``MAX_ATTEMPTS``). Returns the ids put back."""
        cutoff = utcnow() - timedelta(seconds=stale_seconds)
        with self.engine.connect() as conn:
            rows = conn.execute(self.jobs.select().where(
                (self.jobs.c.queue == self.queue) & (self.jobs.c.status == JOB_RUNNING)
                & (self.jobs.c.heartbeat_at < cutoff))).mappings().all()
        requeued = []
        for row in rows:
            give_up = row["attempts"] >= MAX_ATTEMPTS
            values: Dict[str, Any] = {"status": JOB_QUEUED, "claimed_by": ""}
            if give_up:
                result = _loads(row["result"], {}) or {}
                result["error"] = (f"Stopped after {row['attempts']} tries: the worker kept stopping "
                                   "part-way. Cards already changed are in History.")
                values = {"status": JOB_FAILED, "finished_at": utcnow(), "result": _dumps(result)}
            with self.engine.begin() as conn:
                res = conn.execute(self.jobs.update().where(
                    (self.jobs.c.id == row["id"]) & (self.jobs.c.status == JOB_RUNNING)
                    & (self.jobs.c.heartbeat_at < cutoff)).values(**values))
            if res.rowcount and not give_up:
                requeued.append(row["id"])
                log.warning("job %s (%s) had stopped part-way; queued again to carry on", row["id"], row["kind"])
            elif res.rowcount:
                log.error("job %s (%s) stopped after %d tries", row["id"], row["kind"], row["attempts"])
        if requeued:
            for fn in list(self._wake):
                fn()
        return requeued

    def active_for(self, operator_email: str) -> List[Dict[str, Any]]:
        """The viewer's jobs still going, plus finished ones they haven't seen."""
        since = utcnow() - timedelta(days=UNSEEN_DAYS)
        with self.engine.connect() as conn:
            rows = conn.execute(self.jobs.select().where(
                (self.jobs.c.queue == self.queue) & (self.jobs.c.operator_email == operator_email)
                & (self.jobs.c.created_at >= since)
                & (self.jobs.c.status.in_((JOB_QUEUED, JOB_RUNNING))
                   | (self.jobs.c.status.in_(FINISHED) & (self.jobs.c.seen == 0)))
            ).order_by(self.jobs.c.created_at)).mappings().all()
        return [self._job(r) for r in rows if r["kind"]]

    def mark_seen(self, job_id: str, operator_email: str) -> bool:
        with self.engine.begin() as conn:
            res = conn.execute(self.jobs.update().where(
                (self.jobs.c.id == str(job_id)) & (self.jobs.c.operator_email == operator_email)
            ).values(seen=1))
        return res.rowcount > 0

    # ---------- workers ----------
    def worker_seen(self, worker_id: str) -> None:
        now = utcnow()
        with self.engine.begin() as conn:
            res = conn.execute(self.workers.update().where(self.workers.c.worker_id == worker_id[:100])
                               .values(seen_at=now))
            if not res.rowcount:
                conn.execute(self.workers.insert().values(worker_id=worker_id[:100], queue=self.queue,
                                                          started_at=now, seen_at=now))

    def worker_age_seconds(self) -> Optional[float]:
        """Seconds since a worker for this queue last checked in, or None."""
        from sqlalchemy import func, select

        with self.engine.connect() as conn:
            last = conn.execute(select(func.max(self.workers.c.seen_at))
                                .where(self.workers.c.queue == self.queue)).scalar()
        return (utcnow() - last).total_seconds() if last else None


class JobControl:
    """What a handler uses while it runs one job."""

    def __init__(self, store: JobStore, job: Dict[str, Any],
                 stopping: Callable[[], bool] = lambda: False) -> None:
        self.store = store
        self.job = job
        self.done: Dict[str, Dict[str, Any]] = {i["key"]: i for i in store.items(job["id"])}
        self._stopping = stopping
        self._cancelled = False

    def add_item(self, key: str, result: str, payload: Dict[str, Any]) -> None:
        _retry(lambda: self.store.add_item(self.job["id"], key, result, payload))
        self.done[key] = {"key": key, "result": result, **payload}

    def cancelled(self) -> bool:
        """Call before each card or stage. True if the user cancelled.
        Raises if this worker should stop: it's shutting down, or the job
        has been given to another worker."""
        if self._stopping():
            raise JobInterrupted()
        cancel, claim = _retry(lambda: self.store.claim_state(self.job["id"]))
        if claim != self.job["claimed_by"]:
            raise JobLost()
        self._cancelled = self._cancelled or cancel
        return self._cancelled

    @property
    def was_cancelled(self) -> bool:
        return self._cancelled

    def save_result(self, partial: Dict[str, Any]) -> None:
        merged = dict(self.job.get("result") or {})
        merged.update(partial)
        self.job["result"] = merged
        self.store.set_result(self.job["id"], merged)


Handler = Callable[[Dict[str, Any], JobControl], Dict[str, Any]]


class JobRunner:
    """Claims jobs and runs their handlers. ``run_forever`` in the worker
    process; ``start_when_needed`` runs the same loop in threads of the web
    app (a laptop, tests)."""

    def __init__(self, store: JobStore, handlers: Dict[str, Handler], *, worker_id: str = "",
                 concurrency: int = 1, poll_seconds: float = 1.0) -> None:
        self.store = store
        self.handlers = handlers
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self.concurrency = max(1, int(concurrency))
        self.poll_seconds = poll_seconds
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._running: set = set()
        self._lock = threading.Lock()
        self._threads: List[threading.Thread] = []
        store.on_enqueue(self._wake.set)

    def run_job(self, job: Dict[str, Any]) -> None:
        from sqlalchemy.exc import DBAPIError

        handler = self.handlers.get(job["kind"])
        with self._lock:
            self._running.add(job["claimed_by"])
        try:
            if handler is None:
                self.store.finish(job, JOB_FAILED, {"error": f"No handler for job kind {job['kind']!r}."})
                return
            ctl = JobControl(self.store, job, self._stop.is_set)
            try:
                result = handler(job, ctl) or {}
            except JobInterrupted:
                self.store.release(job)
                log.info("job %s (%s) handed back: the worker is stopping", job["id"], job["kind"])
                return
            except JobLost:
                log.warning("job %s (%s) was taken over by another worker", job["id"], job["kind"])
                return
            except DBAPIError:
                # The database is away: leave the job as it is. Its
                # heartbeat goes stale and it's picked up again later.
                log.exception("job %s (%s) lost the database part-way", job["id"], job["kind"])
                return
            except Exception as exc:  # noqa: BLE001 - one job must not stop the worker
                log.exception("job %s (%s) failed", job["id"], job["kind"])
                self.store.finish(job, JOB_FAILED, {**(job.get("result") or {}), "error": f"Unexpected error: {exc}"})
                return
            status = JOB_FAILED if result.get("error") else JOB_CANCELLED if ctl.was_cancelled else JOB_DONE
            _retry(lambda: self.store.finish(job, status, result))
        finally:
            with self._lock:
                self._running.discard(job["claimed_by"])

    def run_once(self) -> bool:
        """Run one queued job if there is one. True if it ran one."""
        job = self.store.claim(self.worker_id)
        if job is None:
            return False
        self.run_job(job)
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                ran = self.run_once()
            except Exception:  # noqa: BLE001 - e.g. the database blipped
                log.exception("job worker loop error")
                ran = False
            if not ran:
                self._wake.wait(self.poll_seconds)
                self._wake.clear()

    def _housekeeping(self) -> None:
        last_recover = 0.0
        while not self._stop.is_set():
            try:
                with self._lock:
                    running = list(self._running)
                self.store.heartbeat(running)
                self.store.worker_seen(self.worker_id)
                if time.time() - last_recover > 60:
                    last_recover = time.time()
                    self.store.recover_stale()
                    self.store.prune_plans()
            except Exception:  # noqa: BLE001
                log.exception("job worker housekeeping error")
            self._stop.wait(HEARTBEAT_SECONDS)

    def start(self) -> None:
        with self._lock:
            if self._threads:
                return
            self._stop.clear()
            self._threads = [threading.Thread(target=self._loop, name=f"job-worker-{i}", daemon=True)
                             for i in range(self.concurrency)]
            self._threads.append(threading.Thread(target=self._housekeeping, name="job-housekeeping", daemon=True))
            for t in self._threads:
                t.start()

    def start_when_needed(self) -> None:
        """Inside the web app: start on the first job, or now if an earlier
        run left some unfinished."""
        self.store.on_enqueue(self.start)
        if self.store.has_unfinished():
            self.start()

    def stop(self, timeout: float = 45.0) -> None:
        """Stop after the card or stage in hand; its job is handed back."""
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout)
        self._threads = []

    def request_stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run_forever(self) -> None:
        """Until ``request_stop`` (the worker's SIGTERM handler)."""
        self.start()
        while not self._stop.wait(1.0):
            pass
        self.stop()
