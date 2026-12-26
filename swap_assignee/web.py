"""Web UI for the Pipefy assignee swap.

Local use:
    python -m swap_assignee.web
then open http://127.0.0.1:5000 in a browser.

Hosted use (Render / Fly.io):
    gunicorn -w 1 --threads 8 -b 0.0.0.0:$PORT 'swap_assignee.web:create_app()'
Set SWAP_WEB_PASSWORD to require a shared password + company email before the
UI (and every API route) can be used. Keep a single worker process — the live
log and the sign-in limit live in process memory. Changes run as background
jobs (jobs.py), here or in a separate worker (worker.py).

This is a thin wrapper around the same functions the CLI uses
(`_resolve_users`, `discover_assignee_fields`, `iter_cards`, `plan_card`,
`execute_plan`).
"""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import html
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional

try:
    from flask import Flask, jsonify, request, session, Response
    from werkzeug.middleware.proxy_fix import ProxyFix
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "Flask is required for the web UI. Install with: pip install -r requirements.txt"
    ) from exc

from .card_iterator import (
    discover_assignee_fields,
    fetch_active_phases,
    fetch_card,
    iter_cards,
    iter_cards_by_title,
    iter_cards_fast_union,
    probe_card_level_assignee,
    probe_field_value,
)
from .cli import _resolve_users  # reuse exactly the CLI's resolution flow
from .config import load_config, mask_secret
from .papertrail_logger import activity, attach_papertrail
from .pipefy_client import PipefyClient
from .swap_engine import (
    DEFAULT_EXCLUDED_PHASES,
    card_older_than,
    card_plan_from_dict,
    card_plan_to_dict,
    execute_plan,
    is_review_task_card,
    plan_assign_card,
    plan_card,
    plan_remove_card,
)
from .user_resolver import (
    UserResolutionError,
    fetch_org_users,
    fetch_pipe_context,
    resolve_user,
)
from .history_groups import change_mode, client_match_text, group_changes, person_label as _person_label
from .audit import (
    ALLOWED_EMAIL_DOMAINS,
    AUDIT_COLUMNS,
    AuditStore,
    email_domain,
    is_allowed_email,
    _record_epoch,
    default_store_path,
    normalize_email,
    record_swap,
)
from .sheets_sink import build_sheet_sink
from .cover_store import build_cover_store
from .db_store import build_db_stores
from . import ziflow_runs
from .jobs import FINISHED, JOB_QUEUED, JobControl, JobRunner, JobStore
from .ziflow_client import build_ziflow_client, proof_card_id
from .ziflow_plan import (
    KIND_ADD,
    KIND_REMOVE,
    fetch_card_boards,
    plan_reviewer_add,
    plan_reviewer_remove,
    plan_reviewer_swap,
)


log = logging.getLogger("swap_assignee.web")

USER_MANAGEMENT_PREFIX = "/user-management"
_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9_-]+)+$")


def url_prefix_from_env() -> str:
    """The path the app is served under, from SWAP_URL_PREFIX.

    Defaults to /user-management (the live site). A staging copy sets e.g.
    SWAP_URL_PREFIX=/user-management-staging. Only letters, digits, "-",
    "_" and "/" are allowed, because the value is written into the page.
    """
    raw = (os.environ.get("SWAP_URL_PREFIX") or USER_MANAGEMENT_PREFIX).strip()
    prefix = "/" + raw.strip("/")
    if not _PREFIX_RE.match(prefix):
        raise SystemExit(f"SWAP_URL_PREFIX {raw!r} is not a simple path like /user-management")
    return prefix


def pipes_from_env() -> Optional[List[Dict[str, str]]]:
    """Board list override from SWAP_PIPES, or None to use KNOWN_PIPES.

    Format: comma-separated "<pipe id>:<name>" pairs, e.g.
    SWAP_PIPES=306999999:Staging test pipe. A staging copy sets this to a
    test pipe so it can never touch the real boards; when it's set, the
    server also refuses requests for any other pipe.
    """
    raw = (os.environ.get("SWAP_PIPES") or "").strip()
    if not raw:
        return None
    pipes: List[Dict[str, str]] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        pid, sep, name = part.partition(":")
        pid, name = pid.strip(), name.strip()
        if not sep or not pid.isdigit() or not name:
            raise SystemExit(f"SWAP_PIPES entry {part!r} must look like 306999999:Pipe name")
        pipes.append({"id": pid, "name": name})
    if not pipes:
        raise SystemExit("SWAP_PIPES is set but lists no pipes")
    return pipes


def describe_change(operation: str, old_user: str, new_user: str) -> str:
    """Plain words for what an Apply does, e.g. "replace Kate Ndlovu with
    Robyn Seymour" or "add Nate to Standard Bank cards", for activity logs."""
    record = {"operation": operation, "old_user": old_user, "new_user": new_user}
    mode = change_mode(record)
    new = _person_label(new_user, fallback="someone")
    old = _person_label(old_user, fallback="someone")
    if mode == "client":
        return f"add {new} to {client_match_text(record) or 'client'} cards"
    if mode == "coassign":
        return f"add {new} alongside {old}"
    if mode == "undo":
        return f"remove {old} (undo a saved co-assignee addition)"
    return f"replace {old} with {new}"


# Roles that carry over from a job to its child cards on other boards. Same
# field slug on every board (see PIPES.md), so the label is a fallback only.
CRUCIAL_ROLE_FIELDS = {"account_manager_1": "Account Manager", "trafficker": "Traffic Manager"}
_CRUCIAL_ROLE_LABELS = {"account manager": "Account Manager", "traffic manager": "Traffic Manager"}


# People fields the web app never offers or changes:
# - "reviewer": the reviewer on review-task cards, owned by the Ziflow tasking
#   integration (it closes/creates those tasks itself).
# - "blank_assignee": a placeholder field on Creative, not a real role.
# Only these exact fields: real roles such as "Responsible - Reviewer" or
# "Creative internal reviewer(s)" stay available. The CLI is unaffected.
HIDDEN_ROLE_FIELD_IDS = frozenset({"reviewer", "blank_assignee"})
_HIDDEN_ROLE_LABELS = frozenset({"reviewer", "blank_assignee", "blank assignee"})


def is_hidden_role_field(field_id: Any, label: Any = "") -> bool:
    fid = str(field_id or "").strip().lower()
    lab = " ".join(str(label or "").strip().lower().split())
    return fid in HIDDEN_ROLE_FIELD_IDS or lab in _HIDDEN_ROLE_LABELS


def visible_role_fields(fields: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Discovered assignee fields minus the hidden ones."""
    return {fid: m for fid, m in (fields or {}).items()
            if not is_hidden_role_field(fid, (m or {}).get("label"))}


def crucial_roles_in_plan(plan_dict: Dict[str, Any]) -> List[str]:
    """Account Manager / Traffic Manager roles this planned change touches."""
    roles: List[str] = []
    for a in plan_dict.get("actions") or []:
        fid = str(a.get("field_id") or "").strip().lower()
        label = " ".join(str(a.get("field_label") or "").lower().split())
        role = CRUCIAL_ROLE_FIELDS.get(fid) or _CRUCIAL_ROLE_LABELS.get(label)
        if role and role not in roles:
            roles.append(role)
    return roles


def find_unselected_child_boards(
    client: Any,
    card_ids: List[str],
    selected_pipe_ids: set,
    known_pipes: List[Dict[str, str]],
    *,
    batch_size: int = 25,
) -> List[Dict[str, Any]]:
    """Job boards (from `known_pipes`) that hold child cards of `card_ids` but
    weren't selected for the scan. Read-only: one aliased Pipefy query per
    `batch_size` cards. Lookup databases (Agency DB, client Products,
    Divisions...) aren't in `known_pipes`, so they're ignored, and review
    tasks are skipped by label.

    Returns [{"id", "name", "jobs": <parent jobs with children there>,
    "cards": <child cards there>}], largest first.
    """
    names = {str(p["id"]): p["name"] for p in known_pipes}
    selected = {str(x) for x in selected_pipe_ids}
    ids = [str(c) for c in card_ids if str(c).isdigit()]
    jobs_by_pipe: Dict[str, set] = {}
    cards_by_pipe: Dict[str, set] = {}
    for start in range(0, len(ids), batch_size):
        chunk = ids[start:start + batch_size]
        parts = [
            f'c{i}: card(id: "{cid}") {{ id child_relations {{ cards {{ id pipe {{ id }} labels {{ name }} }} }} }}'
            for i, cid in enumerate(chunk)
        ]
        data = client.execute("query { " + " ".join(parts) + " }") or {}
        for i, cid in enumerate(chunk):
            card = data.get(f"c{i}") or {}
            for rel in card.get("child_relations") or []:
                for child in rel.get("cards") or []:
                    pid = str(((child.get("pipe") or {}).get("id")) or "")
                    if pid not in names or pid in selected:
                        continue
                    labels = {str((lab or {}).get("name") or "").strip().lower() for lab in child.get("labels") or []}
                    if "review task" in labels:
                        continue
                    jobs_by_pipe.setdefault(pid, set()).add(cid)
                    cards_by_pipe.setdefault(pid, set()).add(str(child.get("id")))
    boards = [
        {"id": pid, "name": names[pid], "jobs": len(jobs), "cards": len(cards_by_pipe.get(pid, ()))}
        for pid, jobs in jobs_by_pipe.items()
    ]
    boards.sort(key=lambda b: (-b["jobs"], b["name"]))
    return boards


def _action_roles(plan_dict: Dict[str, Any]) -> str:
    roles: List[str] = []
    for a in plan_dict.get("actions") or []:
        role = "Card assignee" if a.get("scope") == "card" else (a.get("field_label") or "")
        if role and role not in roles:
            roles.append(role)
    return ", ".join(roles) or "no roles"


def session_cookie_name(prefix: str) -> str:
    """One cookie per copy of the app: /user-management -> user_management_session
    (unchanged for the live site), /user-management-staging ->
    user_management_staging_session, so live and staging sign-ins on the
    same host never overwrite each other."""
    return prefix.strip("/").replace("-", "_").replace("/", "_") + "_session"


class UserManagementPrefixMiddleware:
    """Mount the Flask app below its URL prefix for reverse-proxy hosting.

    nginx forwards the full path (e.g. /user-management/api/session); this
    moves the prefix into SCRIPT_NAME so Flask routes stay unprefixed.
    Unprefixed paths remain accepted for local development and tests.
    """

    def __init__(self, app, prefix: str = USER_MANAGEMENT_PREFIX):
        self.app = app
        self.prefix = prefix

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path == self.prefix or path.startswith(self.prefix + "/"):
            environ["SCRIPT_NAME"] = self.prefix
            environ["PATH_INFO"] = path[len(self.prefix):] or "/"
        return self.app(environ, start_response)


def running_version() -> str:
    """The short commit of the code in this folder, "" when it isn't a git
    checkout. Read at start, so it's the version running, not one pulled
    since."""
    try:
        out = subprocess.run(
            ["git", "-C", os.path.dirname(os.path.abspath(__file__)), "rev-parse", "--short=7", "HEAD"],
            capture_output=True, text=True, timeout=5, check=True)
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def render_index_html(prefix: str, env_label: str = "", version: str = "") -> str:
    """The page with this copy's URL prefix, its version in the footer and,
    for non-live copies, a banner naming the environment (e.g. "Staging")."""
    label = html.escape(env_label.strip())
    banner = (
        f'<div class="env-banner" role="status"><b>{label}</b> &middot; '
        "Not the live tool. Pipefy changes made here are real: only apply to test cards.</div>"
        if label else ""
    )
    return (
        INDEX_HTML
        .replace("__APP_PREFIX__", prefix)
        .replace("__ENV_TITLE__", f"[{label}] " if label else "")
        .replace("__ENV_BANNER__", banner)
        .replace("__VERSION__", f" &middot; Version {html.escape(version)}" if version else "")
    )


# ---------- in-memory log ring for the Developer panel ----------
_LOG_RING: Deque[Dict[str, Any]] = collections.deque(maxlen=500)
_NOTIFICATION_RING: Deque[Dict[str, Any]] = collections.deque(maxlen=100)
_LOG_SEQ = {"n": 0}
_LOG_LOCK = threading.Lock()


def _email_domains_in_text(*values: Any) -> set[str]:
  domains: set[str] = set()
  for value in values:
    domains.update(re.findall(r"[A-Z0-9._%+-]+@([A-Z0-9.-]+\.[A-Z]{2,})", str(value or ""), re.IGNORECASE))
  return {d.casefold() for d in domains}


class _RingHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        with _LOG_LOCK:
            _LOG_SEQ["n"] += 1
            entry = {
                "seq": _LOG_SEQ["n"],
                "ts": record.created,
                "level": record.levelname,
                "logger": record.name,
                "msg": msg,
            }
            _LOG_RING.append(entry)
            optional_dependency_notice = "Google API libraries not installed" in msg
            # Activity lines (sign-ins, applies) go to Papertrail and the live
            # log, not the bell: failed cards already show as change
            # notifications, and a mistyped password isn't a developer alert.
            is_activity = record.name.startswith("swap_assignee.activity")
            if record.levelno >= logging.WARNING and not optional_dependency_notice and not is_activity:
                _NOTIFICATION_RING.append({
                    "id": entry["seq"],
                    "ts": entry["ts"],
                    "kind": "system",
                    "severity": "error" if record.levelno >= logging.ERROR else "warning",
                    "title": "Developer error" if record.levelno >= logging.ERROR else "Developer warning",
                    "message": msg,
                })


def _install_log_capture() -> None:
    """Attach the ring handler once to the swap_assignee logger tree."""
    root = logging.getLogger("swap_assignee")
    for h in root.handlers:
        if isinstance(h, _RingHandler):
            return
    handler = _RingHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)
    if root.level == logging.NOTSET:
        root.setLevel(logging.INFO)

# How long a scan can be applied for. Its plan is kept in the database
# (see jobs.py), so it survives a restart.
_PREVIEW_TTL_SECONDS = 30 * 60  # 30 minutes
# Changes the background worker runs at the same time.
JOB_CONCURRENCY = 3


def _build_job_store(database, url_prefix: str):
    """(JobStore, run jobs in this process?) for this copy of the app.

    ``SWAP_JOB_WORKER=external`` (set in the service file) means a separate
    worker process runs the jobs. Otherwise, or when the shared database
    can't be used, the app runs its own from a queue only it reads: a
    laptop pointed at the live database must never run live jobs."""
    external = (os.environ.get("SWAP_JOB_WORKER") or "").strip().lower() == "external"
    queue = (os.environ.get("SWAP_JOB_QUEUE") or "").strip()
    shared = queue or url_prefix.strip("/") or "user-management"
    own = queue or f"{shared}@{socket.gethostname()}"
    if database is not None:
        try:
            return JobStore(database.engine, queue=shared if external else own), not external
        except Exception as exc:  # noqa: BLE001 - never block app start
            reason = str(getattr(exc, "orig", None) or exc).splitlines()[0][:200]
            log.error("Could not set up background jobs in the shared database: %s", reason)
    path = default_store_path().with_suffix(".jobs.sqlite")
    return JobStore.from_file(path, queue=f"{own}-local"), True


KNOWN_PIPES: List[Dict[str, str]] = [
    {"id": "305705781", "name": "Account Management"},
    {"id": "305709782", "name": "Creative"},
    {"id": "306828440", "name": "Events and Activations"},
    {"id": "305743818", "name": "Media"},
    {"id": "306773031", "name": "PR Management"},
    {"id": "305787071", "name": "Production"},
    {"id": "305766460", "name": "Retail"},
    {"id": "305723961", "name": "Social Community Management"},
    {"id": "305709783", "name": "Strategy"},
]


def _norm_role_label(label: str) -> str:
    """Normalize an assignee-field label into a role key.

    Backend pipes often carry near-duplicate labels for the same human role
    ("Reviewer" in three phases, "Tester(s)" vs "Tester"). The UI shows ONE
    role per key; at scan time the key expands back to every matching field
    in each pipe. Lowercased, whitespace collapsed, trailing "(s)" dropped.
    """
    s = " ".join((label or "").strip().lower().split())
    if s.endswith("(s)"):
        s = s[:-3].strip()
    return s


def _discover_resolve_user(client, pipes: List[Dict[str, str]], user_input: str, org_id_override):
    """Resolve a user org-wide (no specific pipe chosen yet).

    Pipefy user ids are org-global, so one successful resolution works for
    every pipe. We accumulate member pools pipe by pipe (disk-cached) plus
    the org user list, and stop at the first match. Raises
    UserResolutionError if the user is nowhere to be found.
    """
    members_pool: list = []
    org_users: list = []
    org_id = org_id_override
    last_err: Exception | None = None
    for p in pipes:
        try:
            ctx = fetch_pipe_context(client, p["id"])
        except Exception as exc:  # noqa: BLE001 - skip unreachable pipes
            log.warning("discover: could not fetch context for pipe %s: %s", p["id"], exc)
            last_err = exc
            continue
        members_pool.extend(ctx.get("members") or [])
        if not org_id:
            org_id = ctx.get("org_id")
        if org_id and not org_users:
            try:
                org_users = fetch_org_users(client, org_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("discover: could not fetch org users: %s", exc)
        try:
            return resolve_user(user_input, members_pool, org_users)
        except UserResolutionError as exc:
            last_err = exc
    if isinstance(last_err, UserResolutionError):
        raise last_err
    raise UserResolutionError(f"Could not resolve {user_input!r} in any known pipe.")


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>__ENV_TITLE__slipstream · Assignee Swap</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='%23FFFFFF'/%3E%3Ctext x='32' y='50' font-family='Bodoni MT,Didot,Georgia,serif' font-size='52' font-weight='800' text-anchor='middle'%3E%3Ctspan fill='%23F2623A'%3Es%3C/tspan%3E%3Ctspan fill='%23F9BEC0'%3Es%3C/tspan%3E%3C/text%3E%3C/svg%3E">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Bodoni+Moda:ital,wght@0,500;0,700;0,800;0,900;1,500;1,700;1,900&family=Inter:wght@400;500;600;700&display=swap">
  <style>
    :root {
      --bg: #FFFFFF;           /* the site is white-first */
      --surface: #FFFFFF;
      --surface-2: #F4F1ED;    /* warm neutral, like their imagery backdrops */
      --ink: #131211;          /* near-black, Up&Up logo */
      --ink-2: #363330;
      --muted: #8A847C;
      --rule: #E6E2DC;         /* hairline rules — light, airy */
      --border: #E6E2DC;
      --border-strong: #131211;
      --coral: #F2623A;        /* slipstream coral */
      --coral-deep: #C8392B;
      --coral-soft: #FBD3CB;
      --orange: #F2623A;       /* selection accent */
      --blush: #F9BEC0;        /* slipstream blush pink */
      --ok: #2E2B28;           /* success reads calm ink on blush — no traffic-light green */
      --ok-bg: #FBF0EB;
      --warn: #96652F;         /* warm terracotta-tan */
      --warn-bg: #F7EDDD;
      --danger: #C8392B;       /* deep coral — errors stay in the brand family */
      --danger-bg: #F2623A;
      --shadow: 0 24px 64px rgba(20, 18, 16, 0.10);
      --radius: 20px;          /* soft, rounded — like their pill menu */
    }
    * { box-sizing: border-box; }
    html, body { margin: 0; padding: 0; }
    body {
      background: var(--bg);
      color: var(--ink);
      font-family: "Inter", -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      font-size: 14px;
      line-height: 1.55;
      -webkit-font-smoothing: antialiased;
    }
    .serif {
      font-family: "Bodoni Moda", "Bodoni MT", Didot, Georgia, serif;
      font-weight: 800;
      letter-spacing: -0.01em;
    }

    /* ---------- Header ---------- */
    header {
      background: #000;
      padding: 16px 40px 14px;
      border-bottom: 4px solid var(--coral);
    }
    .wrap { max-width: 1140px; margin: 0 auto; }
    .topbar { display: flex; align-items: center; justify-content: flex-start; gap: 20px; flex-wrap: wrap; }
    .brand {
      font-family: "Bodoni Moda", "Bodoni MT", Didot, Georgia, serif;
      font-weight: 800;
      font-size: 30px;
      line-height: 0.95;
      letter-spacing: -0.03em;
      user-select: none;
      color: #fff;
      text-transform: lowercase;
    }
    .brand .b1 { color: var(--coral); }
    .brand .b2 {
      color: #f9bec0;
      font-family: "Inter", -apple-system, "Segoe UI", sans-serif;
      font-weight: 800;
      letter-spacing: -0.05em;
    }
    .brand-lockup { display: flex; flex-direction: column; align-items: flex-end; min-width: 150px; }
    .brand-meta { color: #fff; font-size: 11px; line-height: 1; }
    .brand-meta b { color: #fff; margin-right: 4px; }
    .header-divider { width: 1px; align-self: stretch; background: #fff; opacity: .8; }
    .product-heading { display: flex; flex-direction: column; gap: 2px; margin-right: auto; }
    .product-heading strong { color: #fff; font-size: 24px; line-height: 1.1; }
    .product-heading span { color: var(--coral); font-size: 13px; }
    .header-mark { color: #fff; font-size: 34px; line-height: 1; transform: rotate(180deg); }
    .sub {
      margin: 0;
      color: #fff;
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.22em;
      text-transform: uppercase;
      text-align: right;
      max-width: 280px;
    }
    .sub .dot { color: var(--coral); margin: 0 6px; }
    .header-user { display: flex; flex-direction: column; align-items: flex-end; gap: 2px; font-size: 12px; white-space: nowrap; }
    .header-user b { color: #fff; font-weight: 600; }
    .header-user a { color: var(--coral); cursor: pointer; text-decoration: underline; text-underline-offset: 3px; }
    .notif-wrap { position: relative; margin-left: auto; }
    .notif-button {
      position: relative;
      width: 42px !important; height: 42px !important; min-width: 42px;
      max-width: 42px; flex: 0 0 42px;
      border: 1px solid var(--border);
      border-radius: 50% !important;
      background: var(--surface);
      color: var(--ink);
      cursor: pointer;
      padding: 0 !important;
      font-size: 0;
      line-height: 1;
      letter-spacing: 0;
      text-transform: none;
      display: inline-flex;
      align-items: center;
      justify-content: center;
    }
    .notif-button svg { width: 19px; height: 19px; fill: none; stroke: #111; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; vertical-align: middle; }
    .notif-button:hover { border-color: var(--coral); color: var(--coral); }
    .notif-badge {
      position: absolute; top: -5px; right: -5px;
      min-width: 18px; height: 18px; padding: 0 5px;
      border-radius: 999px; background: var(--coral); color: #fff;
      font-size: 10px; font-weight: 800; line-height: 18px;
    }
    .notif-popover {
      position: absolute; top: calc(100% + 12px); right: 0; z-index: 20;
      width: min(390px, calc(100vw - 32px));
      padding: 16px; border: 1px solid var(--border); border-radius: 16px;
      background: var(--surface); box-shadow: var(--shadow);
    }
    .notif-popover-head { display:flex; align-items:center; gap:10px; margin-bottom:10px; }
    .notif-popover-head strong { font-size: 14px; }
    .notif-popover-head .small { margin-left:auto; }
    .notif-popover .notice-list { max-height: 300px; overflow-y: auto; }
    .notif-popover .notice { grid-template-columns: auto 1fr; }
    .notif-popover .notice > .small { grid-column: 2; }

    /* ---------- mock-up workflow cards ---------- */
    .panel {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 6px;
      box-shadow: none;
      padding: 0;
      margin: 0 0 18px;
      overflow: hidden;
    }
    .panel-head {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 16px 18px;
      margin: 0;
      border-bottom: 1px solid var(--border);
    }
    .panel-head .step {
      width: 26px;
      height: 26px;
      border-radius: 50%;
      flex: none;
      display: flex;
      align-items: center;
      justify-content: center;
      background: var(--coral);
      color: #fff;
      font-family: "Inter", sans-serif;
      font-size: 13px;
      font-style: normal;
      font-weight: 700;
      line-height: 1;
      letter-spacing: 0;
    }
    .panel-head h2 {
      font-size: 17px;
      line-height: 1.2;
      letter-spacing: 0;
      text-transform: none;
    }
    .panel-head .hint {
      margin-left: auto;
      max-width: 280px;
      font-size: 12.5px;
      letter-spacing: 0;
      line-height: 1.4;
      text-transform: none;
    }
    .panel > .operation-picker,
    .panel > .row,
    .panel > .resolved,
    .panel > .col,
    .panel > .actions,
    .panel > .alert,
    .panel > #scanSummary,
    .panel > #pipeGroups,
    .panel > #phasesAlerts,
    .panel > #usersAlerts,
    .panel > #pipesAlerts {
      margin-left: 18px;
      margin-right: 18px;
    }
    .panel > .operation-picker { margin-top: 18px; }
    .panel > .actions { margin-bottom: 18px; }
    .panel > #pipeGroups { margin-bottom: 18px; }

    /* Hero strip — sans-led statement with a serif accent word,
       echoing "CREATIVITY ELEVATES everything" on theupandupgroup.com */
    .hero {
      padding: 72px 40px 56px;
      border-bottom: 1px solid var(--rule);
      background: var(--bg);
    }
    .hero .wrap { display: grid; grid-template-columns: 1fr auto; gap: 40px; align-items: end; }
    .hero h1 {
      margin: 0;
      font-family: "Inter", -apple-system, "Segoe UI", sans-serif;
      font-weight: 800;
      font-size: clamp(48px, 7.5vw, 104px);
      line-height: 0.94;
      letter-spacing: -0.04em;
      text-transform: uppercase;
      color: var(--ink);
    }
    .hero h1 em {
      font-family: "Bodoni Moda", Georgia, serif;
      font-style: normal;
      font-weight: 700;
      letter-spacing: -0.02em;
      color: var(--coral);
    }
    .hero .kicker {
      font-size: 12px;
      font-weight: 600;
      letter-spacing: 0.2em;
      text-transform: uppercase;
      color: var(--ink);
      max-width: 220px;
      text-align: right;
      line-height: 1.5;
      padding-bottom: 6px;
    }
    .hero .kicker .rule { display: block; height: 2px; background: var(--ink); margin-bottom: 12px; width: 56px; margin-left: auto; }

    /* ---------- Layout ---------- */
    main { padding: 0 40px 96px; }
    .panel {
      background: transparent;
      border: 0;
      border-bottom: 1px solid var(--rule);
      border-radius: 0;
      box-shadow: none;
      padding: 36px 0 40px;
      margin: 0;
    }
    .panel:last-of-type { border-bottom: 0; }
    .panel-head {
      display: grid;
      grid-template-columns: 92px 1fr auto;
      align-items: baseline;
      gap: 20px;
      margin-bottom: 24px;
    }
    .panel-head .step {
      font-family: "Bodoni Moda", Georgia, serif;
      font-weight: 900;
      font-style: italic;
      font-size: 72px;
      line-height: 0.8;
      color: var(--coral);
      letter-spacing: -0.04em;
    }
    .panel-head h2 {
      margin: 0;
      font-family: "Inter", -apple-system, "Segoe UI", sans-serif;
      font-weight: 800;
      font-size: 30px;
      line-height: 1;
      color: var(--ink);
      letter-spacing: -0.03em;
      text-transform: uppercase;
    }
    .panel-head .hint {
      font-size: 10.5px;
      font-weight: 600;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.18em;
      text-align: right;
      max-width: 220px;
      line-height: 1.5;
    }

    /* ---------- Form ---------- */
    .row { display: flex; gap: 18px; flex-wrap: wrap; }
    .row > .col { flex: 1 1 240px; min-width: 0; }
    .operation-picker {
      margin-bottom: 24px;
      max-width: 420px;
    }
    .operation-picker label { margin-bottom: 8px; }
    .operation-select-wrap { position: relative; }
    .operation-select-wrap::after {
      content: "↓";
      position: absolute;
      right: 18px;
      top: 50%;
      transform: translateY(-50%);
      color: var(--coral);
      font-size: 16px;
      font-weight: 800;
      pointer-events: none;
    }
    #operationSelect {
      appearance: none;
      padding: 14px 48px 14px 20px;
      border: 1.5px solid var(--coral);
      background: var(--coral-soft);
      color: var(--ink);
      font-weight: 800;
      cursor: pointer;
    }
    #operationSelect:hover { background: #fff; }
    #operationSelect:focus-visible {
      outline: 3px solid var(--coral-soft);
      outline-offset: 3px;
    }
    .operation-description {
      margin: 8px 4px 0;
      color: var(--muted);
      font-size: 12.5px;
      line-height: 1.45;
    }
    label {
      display: block;
      font-size: 10.5px;
      color: var(--ink);
      margin-bottom: 8px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.18em;
    }
    input[type=text], input[type=email], input[type=password], input[type=search], input[type=number], textarea, select {
      width: 100%;
      padding: 13px 20px;
      border: 1px solid var(--ink);
      border-radius: 999px;
      font-size: 14px;
      font-family: inherit;
      background: var(--surface);
      color: var(--ink);
      transition: border-color .12s, box-shadow .12s;
    }
    input:focus, textarea:focus, select:focus {
      outline: none;
      border-color: var(--coral);
      box-shadow: 0 0 0 3px var(--coral-soft);
    }
    textarea { resize: vertical; min-height: 84px; border-radius: 16px; font-family: ui-monospace, "SF Mono", Consolas, monospace; font-size: 12.5px; }

    /* ---------- Buttons — pill-shaped, like the site's floating menu ---------- */
    button {
      cursor: pointer;
      border: 1px solid var(--ink);
      border-radius: 999px;
      padding: 13px 26px;
      font-size: 11.5px;
      font-weight: 700;
      font-family: "Inter", sans-serif;
      text-transform: uppercase;
      letter-spacing: 0.18em;
      background: var(--surface);
      color: var(--ink);
      transition: background .12s, color .12s, border-color .12s, transform .04s;
    }
    button:hover { background: var(--ink); color: var(--bg); }
    button:active { transform: translateY(1px); }
    button.primary {
      background: var(--ink);
      color: var(--bg);
      border-color: var(--ink);
    }
    button.primary:hover { background: var(--coral); color: #fff; border-color: var(--coral); }
    button.ghost { background: transparent; border-color: var(--ink); }
    /* Explicit hover: the transparent background above ties with button:hover
       on specificity and wins on source order, leaving white text on a white
       background. */
    button.ghost:hover { background: var(--ink); color: var(--bg); }
    button.danger {
      background: var(--coral);
      color: #fff;
      border-color: var(--coral);
    }
    button.danger:hover { background: var(--ink); color: var(--bg); border-color: var(--ink); }
    button:disabled { opacity: 0.35; cursor: not-allowed; }
    button:disabled:hover { border-color: var(--ink); background: var(--surface); color: var(--ink); }
    button.primary:disabled:hover { background: var(--ink); color: var(--bg); border-color: var(--ink); }
    button.danger:disabled:hover { background: var(--coral); color: #fff; border-color: var(--coral); }
    button + button { margin-left: 10px; }

    /* Pipe chips — horizontal, wrapping selector replacing the legacy <select> */
    .pipe-chips {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 4px;
    }
    .pipe-chip {
      display: inline-block;
      padding: 8px 14px;
      border: 1px solid var(--border-strong);
      background: var(--surface);
      color: var(--ink);
      font-size: 12px;
      font-weight: 600;
      letter-spacing: 0.04em;
      cursor: pointer;
      user-select: none;
      transition: background .12s, color .12s;
      font-family: inherit;
    }
    .pipe-chip:hover {
      background: var(--coral);
      color: #fff;
      border-color: var(--coral);
    }
    .pipe-chip.active {
      background: var(--ink);
      color: var(--bg);
      border-color: var(--ink);
    }
    .pipe-chip.active:hover { background: var(--coral); color: #fff; border-color: var(--coral); }

    .actions { margin-top: 18px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
    .spinner {
      display: none;
      width: 14px; height: 14px;
      border: 2px solid var(--coral-soft);
      border-top-color: var(--coral);
      border-radius: 50%;
      animation: spin 0.8s linear infinite;
    }
    .spinner.on { display: inline-block; }
    @keyframes spin { to { transform: rotate(360deg); } }

    .badge { display: inline-block; padding: 4px 12px; border-radius: 999px; font-size: 10px; font-weight: 700; letter-spacing: 0.16em; text-transform: uppercase; border: 1px solid currentColor; }
    .badge.ok { background: transparent; color: var(--coral); }
    .badge.warn { background: transparent; color: var(--warn); }

    /* Phase scan strip — compact two-row table so long pipes
       don't produce a 10-line vertical staircase. */
    .phase-strip {
      display: grid;
      grid-template-columns: auto 1fr;
      gap: 6px 14px;
      align-items: baseline;
      margin: 14px 0 4px;
      padding: 10px 14px;
      border: 1px solid var(--border);
      background: var(--surface);
    }
    .phase-strip .ps-label {
      font-size: 10px;
      font-weight: 700;
      letter-spacing: 0.16em;
      text-transform: uppercase;
      color: var(--muted);
      white-space: nowrap;
    }
    .phase-strip .ps-pills {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      min-width: 0;
    }
    .phase-strip .ps-pill {
      display: inline-flex;
      align-items: baseline;
      gap: 6px;
      padding: 3px 8px;
      font-size: 10.5px;
      font-weight: 600;
      letter-spacing: 0.04em;
      border: 1px solid currentColor;
      line-height: 1.3;
      white-space: nowrap;
    }
    .phase-strip .ps-pill.warn { color: var(--warn); }
    .phase-strip .ps-pill.ok { color: var(--ok); }
    .phase-strip .ps-pill .ps-count {
      font-weight: 700;
      opacity: 0.75;
      font-variant-numeric: tabular-nums;
    }
    .badge.err { background: transparent; color: var(--danger); }

    .alert {
      padding: 14px 18px; border-radius: 14px; margin-top: 14px;
      font-size: 13px; border: 1px solid var(--border); border-left-width: 5px;
      font-weight: 500;
    }
    .alert.error { background: var(--danger-bg); border-color: var(--danger); color: var(--danger); }
    .alert.warn  { background: var(--warn-bg); border-color: var(--warn); color: var(--warn); }
    .alert.ok    { background: var(--ok-bg); border-color: var(--coral); color: var(--ink); }

    /* ---------- Resolved users summary ---------- */
    .resolved {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 20px 24px;
      font-size: 13.5px;
    }
    .resolved .label { color: var(--ink); font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.18em; font-weight: 700; }
    .resolved .swap {
      display: flex; align-items: center; gap: 18px; margin-top: 10px;
      flex-wrap: wrap;
    }
    .resolved .user { display: flex; flex-direction: column; }
    .resolved .user b { font-family: "Bodoni Moda", Georgia, serif; font-weight: 700; font-size: 18px; color: var(--ink); letter-spacing: -0.01em; }
    .resolved .user .email { color: var(--muted); font-size: 12px; font-family: ui-monospace, Consolas, monospace; }
    .resolved .arrow { color: var(--coral); font-size: 28px; line-height: 1; font-family: "Bodoni Moda", Georgia, serif; font-style: italic; font-weight: 700; }

    /* ---------- Field list ---------- */
    .field-list {
      max-height: 300px; overflow-y: auto;
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: var(--surface);
      padding: 0;
    }
    .field-list .row-head {
      padding: 8px 14px;
      background: var(--surface-2);
      font-size: 10px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.16em;
      color: var(--muted);
      border-bottom: 1px solid var(--border);
    }
    .field-list .row-item {
      display: flex; align-items: center; gap: 12px;
      padding: 10px 14px;
      border-bottom: 1px solid var(--border);
      cursor: pointer;
    }
    .field-list .row-item:last-child { border-bottom: 0; }
    .field-list .row-item:hover { background: var(--surface-2); }
    .field-list input[type=checkbox] { margin: 0; accent-color: var(--coral); width: 16px; height: 16px; }
    /* Per-card selection checkboxes in the preview/results table use orange so
       they read as a distinct "what will I apply" control, separate from the
       coral scope checkboxes above. */
    .card-pick, #selectAllCards { accent-color: var(--orange); width: 16px; height: 16px; cursor: pointer; }
    .card-pick:disabled { accent-color: var(--muted); cursor: default; }

    /* Preview filter toolbar: text search + per-client / per-phase toggle chips */
    .plan-filters {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px 16px;
      margin: 0 0 10px;
      padding: 10px 12px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 8px;
    }
    .plan-filters input[type=search] {
      flex: 1 1 240px;
      min-width: 180px;
      padding: 8px 16px;
      border: 1px solid var(--border-strong);
      border-radius: 999px;
      background: var(--surface);
      color: var(--ink);
      font-family: inherit;
      font-size: 13px;
    }
    .filter-group { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .fg-label {
      font-size: 10px; text-transform: uppercase; letter-spacing: 0.06em;
      color: var(--muted); font-weight: 700;
    }

    /* Dropdown multiselect filters (Client / Phase) */
    .filter-dd { position: relative; }
    .filter-dd-btn {
      display: inline-flex; align-items: center; gap: 8px;
      padding: 7px 12px;
      border: 1px solid var(--border-strong);
      border-radius: 6px;
      background: var(--surface);
      color: var(--ink);
      font-family: inherit; font-size: 13px; font-weight: 600;
      cursor: pointer;
    }
    .filter-dd-btn:hover { border-color: var(--coral); }
    .filter-dd-btn .dd-badge {
      font-size: 11px; font-weight: 700;
      padding: 1px 7px; border-radius: 999px;
      background: var(--orange); color: #fff;
    }
    .filter-dd-btn .dd-caret { color: var(--muted); font-size: 11px; }
    .filter-dd-panel {
      position: absolute; z-index: 40; top: calc(100% + 4px); left: 0;
      min-width: 220px; max-width: 320px;
      background: var(--surface);
      border: 1px solid var(--border-strong);
      border-radius: 8px;
      box-shadow: 0 8px 24px rgba(14,14,14,0.18);
      padding: 8px;
    }
    .dd-actions { display: flex; gap: 6px; margin-bottom: 6px; }
    .dd-actions button {
      flex: 1; padding: 5px 8px;
      border: 1px solid var(--border); border-radius: 5px;
      background: var(--surface-2); color: var(--ink);
      font-family: inherit; font-size: 11px; font-weight: 600; cursor: pointer;
    }
    .dd-actions button:hover { border-color: var(--coral); color: var(--coral); }
    .dd-list { max-height: 260px; overflow-y: auto; display: flex; flex-direction: column; gap: 2px; }
    .dd-opt {
      display: flex; align-items: center; gap: 8px;
      padding: 5px 6px; border-radius: 5px;
      font-size: 13px; cursor: pointer; user-select: none;
    }
    .dd-opt:hover { background: var(--surface-2); }
    .dd-opt input { accent-color: var(--orange); width: 15px; height: 15px; cursor: pointer; }
    .dd-opt .dd-opt-name { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .dd-opt .dd-opt-n { color: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; }

    /* Expandable per-card "what changes" detail row */
    .row-exp {
      border: none; background: none; cursor: pointer;
      color: var(--muted); font-size: 12px; line-height: 1;
      padding: 0 6px 0 0; font-family: inherit;
    }
    .row-exp:hover { color: var(--coral); }
    .row-exp[aria-expanded="true"] { color: var(--coral); }
    tr.detail-row > td { background: var(--surface-2); padding: 8px 12px; }
    .chg { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px; margin: 2px 0; font-size: 12px; }
    .chg-scope { font-weight: 700; color: var(--ink); }
    .chg-before { color: var(--muted); }
    .chg-arrow { color: var(--coral); font-weight: 700; }
    .chg-after { color: var(--ink); font-weight: 600; }
    .card-client { color: var(--muted); font-size: 11px; }
    .field-list .name { font-size: 13.5px; color: var(--ink); flex: 1; font-weight: 500; }
    .field-list .pill {
      font-size: 9.5px; color: var(--coral); font-weight: 700;
      background: transparent; border: 1px solid currentColor;
      padding: 2px 10px; border-radius: 999px;
      text-transform: uppercase; letter-spacing: 0.14em;
    }
    /* Small operation chip used in the results "Change" column (e.g. co-assign). */
    .op-pill {
      display: inline-block;
      font-size: 9px; font-weight: 700;
      padding: 2px 9px; border-radius: 999px;
      margin-left: 8px; vertical-align: 1px;
      text-transform: uppercase; letter-spacing: 0.12em;
      white-space: nowrap;
    }
    .field-list .meta {
      display: none;
      color: var(--muted);
      font-family: ui-monospace, Consolas, monospace;
      font-size: 11.5px;
      margin-left: 8px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .field-list.show-meta .meta { display: inline; }

    /* ---------- Results ---------- */
    .summary-grid {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 0;
      margin-top: 4px;
      border: 1.5px solid var(--ink);
    }
    .tile {
      background: var(--surface);
      border: 0;
      border-right: 1px solid var(--ink);
      border-radius: 0;
      padding: 22px 18px;
      text-align: left;
    }
    .tile:last-child { border-right: 0; }
    .tile .val {
      font-family: "Bodoni Moda", Georgia, serif;
      font-size: 56px; font-weight: 900; line-height: 0.9;
      color: var(--ink);
      letter-spacing: -0.03em;
    }
    .tile .lbl {
      font-size: 10px; color: var(--ink); font-weight: 700;
      margin-top: 10px;
      text-transform: uppercase; letter-spacing: 0.2em;
    }
    .tile.accent .val { color: var(--coral); font-style: italic; }

    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 12px 14px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th {
      background: var(--surface-2);
      font-weight: 700; color: var(--muted);
      text-transform: uppercase; font-size: 10px; letter-spacing: 0.16em;
      position: sticky; top: 0; z-index: 1;
      border-bottom: 1px solid var(--border);
    }
    tbody tr:hover { background: var(--surface-2); }
    td.num { text-align: right; font-variant-numeric: tabular-nums; color: var(--muted); font-family: ui-monospace, Consolas, monospace; }
    a { color: var(--coral); text-decoration: none; font-weight: 600; border-bottom: 1px solid transparent; }
    a:hover { border-bottom-color: var(--coral); }

    .hidden { display: none !important; }
    .small { font-size: 12px; color: var(--muted); }
    .mono { font-family: ui-monospace, Consolas, monospace; font-size: 12.5px; }

    /* ---------- Developer panel ---------- */
    .dev {
      margin-top: 36px;
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: var(--surface);
      overflow: hidden;
    }
    .dev > summary {
      cursor: pointer;
      padding: 16px 22px;
      list-style: none;
      display: flex; align-items: center; gap: 12px;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.2em;
      text-transform: uppercase;
      color: var(--ink);
      user-select: none;
      background: var(--bg);
    }
    .dev > summary::-webkit-details-marker { display: none; }
    .dev > summary::before {
      content: "+";
      display: inline-block;
      font-family: "Bodoni Moda", Georgia, serif;
      font-size: 22px;
      line-height: 0.6;
      color: var(--coral);
      transition: transform .15s;
      font-weight: 700;
    }
    .dev[open] > summary::before { content: "–"; }
    .dev > summary .tag {
      margin-left: auto;
      color: var(--muted);
      font-family: ui-monospace, Consolas, monospace;
      font-size: 10.5px;
      letter-spacing: 0.08em;
      text-transform: none;
      font-weight: 400;
    }
    .dev-body { padding: 8px 22px 24px; border-top: 1px solid var(--border); }
    .dev-body h4 {
      margin: 18px 0 8px;
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--muted);
      font-weight: 600;
    }
    .dev-body h4:first-child { margin-top: 14px; }
    .check {
      display: inline-flex; align-items: center; gap: 6px;
      font-size: 13px; cursor: pointer;
    }
    .check input { accent-color: var(--coral); }
    .log {
      background: #1B1917;
      color: #F2EFEA;
      font-family: ui-monospace, "SF Mono", Consolas, monospace;
      font-size: 12px;
      line-height: 1.55;
      padding: 14px 16px;
      border-radius: 14px;
      height: 260px;
      overflow-y: auto;
      white-space: pre-wrap;
      word-break: break-word;
      border: 1px solid var(--border);
    }
    .log .lvl-WARNING { color: #F8C572; }
    .log .lvl-ERROR { color: #F49890; }
    .log .lvl-DEBUG { color: #9D8A7C; }
    .log .ts { color: #8A7E76; }
    .log-bar {
      display: flex; align-items: center; gap: 10px;
      margin-bottom: 8px;
    }
    .log-bar .small { margin-left: auto; }
    .history-filters {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 10px;
      margin-bottom: 12px;
    }
    .history-filters input,
    .history-filters select {
      width: 100%;
      min-width: 0;
    }
    .notice-list { display: grid; gap: 8px; }
    .notice {
      display: grid;
      grid-template-columns: auto 1fr auto;
      gap: 10px;
      align-items: start;
      padding: 10px 12px;
      border: 1px solid var(--border);
      border-left: 4px solid var(--coral);
      border-radius: 10px;
      background: #fff;
    }
    .notice.error { border-left-color: var(--ink); }
    .notice.change { border-left-color: var(--coral); }
    .notice .badge.warn,
    .notice .badge.change { color: var(--coral); }
    .notice .badge.err { color: var(--ink); }
    .notice-title { font-weight: 700; }
    .notice-message { color: var(--muted); font-size: 13px; }
    @media (max-width: 700px) {
      .history-filters { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }

    /* ---------- Modal ---------- */
    .modal-backdrop {
      position: fixed; inset: 0; background: rgba(20, 18, 16, 0.45);
      display: flex; align-items: center; justify-content: center;
      z-index: 100;
      backdrop-filter: blur(3px);
    }
    .modal {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 28px;
      padding: 40px 44px;
      max-width: 600px;
      width: 92%;
      box-shadow: var(--shadow);
      max-height: 90vh;
      overflow-y: auto;
    }
    .modal h3 {
      margin: 0 0 14px;
      font-family: "Inter", -apple-system, sans-serif;
      font-weight: 800;
      font-size: 28px;
      line-height: 1;
      text-transform: uppercase;
      letter-spacing: -0.03em;
    }
    .modal p { margin: 0 0 22px; color: var(--ink-2); font-size: 14px; line-height: 1.55; }
    .modal .actions { justify-content: flex-end; margin-top: 0; }
    .modal.modal-wide { max-width: 920px; }
    .modal.modal-wide .actions { margin-top: 18px; align-items: center; }

    /* ---------- scan summary card (step 04 header) ---------- */
    .scan-card {
      border: 1px solid var(--border);
      border-top: 4px solid var(--coral);
      border-radius: var(--radius);
      background: var(--surface);
      box-shadow: 0 10px 30px rgba(20, 18, 16, 0.06);
      overflow: hidden;
      margin-bottom: 24px;
    }
    .scan-card .sc-body {
      display: flex;
      gap: 22px;
      align-items: flex-start;
      padding: 26px 28px 22px;
    }
    .scan-card .sc-count {
      flex: 0 0 auto;
      width: 64px; height: 64px;
      border-radius: 18px;
      background: var(--coral);
      color: #fff;
      display: flex; align-items: center; justify-content: center;
      font-family: "Inter", sans-serif;
      font-weight: 800;
      font-size: 26px;
      letter-spacing: -0.02em;
    }
    .scan-card .sc-head {
      font-size: 19px;
      font-weight: 700;
      letter-spacing: -0.01em;
      color: var(--ink);
      line-height: 1.3;
    }
    .scan-card .sc-head .who { color: var(--coral); }
    .scan-card .sc-sub { color: var(--muted); font-size: 13.5px; margin-top: 4px; line-height: 1.5; }
    .scan-card .sc-chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
    .scan-card .sc-chip {
      display: inline-flex; align-items: center; gap: 8px;
      padding: 7px 15px;
      border: 0;
      border-radius: 999px;
      background: var(--coral-soft);
      color: var(--coral-deep);
      font-family: inherit;
      font-size: 12.5px;
      font-weight: 600;
      letter-spacing: 0.01em;
      text-transform: none;
      cursor: pointer;
    }
    .scan-card .sc-chip:hover { background: var(--coral); color: #fff; }
    .scan-card .sc-chip .dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
    .scan-card .sc-chip b { font-weight: 800; }
    .scan-card .sc-foot {
      display: flex; align-items: center; justify-content: space-between; gap: 16px;
      padding: 14px 28px;
      background: var(--surface-2);
      border-top: 1px solid var(--border);
    }
    .scan-card .sc-foot .note { color: var(--muted); font-size: 13px; }
    .scan-card .sc-foot button { padding: 10px 22px; }

    /* ---------- results grouped by pipe ---------- */
    .pipe-group {
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: var(--surface);
      margin-bottom: 24px;
      overflow: hidden;
      box-shadow: 0 10px 30px rgba(20, 18, 16, 0.05);
    }
    .pipe-group .pg-head {
      display: flex;
      align-items: baseline;
      gap: 14px;
      flex-wrap: wrap;
      padding: 14px 18px;
      border-bottom: 1px solid var(--border);
    }
    .pipe-group .pg-head h3 {
      margin: 0;
      font-family: "Bodoni Moda", Georgia, serif;
      font-weight: 800;
      font-size: 22px;
      letter-spacing: -0.01em;
    }
    .pipe-group .pg-sub { color: var(--muted); font-size: 12px; }
    .pipe-group .pg-status { margin-left: auto; font-size: 12px; color: var(--muted); }
    .pipe-group .pg-body { max-height: 420px; overflow-y: auto; }
    .pipe-group .pg-actions {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 12px 18px;
      border-top: 1px solid var(--border);
    }
    .pipe-group .pg-empty { padding: 14px 18px; color: var(--muted); font-size: 13px; }
    .pipe-group .pg-alert { margin: 12px 18px; }

    @media (max-width: 640px) {
      header, .hero { padding-left: 20px; padding-right: 20px; }
      header { padding-top: 12px; padding-bottom: 10px; }
      .brand-lockup { min-width: 112px; }
      .brand { font-size: 24px; }
      .brand-meta { font-size: 9px; }
      .header-divider, .header-mark, .product-heading span { display: none; }
      .product-heading strong { font-size: 18px; }
      .header-user { font-size: 10px; }
      main { padding-left: 20px; padding-right: 20px; }
      .hero .wrap { grid-template-columns: 1fr; gap: 20px; }
      .hero .kicker { max-width: none; text-align: left; padding-bottom: 0; }
      .hero .kicker .rule { margin-left: 0; }
      .operation-picker { max-width: none; }
      .panel-head { display: flex; padding: 14px 16px; }
      .panel-head .step { width: 24px; height: 24px; font-size: 12px; }
      .panel-head .hint { grid-column: 2; text-align: left; max-width: none; }
      .scan-card .sc-body { padding: 22px 20px; }
      .scan-card .sc-foot { align-items: flex-start; flex-direction: column; padding: 14px 20px; }
    }

    /* ---------- final mock-up alignment ---------- */
    .notif-button:hover,
    .notif-button:focus-visible { background: #fff; color: #111; }
    .notif-button:hover svg,
    .notif-button:focus-visible svg { stroke: #111; }
    .hero { padding: 34px 40px 32px; }
    .hero .wrap { display: block; max-width: var(--page-width); }
    .hero .eyebrow {
      display: inline-block; padding: 3px 11px; border-radius: 999px;
      background: var(--coral); color: #fff; font-size: 11.5px;
      font-weight: 700; letter-spacing: .06em; text-transform: uppercase;
    }
    .hero h1 {
      margin: 14px 0 12px; font-size: 42px; line-height: 1.1;
      letter-spacing: -.02em; text-transform: none;
    }
    .hero h1 em { text-decoration: underline; text-decoration-color: var(--coral); text-decoration-thickness: 4px; text-underline-offset: 5px; }
    .hero p { margin: 0; max-width: 720px; font-size: 18px; color: var(--ink); }
    .hero p.sub { margin-top: 8px; max-width: 720px; font-size: 14.5px; color: var(--ink-2); font-weight: 400; letter-spacing: 0; text-align: left; text-transform: none; }
    .hero p.sub b { color: var(--coral-deep); }
    .hero .kicker { display: none; }
    main.wrap { max-width: calc(var(--page-width) + 80px); } /* + its 40px side padding, so cards line up with the header */
    .panel { background: #fff; border: 1px solid var(--ink); border-radius: 6px; box-shadow: none; padding: 0; margin: 0 0 18px; overflow: hidden; }
    .panel-head { display: flex; align-items: center; gap: 12px; padding: 16px 18px; margin: 0; border-bottom: 1px solid var(--border); }
    .panel-head .step { width: 26px; height: 26px; border-radius: 50%; flex: none; display: flex; align-items: center; justify-content: center; background: var(--coral); color: #fff; font-family: "Inter", sans-serif; font-size: 13px; font-style: normal; font-weight: 700; line-height: 1; letter-spacing: 0; }
    .panel-head h2 { font-size: 17px; line-height: 1.2; letter-spacing: 0; text-transform: none; }
    .panel-head .hint { margin-left: auto; max-width: 280px; font-size: 12.5px; letter-spacing: 0; line-height: 1.4; text-transform: none; }
    .panel > .operation-picker, .panel > .row, .panel > .resolved, .panel > .col, .panel > .actions, .panel > .alert, .panel > #scanSummary, .panel > #pipeGroups, .panel > #phasesAlerts, .panel > #usersAlerts, .panel > #pipesAlerts { margin-left: 18px; margin-right: 18px; }
    .panel > .operation-picker { margin-top: 18px; }
    .panel > .actions { margin-bottom: 18px; }
    .panel > #pipeGroups { margin-bottom: 18px; }
    @media (max-width: 640px) {
      .hero { padding: 26px 16px 24px; }
      .hero h1 { font-size: 32px; }
      .hero p { font-size: 16px; }
      .hero p.sub { font-size: 13.5px; }
      .panel-head { display: flex; padding: 14px 16px; }
      .panel-head .step { width: 24px; height: 24px; font-size: 12px; }
      .panel-head .hint { margin-left: auto; text-align: right; }
    }

    /* ---------- Slipstream mock-up parity (controls, sections, footer) ---------- */
    :root { --line: #dcdcdc; --mute: #6b6b6b; --orange-ink: #b83a16; --page-width: 1200px; }
    body { font-size: 15px; line-height: 1.55; color: #202124; }
    header { padding: 22px 40px; }
    header .wrap.topbar { max-width: var(--page-width); gap: 22px; flex-wrap: nowrap; }
    .brand-lockup { min-width: 0; }
    .brand-logo { width: 150px; display: block; }
    .brand-meta { display: flex; align-items: center; gap: 4px; margin-top: -2px; font-size: 13px; }
    .brand-meta img { height: 16px; display: block; }
    .header-divider { width: 1.5px; opacity: .9; }
    .product-heading strong { font-weight: 500; font-size: 24px; line-height: 1.15; }
    .product-heading span { white-space: nowrap; margin-top: 2px; }
    img.header-mark { width: 60px; height: auto; transform: none; opacity: .95; margin-left: auto; }
    .header-user { margin-left: 4px; color: #bdbdbd; }
    .header-user b { font-weight: 500; }

    /* Buttons, labels and fields: sentence case, 6px corners */
    button { border-radius: 6px; padding: 10px 18px; font-size: 14px; font-weight: 600; text-transform: none; letter-spacing: 0; border: 1px solid var(--ink); }
    button.primary:hover { background: var(--coral); border-color: var(--coral); }
    button.danger { background: var(--coral); border-color: var(--coral); }
    button.ghost { background: #fff; color: var(--ink); border-color: var(--line); }
    button.ghost:hover { background: #fff; color: var(--ink); border-color: var(--ink); }
    button.sm, button.ghost.sm { padding: 6px 12px; font-size: 13px; }
    button.linkish { border: 0; background: none; padding: 0; font-size: 13px; font-weight: 400; color: var(--ink); text-decoration: underline; text-decoration-color: var(--coral); text-underline-offset: 3px; }
    button.linkish:hover { background: none; color: var(--ink); }
    label { font-size: 13px; font-weight: 600; text-transform: none; letter-spacing: 0; margin: 14px 0 6px; }
    .panel > .operation-picker > label:first-child { margin-top: 0; }
    .panel > .row { margin-top: 16px; }
    input[type=text], input[type=email], input[type=password], input[type=search], input[type=number], input[type=date], select {
      border: 1px solid var(--line); border-radius: 6px; padding: 10px 12px; font-size: 15px; background: #fff; color: var(--ink);
    }
    input:focus, textarea:focus, select:focus { border-color: var(--line); box-shadow: none; outline: 2px solid var(--coral); outline-offset: 1px; }
    button:focus-visible { outline: 2px solid var(--coral); outline-offset: 1px; }
    textarea { border-radius: 6px; }
    input[type=checkbox] { accent-color: var(--coral); }
    .small { font-size: 12.5px; color: var(--mute); }
    th { background: #f5f5f5; color: #444; text-transform: none; letter-spacing: 0; font-size: 12.5px; font-weight: 600; border-bottom: 1px solid var(--line); }
    .badge { text-transform: none; letter-spacing: 0; font-size: 11.5px; font-weight: 600; padding: 1px 9px; border-width: 1.5px; }

    /* Workflow cards: quiet when idle, ink + coral edge while you're in one */
    .panel { border-color: var(--line); }
    .panel:focus-within { border-color: var(--ink); box-shadow: inset 4px 0 0 var(--coral); }
    .panel-head { border-bottom-color: #eee; }
    .panel-head .hint { color: var(--mute); }
    .panel > .row, .panel > .operation-description { margin-left: 18px; margin-right: 18px; }
    .panel > .operation-description { margin-top: 5px; }
    .operation-description { font-size: 12.5px; color: var(--mute); }

    /* Mode picker: three cards */
    .operation-picker { max-width: none; margin-bottom: 4px; }
    .seg { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 6px; }
    .seg button { display: block; text-align: left; padding: 12px; border: 1px solid var(--line); border-radius: 6px; background: #fff; color: var(--ink); font-size: 15px; font-weight: 400; margin: 0; }
    .seg button + button { margin-left: 0; }
    .seg button b { display: block; font-weight: 600; }
    .seg button span { display: block; font-size: 12.5px; color: var(--mute); line-height: 1.4; margin-top: 2px; }
    .seg button:hover { background: #fff; color: var(--ink); border-color: var(--ink); }
    .seg button.on, .seg button.on:hover { background: var(--ink); border-color: var(--ink); color: #fff; box-shadow: inset 0 -4px 0 var(--coral); }
    .seg button.on span { color: #ddd; }

    /* Saved changes and History sections */
    section.more { margin-top: 40px; }
    section.more > h2 { display: flex; align-items: center; gap: 10px; font-size: 19px; line-height: 1.2; margin: 0 0 12px; text-transform: none; letter-spacing: 0; }
    section.more > h2::before { content: ""; width: 14px; height: 14px; border-radius: 3px; background: var(--coral); flex: none; }
    section.more > .help { font-size: 12.5px; color: var(--mute); margin: -6px 0 12px; }
    .saved { border: 1px solid var(--line); border-radius: 6px; }
    .saved .it { display: flex; align-items: center; gap: 14px; padding: 12px 14px; border-bottom: 1px solid #eee; }
    .saved .it:last-child { border-bottom: 0; }
    .saved .it b { font-weight: 600; color: var(--ink); }
    .saved .it span { display: block; font-size: 12.5px; color: var(--mute); }
    .saved .it .tag { margin-top: 4px; }
    .saved .it button { margin-left: auto; flex: none; }
    .tag { display: inline-block; font-size: 11.5px; font-weight: 600; border-radius: 999px; padding: 1px 9px; border: 1.5px solid var(--ink); background: #fff; color: var(--ink); white-space: nowrap; }
    .tag.ok { background: var(--ink); color: #fff; }
    .tag.gap { background: var(--coral); border-color: var(--coral); color: #fff; }
    .saved .tag.part, .tag.part { display: inline-block; background: #fff; border-color: var(--coral); color: var(--orange-ink); }
    .hist { border: 1px solid var(--line); border-radius: 6px; overflow: hidden; }
    .hist .filters { background: var(--ink); padding: 12px 14px; display: grid; grid-template-columns: repeat(5, 1fr); gap: 10px; }
    .hist .filters label { display: block; margin: 0 0 4px; font-size: 11.5px; font-weight: 600; color: var(--coral); text-transform: uppercase; letter-spacing: .05em; }
    .hist .filters select, .hist .filters input { padding: 8px 10px; font-size: 13.5px; border-color: #333; }
    .hist .custom { display: none; grid-column: 1 / -1; gap: 10px; grid-template-columns: 1fr 1fr 2fr; }
    .hist .custom.on { display: grid; }
    .hist .bar { display: flex; align-items: center; gap: 14px; padding: 10px 14px; font-size: 13px; color: #444; border-bottom: 1px solid #eee; }
    .hist .bar #historyRefresh { margin-left: auto; }
    .hist .bar button + button { margin-left: 0; }
    .hist .tw { overflow: auto; max-height: 520px; }
    .hist table { font-size: 13.5px; }
    .hist td.c span { display: block; font-size: 12px; color: var(--mute); }
    .hist td.c a { color: var(--ink); }
    .hist .chg-mode { display: inline-block; margin-bottom: 4px; }
    .hist .chg-sentence { font-weight: 600; color: var(--ink); line-height: 1.4; }
    .hist .chg-meta { font-size: 12.5px; color: var(--mute); margin-top: 2px; }
    .hist .chg-toggle { margin-top: 4px; }
    .hist tr.chg-jobs > td { background: #fafafa; padding: 0 8px 12px 8px; }
    .hist .jobs-list { list-style: none; margin: 0; padding: 0; border: 1px solid #eee; border-radius: 6px; background: #fff; max-height: 320px; overflow: auto; }
    .hist .jobs-list li { display: flex; gap: 12px; align-items: baseline; padding: 8px 12px; border-bottom: 1px solid #eee; font-size: 13px; }
    .hist .jobs-list li:last-child { border-bottom: 0; }
    .hist .jobs-list li a, .hist .jobs-list li b { color: var(--ink); font-weight: 600; }
    .hist .jobs-list li .small { margin-left: auto; text-align: right; }
    .tag.mode-replace { background: var(--ink); color: #fff; }
    .tag.mode-coassign { background: #fff; color: var(--ink); }
    .tag.mode-client { background: #fff; border-color: var(--coral); color: var(--orange-ink); }
    .tag.mode-undo { background: #f5f5f5; border-color: #bbb; color: #444; }
    .notice-message { color: var(--ink); font-size: 13.5px; line-height: 1.45; }
    .notif-popover-head { flex-wrap: wrap; }
    .notif-popover-head .small { margin-left: 0; margin-right: auto; }
    .notif-popover-head button.linkish + button.linkish { margin-left: 0; }
    .notif-popover-head button.linkish:disabled { opacity: .4; text-decoration: none; cursor: default; }
    .notice.unread { background: #fff7f4; border-left-color: var(--coral); }
    .notice.unread .notice-message { font-weight: 600; }
    .notice.read { border-left-color: var(--line); }
    .notice.read .notice-message { color: #555; }
    .notice .notice-read { margin-top: 4px; font-size: 12.5px; }
    #devPanel { margin-top: 14px; border: 1px solid var(--line); border-radius: 6px; overflow: hidden; }
    #devPanel > summary { padding: 12px 14px; font-size: 15px; font-weight: 600; letter-spacing: 0; text-transform: none; background: #fff; }
    #devPanel > summary::before { content: none; }
    #devPanel > summary .tag { margin-left: auto; border: 0; padding: 0; font-family: inherit; font-size: 12.5px; letter-spacing: 0; color: var(--mute); font-weight: 400; }
    #devPanel .dev-body { padding: 0 14px 14px; border-top-color: #eee; }
    #devPanel .dev-body h4 { text-transform: none; letter-spacing: 0; font-size: 14px; }

    /* Sign-in and other dialogs */
    .modal { border-radius: 6px; }
    .modal h3 { font-size: 20px; text-transform: none; letter-spacing: 0; font-weight: 700; line-height: 1.2; }
    .modal.dialog-branded { padding: 0; max-width: 520px; overflow: hidden; }
    .modal.dialog-branded h3 { margin: 0; padding: 16px 24px; background: var(--ink); color: #fff; border-bottom: 4px solid var(--coral); }
    .modal.dialog-branded > :not(h3) { margin-left: 24px; margin-right: 24px; }
    .modal.dialog-branded > p:first-of-type { margin-top: 18px; }
    .modal.dialog-branded .actions { justify-content: flex-start; margin-bottom: 22px; }
    .modal.dialog-branded #gateDomains { margin-bottom: 0; }

    .panel > .panel-field { margin: 22px 18px 0; }
    section.more > details.more-collapse > summary { list-style: none; cursor: pointer; display: flex; align-items: center; gap: 10px; margin-bottom: 12px; }
    section.more > details.more-collapse > summary::-webkit-details-marker { display: none; }
    section.more > details.more-collapse > summary h2 { display: flex; align-items: center; gap: 10px; font-size: 19px; line-height: 1.2; margin: 0; }
    section.more > details.more-collapse > summary h2::before { content: ""; width: 14px; height: 14px; border-radius: 3px; background: var(--coral); flex: none; }
    section.more > details.more-collapse > summary::after { content: "Show"; margin-left: auto; font-size: 13px; text-decoration: underline; text-decoration-color: var(--coral); text-underline-offset: 3px; }
    section.more > details.more-collapse[open] > summary::after { content: "Hide"; }
    section.more > details.more-collapse > .help { font-size: 12.5px; color: var(--mute); margin: -4px 0 12px; }

    /* Alerts: white card with a coloured edge, so the text always reads */
    .alert { background: #fff; color: var(--ink); border: 1px solid var(--line); border-left: 4px solid var(--line); border-radius: 0 6px 6px 0; padding: 12px 14px; font-size: 13.5px; }
    .bg-job { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin: 0 0 10px; }
    .alert.error { background: #fff; border-color: var(--line); border-left-color: var(--coral); color: var(--orange-ink); font-weight: 600; }
    .alert.warn { background: #fff; border-color: var(--line); border-left-color: var(--warn); color: var(--ink); }
    .alert.ok { background: #fff; border-color: var(--line); border-left-color: var(--ink); color: var(--ink); }

    .env-banner { background: var(--coral); color: #fff; font-size: 13.5px; text-align: center; padding: 8px 16px; }
    .env-banner b { text-transform: uppercase; letter-spacing: .06em; }

    footer { background: var(--ink); color: #bdbdbd; font-size: 12px; border-top: 4px solid var(--coral); }
    footer { padding: 0 40px; }
    footer .wrap { max-width: var(--page-width); padding: 16px 0; }
    footer b { color: #fff; font-weight: 500; }

    @media (max-width: 640px) {
      header { padding: 16px; }
      header .wrap.topbar { flex-wrap: wrap; gap: 12px 16px; }
      .brand-logo { width: 110px; }
      .header-divider, img.header-mark { display: none; }
      .product-heading strong { font-size: 19px; }
      .product-heading span { display: block; white-space: normal; }
      .notif-wrap { margin-left: auto; }
      .header-user { width: 100%; margin-left: 0; flex-direction: row; align-items: baseline; gap: 10px; font-size: 12px; }
      .panel-head .hint { display: none; }
      .seg { grid-template-columns: 1fr; }
      .hist .filters { grid-template-columns: 1fr 1fr; }
      .hist th:nth-child(3), .hist td.chg-by { display: none; }
      .hist .custom { grid-template-columns: 1fr 1fr; }
      main { padding: 22px 16px 60px; }
      footer { padding: 0 16px; }
      footer .wrap { padding: 16px 0; }
    }
    /* Ziflow: per job in the results, and in the Apply dialog */
    .zf-card { border: 1px solid var(--rule); border-radius: 14px; padding: 14px 18px; margin-bottom: 16px; background: var(--surface); }
    .zf-card h3 { margin: 0 0 6px; font-size: 16px; }
    .zf-card p { margin: 0; }
    .zf-cell { font-size: 13px; }
    .zf-n { display: inline-flex; align-items: center; gap: 6px; font-weight: 600; white-space: nowrap; }
    .zf-n i { width: 7px; height: 7px; border-radius: 50%; background: var(--orange); display: inline-block; }
    .zf-none { color: var(--muted); white-space: nowrap; }
    .zf-err { color: var(--danger); }
    .zf-cell .zf-retry { margin-top: 6px; }
    .zf-stages { margin-top: 12px; }
    .zf-stages .lbl { font-size: 12px; font-weight: 600; color: var(--muted); margin-bottom: 6px; }
    .zf-chips { display: flex; flex-wrap: wrap; gap: 6px; }
    .zf-chip { font-size: 12px; border: 1px solid var(--rule); border-radius: 999px; padding: 4px 10px; background: var(--surface); }
    .zf-chip.now { border-color: var(--ink); font-weight: 600; }
    .zf-chip.now::before { content: ""; display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: var(--orange); margin-right: 6px; vertical-align: 1px; }
    .zf-sum { display: flex; gap: 10px; margin: 16px 0 4px; }
    .zf-sum div { flex: 1; min-width: 0; background: var(--surface-2); border-radius: 12px; padding: 10px 12px; }
    .zf-sum small { display: block; color: var(--muted); font-size: 11px; }
    .zf-sum b { font-size: 16px; overflow-wrap: anywhere; }
    .zf-opt { display: flex; gap: 12px; align-items: flex-start; border: 1px solid var(--border); border-radius: 16px; padding: 16px 18px; margin: 18px 0 6px; cursor: pointer; }
    .zf-opt input { width: auto; margin-top: 3px; accent-color: var(--orange); }
    .zf-opt .t { font-weight: 600; }
    .zf-opt .s { color: var(--muted); font-size: 13px; margin-top: 2px; }
    .pg-zf-status { display: block; margin-top: 6px; }
  </style>
</head>
<body>
__ENV_BANNER__

<!-- Sign-in gate — blocks the whole app until a valid company email (and,
     when hosted, the shared password) is accepted by the server. The server
     enforces this on every API route; the overlay is just the front door. -->
<div id="gateBackdrop" class="modal-backdrop">
  <div class="modal dialog-branded">
    <h3>Sign in</h3>
    <p>Use your Up&amp;Up email address and the access password shared with
       you. Your email is saved with every change you make.</p>
    <div class="col" style="margin-bottom: 14px;">
      <label for="gateEmail">Email</label>
      <input id="gateEmail" type="email" placeholder="name@upandupgroup.com" autocomplete="email">
    </div>
    <div class="col hidden" id="gatePwRow" style="margin-bottom: 14px;">
      <label for="gatePw">Access password</label>
      <input id="gatePw" type="password" placeholder="Access password" autocomplete="current-password">
    </div>
    <div id="gateError" class="alert error hidden" style="margin-bottom: 14px;"></div>
    <div class="actions">
      <button id="gateGo" class="primary">Continue</button>
      <span id="gateSpin" class="spinner"></span>
      <span class="small" style="color: var(--muted);">If the page is slow, give it up to a minute.</span>
    </div>
    <p class="small" id="gateDomains" style="margin: 16px 0 0; color: var(--muted);"></p>
  </div>
</div>

<header>
  <div class="wrap topbar">
    <div class="brand-lockup">
      <img class="brand-logo" src="__APP_PREFIX__/static/slipstream-logo.png" alt="slipstream">
    </div>
    <div class="header-divider"></div>
    <div class="product-heading">
      <strong>Assignee Swap</strong>
      <span>User management tool for Slipstream</span>
    </div>
    <img class="header-mark" src="__APP_PREFIX__/static/swap-icon.svg" alt="" aria-hidden="true">
    <div class="notif-wrap">
      <button id="notificationsBell" class="notif-button" type="button" aria-label="Open notifications" title="Notifications">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4" /></svg><span id="notificationsBadge" class="notif-badge hidden">0</span>
      </button>
      <div id="notificationsPopover" class="notif-popover hidden" role="dialog" aria-label="Notifications">
        <div class="notif-popover-head">
          <strong>Notifications</strong>
          <span class="small" id="notificationsStatus">&mdash;</span>
          <button id="notificationsMarkAll" class="linkish" type="button">Mark all as read</button>
          <button id="notificationsRefresh" class="linkish" type="button">Refresh</button>
        </div>
        <p class="small" id="notificationsScope">Changes other people made that involve your agency. Your own changes are in History.</p>
        <div id="notificationsList" class="notice-list"></div>
      </div>
    </div>
    <div class="header-user">
      <b id="whoEmail">Signed out</b>
      <a id="signOutLink" href="#">Sign out</a>
    </div>
  </div>
</header>

<section class="hero">
  <div class="wrap">
    <span class="eyebrow">A Slipstream tool</span>
    <h1>Swap <em>people</em>, not pipelines.</h1>
    <p>Move or add people on lots of Slipstream cards at once.</p>
    <p class="sub">Use it when someone leaves, goes on leave or joins a client team. <b>Nothing changes until you click Apply.</b></p>
  </div>
</section>

<main class="wrap">

  <!-- Changes still running (or finished) from before the page was opened -->
  <div id="bgJobs" aria-live="polite"></div>

  <!-- Step 1: who -->
  <section class="panel">
    <div class="panel-head">
      <span class="step">1</span>
      <h2 id="step1Title">Who's being replaced?</h2>
      <span class="hint">Emails work best</span>
    </div>
    <div class="operation-picker">
      <label id="operationLabel">What do you want to do?</label>
      <div class="seg" id="operationCards" role="radiogroup" aria-labelledby="operationLabel">
        <button type="button" role="radio" data-op="replace" aria-checked="true" class="on"><b>Replace assignee</b><span>Move roles from one person to another</span></button>
        <button type="button" role="radio" data-op="add" aria-checked="false"><b>Add co-assignee</b><span>Add someone next to the current person</span></button>
        <button type="button" role="radio" data-op="assign" aria-checked="false"><b>Add to a client's cards</b><span>Add someone to a client's job cards</span></button>
      </div>
      <div class="operation-select-wrap hidden">
        <select id="operationSelect" aria-hidden="true" tabindex="-1">
          <option value="replace">Replace assignee</option>
          <option value="add">Add co-assignee</option>
          <option value="assign">Add to a client's cards</option>
        </select>
      </div>
    </div>
    <div class="row">
      <div class="col" id="oldUserCol">
        <label for="oldUser" id="oldUserLabel">Remove user</label>
        <input id="oldUser" type="text" placeholder="leaving@upandupgroup.com" autocomplete="off">
      </div>
      <div class="col hidden" id="clientTextCol">
        <label for="clientText">Client name</label>
        <input id="clientText" type="text" placeholder="e.g. Lexus (matched against job titles)" autocomplete="off">
      </div>
      <div class="col">
        <label for="newUser" id="newUserLabel">Add user</label>
        <input id="newUser" type="text" placeholder="replacement@upandupgroup.com" autocomplete="off">
      </div>
    </div>
    <div id="operationDescription" class="operation-description">
      Their roles move to the person on the right.
    </div>
    <div class="actions">
      <button id="usersBtn" class="primary">Continue</button>
      <span id="usersSpin" class="spinner"></span>
      <span id="usersStatus" class="small"></span>
    </div>
    <div id="usersAlerts"></div>
  </section>

  <!-- Step 2: pipes -->
  <section id="pipesPanel" class="panel hidden">
    <div class="panel-head">
      <span class="step">2</span>
      <h2>Pick the boards to check</h2>
    </div>
    <div class="resolved" style="margin-bottom: 18px;">
      <div class="label" id="resolvedOperationLabel">Swap</div>
      <div id="resolvedUsers" class="swap"></div>
    </div>
    <div class="col">
      <label>Boards</label>
      <div id="pipePickList" class="field-list"></div>
      <!--div class="small" style="margin-top: 8px; color: var(--muted);">
        Pipefy can't reliably tell us which pipes someone works in (user-group
        access is invisible to the API) — so the scan simply checks every pipe
        you leave ticked.
      </div-->
    </div>
    <div class="actions">
      <button id="pipesBtn" class="primary">Continue</button>
      <span id="pipesSpin" class="spinner"></span>
      <span id="pipesStatus" class="small"></span>
    </div>
    <div id="pipesAlerts"></div>
  </section>

  <!-- Step 3: roles + phases -->
  <section id="phasesPanel" class="panel hidden">
    <div class="panel-head">
      <span class="step">3</span>
      <h2>Narrow the search</h2>
      <span class="hint">Finished phases are skipped for you</span>
    </div>
    <div class="row">
      <div class="col" style="flex: 1 1 300px;">
        <label id="roleListLabel">Roles to swap</label>
        <div id="rolePickList" class="field-list"></div>
        <div class="small" id="roleHelp" style="margin-top: 8px; color: var(--muted);">
          Tick the roles they hold, such as Account Manager. Fewer roles, faster search.
        </div>
      </div>
      <div class="col" style="flex: 1 1 300px;">
        <label>Skip these phases</label>
        <div id="phasePickList" class="field-list"></div>
        <div class="small" style="margin-top: 8px; color: var(--muted);">
          Cards in a ticked phase are left alone. Review tasks are always skipped.
        </div>
      </div>
    </div>
    <div class="panel-field" style="max-width: 520px;">
      <label for="maxAgeSel">How far back</label>
      <select id="maxAgeSel">
        <option value="0">Any time</option>
        <option value="30">Last 30 days</option>
        <option value="90">Last 3 months</option>
        <option value="180">Last 6 months</option>
        <option value="365">Last year</option>
      </select>
      <div class="small" style="margin-top: 6px; color: var(--muted);">
        Cards created before this are skipped.
      </div>
    </div>
    <div class="actions">
      <button id="scanBtn" class="primary">Find their jobs</button>
      <button id="scanCancelBtn" class="ghost hidden">Cancel scan</button>
      <span id="scanSpin" class="spinner"></span>
      <span id="scanStatus" class="small"></span>
    </div>
    <div id="phasesAlerts"></div>
  </section>

  <!-- Step 4: results, grouped by pipe -->
  <section id="resultsPanel" class="panel hidden">
    <div class="panel-head">
      <span class="step">4</span>
      <h2 id="resultsTitle">Check their jobs</h2>
      <span class="hint" id="resultsHint">Nothing changes until you apply</span>
    </div>
    <div id="scanSummary" class="alert hidden" style="margin-bottom: 16px;"></div>
    <div id="childBoardsAlert" class="alert warn hidden" role="status"></div>
    <div id="ziflowCard" class="zf-card hidden" aria-live="polite"></div>
    <div id="pipeGroups"></div>
  </section>

  <!-- Previous co-assignee additions (saved, undoable co-assignee adds) -->
  <section id="coversPanel" class="more hidden">
    <details id="coversDetails" class="more-collapse">
      <summary><h2>Previous co-assignee additions</h2><span class="tag" id="coversCount"></span></summary>
      <div class="help">Co-assignees added with the tool that were saved so they can be removed later. Anyone on the team can undo them.</div>
      <div class="saved" id="coversList"></div>
    </details>
  </section>

  <!-- History -->
  <section class="more" id="historySection">
    <h2>History</h2>
    <div class="help">Every change made with the tool, by anyone on the team.</div>
    <div class="hist" id="historyPanel">
      <div class="filters" aria-label="Filter history">
        <div><label for="historyBoard">Board</label><select id="historyBoard"><option value="">All boards</option></select></div>
        <div><label for="historyClient">Client</label><select id="historyClient"><option value="">All clients</option></select></div>
        <div><label for="historyUser">User swapped</label><select id="historyUser"><option value="">Anyone</option></select></div>
        <div><label for="historyType">Change type</label>
          <select id="historyType">
            <option value="">All changes</option>
            <option value="replace">Replaced</option>
            <option value="coassign">Co-assignee added</option>
            <option value="client">Added to client cards</option>
            <option value="undo">Saved change undone</option>
            <option value="ziflow">Ziflow reviews moved</option>
            <option value="ziflow_add">Added to Ziflow reviews</option>
            <option value="ziflow_remove">Taken off Ziflow reviews</option>
          </select>
        </div>
        <div><label for="historyDays">Period</label>
          <select id="historyDays">
            <option value="30" selected>Last 30 days</option>
            <option value="90">Last 3 months</option>
            <option value="180">Last 6 months</option>
            <option value="365">Last 12 months</option>
            <option value="all">All time</option>
            <option value="custom">Custom dates</option>
          </select>
        </div>
        <div class="custom" id="historyCustom">
          <div><label for="historyFrom">From</label><input type="date" id="historyFrom"></div>
          <div><label for="historyTo">To</label><input type="date" id="historyTo"></div>
        </div>
      </div>
      <div class="bar">
        <span id="historyStatus">&mdash;</span>
        <button id="historyRefresh" class="linkish" type="button">Refresh</button>
        <button id="historyClear" class="linkish" type="button">Clear filters</button>
      </div>
      <div class="tw">
        <table>
          <thead>
            <tr><th style="width:120px;">When</th><th>Change</th><th style="width:150px;">By</th><th style="width:110px;">Result</th></tr>
          </thead>
          <tbody id="historyTbody"></tbody>
        </table>
      </div>
    </div>

  <!-- Developer panel -->
  <details class="dev hidden" id="devPanel">
    <summary>
      <span>Developer settings</span>
      <span class="tag">only shown to @dydx.digital accounts</span>
    </summary>
    <div class="dev-body">

      <h4>Ziflow: left alone</h4>
      <div id="zfDevSkipped" class="small" style="margin-bottom: 18px;">Run a search to see which Ziflow reviews were left alone and why.</div>

      <h4>Advanced settings</h4>
      <div class="row">
        <div class="col">
          <label for="orgId">Org ID override <span class="small">(optional)</span></label>
          <input id="orgId" type="text" placeholder="auto-detected" autocomplete="off">
        </div>
        <div class="col" style="flex: 0 0 180px;">
          <label for="throttleMs">Throttle between writes (ms)</label>
          <input id="throttleMs" type="number" min="0" step="50" value="250">
        </div>
        <div class="col" style="flex: 0 0 200px;">
          <label>Field display</label>
          <label class="check" style="margin-top: 4px;">
            <input id="showMetaCb" type="checkbox">
            <span>Show field slug &amp; internal_id</span>
          </label>
        </div>
      </div>

      <h4>Activity log</h4>
      <div class="log-bar">
        <label class="check">
          <input id="logFollow" type="checkbox" checked>
          <span>Auto-scroll</span>
        </label>
        <label class="check">
          <input id="logDebug" type="checkbox">
          <span>Show DEBUG</span>
        </label>
        <button id="logClear" class="ghost" style="padding: 4px 10px; font-size: 12px;">Clear view</button>
        <span class="small" id="logStatus">idle</span>
      </div>
      <div class="log" id="logView"></div>

    </div>
  </details>
  </section>

</main>

<footer>
  <div class="wrap"><b>Assignee Swap</b> &middot; User management tool for Slipstream &middot; Built by DYDX for Up&amp;Up group__VERSION__</div>
</footer>

<!-- Confirm modal -->
<div id="confirmModal" class="modal-backdrop hidden">
  <div class="modal">
    <h3>Apply changes?</h3>
    <div id="confirmSum" class="zf-sum hidden"></div>
    <p id="confirmText"></p>
    <div id="zfConfirm" class="hidden">
      <label class="zf-opt"><input type="checkbox" id="zfConfirmCb" checked>
        <div><div class="t" id="zfConfirmTitle">Also move their Ziflow reviews</div><div class="s" id="zfConfirmText"></div></div>
      </label>
    </div>
    <div id="coverForm" class="hidden" style="margin: 22px 0 10px; padding: 22px 24px; border: 1px solid var(--border); border-radius: 16px;">
      <label style="display: flex; align-items: center; gap: 12px; cursor: pointer; margin: 0;">
        <input type="checkbox" id="coverSaveCb" style="width: auto;">
        <span>Save this change so it can be undone later</span>
      </label>
      <div id="coverFields" class="hidden">
        <div style="margin-top: 20px;">
          <label for="coverName">Name it, so it's easy to find later</label>
          <input id="coverName" type="text" placeholder="Simphiwe added alongside Katekani" autocomplete="off">
        </div>
        <div style="margin-top: 20px;">
          <label for="coverEnd">Do you already know when you'll want to undo this? <span style="text-transform:none;font-weight:400;">(optional)</span></label>
          <input id="coverEnd" type="date" style="max-width: 220px;">
        </div>
        <div class="small" style="margin-top: 18px; color: var(--muted); line-height: 1.6;">
          Nothing happens automatically. You'll find this under “Previous co-assignee additions” on the
          home page, where you (or anyone on the team) can undo it whenever it's time.
        </div>
      </div>
    </div>
    <div class="actions">
      <button id="confirmCancel" class="ghost">Cancel</button>
      <button id="confirmGo" class="danger">Yes, apply</button>
    </div>
  </div>
</div>

<!-- Recent applies modal -->
<div id="recentModal" class="modal-backdrop hidden">
  <div class="modal modal-wide">
    <h3>Recent applies</h3>
    <p class="small" style="margin: 0 0 14px; color: var(--muted);">
      Last 30 days.
      <span id="recentSyncNote"></span>
    </p>
    <div id="recentBody" style="max-height: 52vh; overflow-y: auto; border: 1px solid var(--border); border-radius: 8px;">
      <table>
        <thead>
          <tr>
            <th style="width: 150px;">When</th>
            <th>Operator</th>
            <th>Card</th>
            <th style="width: 90px;">Scope</th>
            <th>Before &rarr; After</th>
            <th style="width: 80px;">Status</th>
          </tr>
        </thead>
        <tbody id="recentTbody"></tbody>
      </table>
    </div>
    <div class="actions">
      <span class="small" id="recentStatus" style="margin-right: auto; color: var(--muted);"></span>
      <button id="recentClose" class="ghost">Close</button>
    </div>
  </div>
</div>

<!-- Undo-change modal -->
<div id="coverModal" class="modal-backdrop hidden">
  <div class="modal modal-wide">
    <h3 id="coverModalTitle">Undo change</h3>
    <p class="small" id="coverModalMeta" style="margin: 0 0 14px; color: var(--muted);"></p>
    <div style="display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-bottom: 10px;">
      <input id="coverSearch" type="text" placeholder="Filter cards…" autocomplete="off" style="max-width: 220px;">
      <select id="coverPipeFilter"></select>
      <select id="coverClientFilter"></select>
      <span class="small" id="coverFilterCount" style="color: var(--muted);"></span>
    </div>
    <div style="max-height: 48vh; overflow-y: auto; border: 1px solid var(--border); border-radius: 8px;">
      <table>
        <thead>
          <tr>
            <th style="width: 34px; text-align: center;"><input type="checkbox" id="coverSelectAll" checked title="Select / deselect all"></th>
            <th>Card</th>
            <th style="width: 160px;">Pipe</th>
            <th style="width: 140px;">Client</th>
            <th>Added to</th>
            <th style="width: 120px;">Status</th>
          </tr>
        </thead>
        <tbody id="coverTbody"></tbody>
      </table>
    </div>
    <div id="coverZfStatus" class="small hidden" style="margin-top: 10px;"></div>
    <div class="actions">
      <span class="small" id="coverStatus" style="margin-right: auto; color: var(--muted);"></span>
      <button id="coverClose" class="ghost">Close</button>
      <button id="coverRemoveBtn" class="danger">Remove co-assignee</button>
      <span id="coverSpin" class="spinner"></span>
    </div>
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);
const APP_PREFIX = '__APP_PREFIX__';
// Browser storage is shared by every copy on this host; keep the live
// site's keys unchanged and give other copies (staging) their own.
const STORAGE_SUFFIX = APP_PREFIX === '/user-management' ? '' : ':' + APP_PREFIX;
const appUrl = (path) => APP_PREFIX + path;

let operatorEmail = '';  // set once the sign-in gate is cleared

// ---------- helpers ----------
async function api(path, body) {
  const r = await fetch(appUrl(path), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
  const data = await r.json().catch(() => ({}));
  if (r.status === 401) { showGate(); throw new Error('Session expired. Sign in again.'); }
  if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
  return data;
}
// ---------- background changes ----------
// An Apply or undo runs on the server as a job. Closing the page doesn't
// stop it; the next visit shows it in the strip at the top.
const _watchedJobs = new Set();   // jobs this page is already following itself
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
async function followJob(jobId, onProgress) {
  _watchedJobs.add(jobId);
  let misses = 0;
  for (let n = 0; ; n++) {
    await sleep(n === 0 ? 400 : misses ? 3000 : 1200);
    let job;
    try {
      job = await api(`/api/jobs/${encodeURIComponent(jobId)}`, { operator_email: operatorEmail });
      misses = 0;
    } catch (e) {
      if (++misses < 20) continue;   // about a minute: long enough for a restart
      _watchedJobs.delete(jobId);
      throw new Error('Lost contact with the server. The change carries on there; reload the page to see it.');
    }
    if (['done', 'cancelled', 'failed'].includes(job.status)) {
      markJobSeen(jobId);
      return job;
    }
    if (onProgress) onProgress(job);
  }
}
function markJobSeen(jobId) {
  api(`/api/jobs/${encodeURIComponent(jobId)}/seen`, { operator_email: operatorEmail }).catch(() => {});
}
const JOB_WORDS = {
  apply: { going: 'Applying changes', done: 'Changes applied', unit: 'card' },
  undo: { going: 'Undoing a saved change', done: 'Undo finished', unit: 'card' },
  ziflow: { going: 'Updating Ziflow reviews', done: 'Ziflow reviews updated', unit: 'review stage' },
};
function jobLine(job) {
  const w = JOB_WORDS[job.kind] || JOB_WORDS.apply;
  const where = job.label && job.kind !== 'ziflow' ? ` (${job.label})` : '';
  const count = (n) => `${n} ${w.unit}${n === 1 ? '' : 's'}`;
  if (job.status === 'queued') {
    return `${w.going}${where}: waiting to start.` + (job.worker_down
      ? ' The background worker isn’t running; this starts by itself when it’s back.' : '');
  }
  if (job.status === 'running') return `${w.going}${where}: ${job.finished} of ${count(job.total)} done.`;
  if (job.error) return `${w.going}${where} stopped: ${job.error}`;
  return `${job.status === 'cancelled' ? 'Cancelled' : w.done}${where}: ${count(job.changed)} changed` +
    (job.failed ? `, ${job.failed} failed. See History.` : '.');
}
let _bgTimer = null;
const _bgFinished = new Set();
async function loadBackgroundJobs() {
  clearTimeout(_bgTimer);
  let jobs;
  try { jobs = (await api('/api/jobs', { operator_email: operatorEmail })).jobs || []; }
  catch (e) { _bgTimer = setTimeout(loadBackgroundJobs, 10000); return; }
  jobs = jobs.filter(j => !_watchedJobs.has(j.id));
  const box = $('bgJobs');
  box.innerHTML = '';
  let going = false;
  jobs.forEach(job => {
    const over = ['done', 'cancelled', 'failed'].includes(job.status);
    going = going || !over;
    const row = alertEl(over && (job.failed || job.error) ? 'warn' : 'info', '');
    row.classList.add('bg-job');
    const text = document.createElement('span');
    text.textContent = jobLine(job);
    row.appendChild(text);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'ghost';
    if (over) {
      btn.textContent = 'Dismiss';
      btn.addEventListener('click', () => { markJobSeen(job.id); _watchedJobs.add(job.id); row.remove(); });
      row.appendChild(btn);
      if (!_bgFinished.has(job.id)) {
        _bgFinished.add(job.id);
        try { loadHistory(); } catch (e) {}
      }
    } else if (job.kind === 'apply' && job.client_ref) {
      btn.textContent = 'Cancel';
      btn.addEventListener('click', async () => {
        btn.disabled = true;
        try { await api('/api/apply/cancel', { apply_id: job.client_ref, operator_email: operatorEmail }); } catch (e) {}
      });
      row.appendChild(btn);
    }
    box.appendChild(row);
  });
  if (going) _bgTimer = setTimeout(loadBackgroundJobs, 2500);
}

function setBusy(spinnerId, statusId, busy, msg) {
  $(spinnerId).classList.toggle('on', !!busy);
  const st = statusId && $(statusId);
  if (st) st.textContent = msg || '';
}
function clearAlerts(id) { $(id).innerHTML = ''; }
function alertEl(kind, html) {
  const d = document.createElement('div');
  d.className = 'alert ' + kind;
  d.innerHTML = html;
  return d;
}
function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({
    '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
  }[c]));
}
function escapeAttr(s) { return escapeHtml(s); }

// Small "Retry" affordance appended to an error alert/summary — re-runs the
// failed step with the details still in the form (free-tier 502s usually
// succeed on a second attempt).
function appendRetryBtn(host, label, fn) {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'ghost';
  b.style.cssText = 'margin-left:10px;padding:4px 12px;font-size:12px;vertical-align:middle;';
  b.textContent = label;
  b.addEventListener('click', fn);
  host.appendChild(b);
}

// ---------- wizard state ----------
// One group per scanned pipe: token + plan rows + apply controls.
const wizGroups = new Map();
let wizUsers = null;   // response of /api/wizard/users (resolved users + membership)
let wizOperation = 'replace';

function setWizardOperation(operation) {
  wizOperation = operation === 'add' ? 'add' : (operation === 'assign' ? 'assign' : 'replace');
  $('operationSelect').value = wizOperation;
  const adding = wizOperation === 'add';
  const assigning = wizOperation === 'assign';
  $('oldUserCol').classList.toggle('hidden', assigning);
  $('clientTextCol').classList.toggle('hidden', !assigning);
  $('operationDescription').textContent = assigning
    ? 'Type the client name as it shows in card titles. Short names can match other clients.'
    : (adding
      ? 'The current person stays. The new person joins them.'
      : 'Their roles move to the person on the right.');
  document.querySelectorAll('#operationCards button').forEach(b => {
    const on = b.dataset.op === wizOperation;
    b.classList.toggle('on', on);
    b.setAttribute('aria-checked', on ? 'true' : 'false');
  });
  $('step1Title').textContent = assigning ? "Whose client, and who's joining?"
    : (adding ? 'Add someone alongside an assignee' : "Who's being replaced?");
  $('oldUserLabel').textContent = adding ? 'Existing assignee' : 'Remove user';
  $('newUserLabel').textContent = assigning ? 'Person to add' : (adding ? 'Assignee to add' : 'Add user');
  $('oldUser').placeholder = adding ? 'existing.assignee@upandupgroup.com' : 'leaving@upandupgroup.com';
  $('newUser').placeholder = assigning ? 'person.to.add@upandupgroup.com'
    : (adding ? 'new.assignee@upandupgroup.com' : 'replacement@upandupgroup.com');
  $('resolvedOperationLabel').textContent = assigning ? 'Add to client cards' : (adding ? 'Add alongside' : 'Swap');
  $('roleListLabel').textContent = (adding || assigning) ? 'Roles to add' : 'Roles to swap';
  $('roleHelp').textContent = assigning
    ? 'Tick the roles to add them to on every matching card.'
    : (adding
      ? 'Tick the roles to add them to. Existing assignees stay.'
      : 'Tick the roles they hold, such as Account Manager. Fewer roles, faster search.');
  $('oldUser').value = '';
  $('newUser').value = '';
  $('clientText').value = '';
  clearAlerts('usersAlerts');
  $('usersStatus').textContent = '';
  $('pipePickList').innerHTML = '';
  $('rolePickList').innerHTML = '';
  $('phasePickList').innerHTML = '';
  $('pipeGroups').innerHTML = '';
  $('scanSummary').className = 'alert hidden';
  $('childBoardsAlert').classList.add('hidden');
  ['pipesPanel', 'phasesPanel', 'resultsPanel'].forEach(id => $(id).classList.add('hidden'));
  wizGroups.clear();
  wizUsers = null;
  wizCoverBatchId = null;
  $('coverSaveCb').checked = false;
  $('coverFields').classList.add('hidden');
  $('coverName').value = '';
  $('coverEnd').value = '';
  (assigning ? $('clientText') : $('oldUser')).focus();
}

$('operationSelect').addEventListener('change', (event) => {
  setWizardOperation(event.target.value);
});
document.querySelectorAll('#operationCards button').forEach(b => {
  b.addEventListener('click', () => {
    if (b.dataset.op !== wizOperation) setWizardOperation(b.dataset.op);
  });
});

// Upgrade a busy-status message if a single call drags on — the free-tier
// server sleeps after ~15 min idle and takes ~30–60s to wake.
function slowHint(statusId, baseMsg) {
  const t = setTimeout(() => {
    const el = $(statusId);
    if (el && el.textContent === baseMsg) {
      el.textContent = baseMsg + ' Still working \u2014 the server may be waking up (~30\u201360s).';
    }
  }, 8000);
  return () => clearTimeout(t);
}

// ---------- step 1: resolve users ----------
$('usersBtn').addEventListener('click', async () => {
  clearAlerts('usersAlerts');
  ['pipesPanel', 'phasesPanel', 'resultsPanel'].forEach(id => $(id).classList.add('hidden'));
  const oldUser = $('oldUser').value.trim();
  const newUser = $('newUser').value.trim();
  const clientText = $('clientText').value.trim();
  if (wizOperation === 'assign') {
    if (!clientText || !newUser) {
      $('usersAlerts').appendChild(alertEl('error', 'Enter both the client name to match and the person to add.'));
      return;
    }
  } else if (!oldUser || !newUser) {
    $('usersAlerts').appendChild(alertEl('error', wizOperation === 'add'
      ? 'Enter both the person whose jobs should be found and the person to add.'
      : 'Both the remove user and the add user are required.'));
    return;
  }
  const baseMsg = wizOperation === 'assign' ? 'Resolving user\u2026' : 'Resolving users\u2026';
  setBusy('usersSpin', 'usersStatus', true, baseMsg);
  const cancelHint = slowHint('usersStatus', baseMsg);
  try {
    let data;
    if (wizOperation === 'assign') {
      const resp = await api('/api/assign/users', {
        user: newUser, org_id: $('orgId').value.trim() || null,
      });
      data = {
        operation: 'assign', old_user: null, new_user: resp.user,
        pipes: resp.pipes, match_text: clientText,
      };
    } else {
      data = await api('/api/wizard/users', {
        old_user: oldUser, new_user: newUser, operation: wizOperation,
        org_id: $('orgId').value.trim() || null,
      });
    }
    wizUsers = data;
    wizCoverBatchId = null;      // new user pair = new cover batch
    $('coverName').value = '';   // re-prefill from the new names on confirm
    setBusy('usersSpin', 'usersStatus', false, '');
    renderResolvedUsers(data);
    renderPipePick(data);
    $('pipesPanel').classList.remove('hidden');
    $('pipesPanel').scrollIntoView({ behavior: 'smooth', block: 'start' });
  } catch (e) {
    setBusy('usersSpin', 'usersStatus', false, '');
    const al = alertEl('error', escapeHtml(e.message));
    appendRetryBtn(al, 'Retry', () => $('usersBtn').click());
    $('usersAlerts').appendChild(al);
  } finally {
    cancelHint();
  }
});

function renderResolvedUsers(data) {
  const oldU = data.old_user, newU = data.new_user;
  const operation = data.operation || wizOperation;
  if (operation === 'assign') {
    $('resolvedUsers').innerHTML = `
      <div class="user">
        <b>Cards mentioning \u201c${escapeHtml(data.match_text || '')}\u201d</b>
        <span class="email">card titles</span>
      </div>
      <span class="arrow">+</span>
      <div class="user">
        <b>${escapeHtml(newU.name || '(no name)')}</b>
        <span class="email">${escapeHtml(newU.email)}</span>
      </div>
    `;
    return;
  }
  $('resolvedUsers').innerHTML = `
    <div class="user">
      <b>${escapeHtml(oldU.name || '(no name)')}</b>
      <span class="email">${escapeHtml(oldU.email)}</span>
    </div>
    <span class="arrow">${operation === 'add' ? '+' : '→'}</span>
    <div class="user">
      <b>${escapeHtml(newU.name || '(no name)')}</b>
      <span class="email">${escapeHtml(newU.email)}</span>
    </div>
  `;
}

function renderPipePick(data) {
  const host = $('pipePickList');
  host.innerHTML = '';
  const pipes = data.pipes || [];
  pipes.forEach(p => {
    const row = document.createElement('label');
    row.className = 'row-item';
    row.innerHTML = `
      <input type="checkbox" data-pipe="${escapeAttr(p.id)}">
      <span class="name">${escapeHtml(p.name)}</span>
    `;
    host.appendChild(row);
  });
  $('pipesBtn').disabled = pipes.length === 0;
}

function getSelectedPipeIds() {
  return Array.from(document.querySelectorAll('#pipePickList input[type=checkbox]:checked'))
    .map(cb => cb.dataset.pipe);
}

// ---------- step 2 -> 3: phases across the selected pipes ----------
$('pipesBtn').addEventListener('click', async () => {
  clearAlerts('pipesAlerts');
  ['phasesPanel', 'resultsPanel'].forEach(id => $(id).classList.add('hidden'));
  const pipeIds = getSelectedPipeIds();
  if (!pipeIds.length) {
    $('pipesAlerts').appendChild(alertEl('error', 'Tick at least one pipe.'));
    return;
  }
  const baseMsg = 'Collecting phases across the selected pipes\u2026';
  setBusy('pipesSpin', 'pipesStatus', true, baseMsg);
  const cancelHint = slowHint('pipesStatus', baseMsg);
  try {
    const data = await api('/api/wizard/phases', { pipe_ids: pipeIds });
    setBusy('pipesSpin', 'pipesStatus', false, '');
    (data.errors || []).forEach(w => $('pipesAlerts').appendChild(alertEl('warn', escapeHtml(w))));
    renderPhasePick(data.phases_by_pipe || []);
    renderRolePick(data.roles_by_pipe || []);
    $('phasesPanel').classList.remove('hidden');
    const restore = _pendingRestore;
    _pendingRestore = null;
    if (restore) {
      applySelection(restore);
      runWizardScan();
    } else {
      $('phasesPanel').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  } catch (e) {
    _pendingRestore = null;
    setBusy('pipesSpin', 'pipesStatus', false, '');
    const al = alertEl('error', escapeHtml(e.message));
    appendRetryBtn(al, 'Retry', () => $('pipesBtn').click());
    $('pipesAlerts').appendChild(al);
  } finally {
    cancelHint();
  }
});

// When "Add these boards" reloads step 3, keep what was ticked, tick the
// same roles on the newly added boards, then search again.
let _pendingRestore = null;

function snapshotSelection() {
  const roles = new Set(), roleKeys = new Set(), phases = new Map();
  document.querySelectorAll('#rolePickList input[type=checkbox]:checked').forEach(cb => {
    roles.add(`${cb.dataset.pipe}|${cb.dataset.role}`);
    roleKeys.add(cb.dataset.role);
  });
  document.querySelectorAll('#phasePickList input[type=checkbox]').forEach(cb => {
    phases.set(`${cb.dataset.pipe}|${cb.dataset.phase}`, cb.checked);
  });
  return { roles, roleKeys, phases };
}

// Role keys are the lower-cased role names (see _norm_role_label).
function roleKey(label) {
  return String(label || '').trim().toLowerCase().replace(/\s+/g, ' ').replace(/\(s\)$/, '').trim();
}

function applySelection(r) {
  const all = Array.from(document.querySelectorAll('#rolePickList input[type=checkbox]'));
  all.forEach(cb => {
    const pid = cb.dataset.pipe;
    cb.checked = r.prev.roles.has(`${pid}|${cb.dataset.role}`)
      || (r.newPipes.has(pid) && r.roleKeys.has(cb.dataset.role));
  });
  // An added board with none of those roles would otherwise not be
  // searched at all: tick all of its roles instead.
  r.newPipes.forEach(pid => {
    const mine = all.filter(cb => cb.dataset.pipe === pid);
    if (mine.length && !mine.some(cb => cb.checked)) mine.forEach(cb => { cb.checked = true; });
  });
  document.querySelectorAll('#phasePickList input[type=checkbox]').forEach(cb => {
    const k = `${cb.dataset.pipe}|${cb.dataset.phase}`;
    if (r.prev.phases.has(k)) cb.checked = r.prev.phases.get(k);
  });
}

// Phases grouped by pipe: exclusions apply per pipe, so skipping
// "Completed" under Creative doesn't touch other pipes' phases.
function renderPhasePick(phasesByPipe) {
  const host = $('phasePickList');
  host.innerHTML = '';
  let total = 0, sug = 0;
  phasesByPipe.forEach(entry => {
    if (!entry.phases || !entry.phases.length) return;
    const head = document.createElement('div');
    head.className = 'row-head';
    head.textContent = entry.pipe_name;
    host.appendChild(head);
    entry.phases.forEach(ph => {
      total++;
      if (ph.suggested) sug++;
      const row = document.createElement('label');
      row.className = 'row-item';
      row.innerHTML = `
        <input type="checkbox" data-pipe="${escapeAttr(entry.pipe_id)}" data-phase="${escapeAttr(ph.name)}" ${ph.suggested ? 'checked' : ''}>
        <span class="name">${escapeHtml(ph.name)}</span>
        ${ph.suggested ? '<span class="pill">auto</span>' : ''}
      `;
      host.appendChild(row);
    });
  });
  if (!total) {
    host.innerHTML = '<div class="small" style="padding:10px 14px;">No phases found on the selected pipes.</div>';
  }
}

// {pipe_id: [phase names]} — ticked = excluded, per pipe.
function getExcludedPhasesByPipe() {
  const map = {};
  document.querySelectorAll('#phasePickList input[type=checkbox]').forEach(cb => {
    const pid = cb.dataset.pipe;
    map[pid] = map[pid] || [];
    if (cb.checked) map[pid].push(cb.dataset.phase);
  });
  return map;
}

// Roles grouped by pipe: the same human role (e.g. Reviewer) can exist on
// several pipes — ticking it under Creative narrows only Creative's scan.
function renderRolePick(rolesByPipe) {
  const host = $('rolePickList');
  host.innerHTML = '';
  let any = false;
  rolesByPipe.forEach(entry => {
    if (!entry.roles || !entry.roles.length) return;
    const head = document.createElement('div');
    head.className = 'row-head';
    head.textContent = entry.pipe_name;
    host.appendChild(head);
    entry.roles.forEach(r => {
      any = true;
      const row = document.createElement('label');
      row.className = 'row-item';
      row.innerHTML = `
        <input type="checkbox" data-pipe="${escapeAttr(entry.pipe_id)}" data-role="${escapeAttr(r.key)}">
        <span class="name">${escapeHtml(r.label)}</span>
      `;
      host.appendChild(row);
    });
  });
  if (!any) {
    host.innerHTML = '<div class="small" style="padding:10px 14px;">No assignee fields found on the selected pipes.</div>';
  }
}

// {pipe_id: [role keys]} — only ticked roles, per pipe.
function getSelectedRolesByPipe() {
  const map = {};
  document.querySelectorAll('#rolePickList input[type=checkbox]:checked').forEach(cb => {
    (map[cb.dataset.pipe] = map[cb.dataset.pipe] || []).push(cb.dataset.role);
  });
  return map;
}

// ---------- step 3 -> 4: multi-pipe field-level scan ----------
let _scanError = null;
let _scanAborter = null;
let _scanCancelled = false;

$('scanBtn').addEventListener('click', runWizardScan);
$('scanCancelBtn').addEventListener('click', () => {
  if (_scanAborter) { _scanCancelled = true; _scanAborter.abort(); }
});

// Live progress state for the scan status line.
const _scanProg = { startedAt: 0, lastEventAt: 0, stage: '', ticker: null };
const SCAN_STALL_LIMIT_MS = 120000;  // no data for 2 min = give up

function _fmtElapsed(ms) {
  const s = Math.floor(ms / 1000);
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
}

function _scanTick() {
  const now = Date.now();
  const idleMs = now - _scanProg.lastEventAt;
  let msg = `${_scanProg.stage || 'Working'} \u00b7 ${_fmtElapsed(now - _scanProg.startedAt)}`;
  if (idleMs > 15000) {
    msg += ' \u00b7 still waiting on Pipefy\u2026';
  }
  $('scanStatus').textContent = msg;
}

function _scanStage(stage) {
  _scanProg.stage = stage;
  _scanProg.lastEventAt = Date.now();
  _scanTick();
}

async function runWizardScan() {
  clearAlerts('phasesAlerts');
  const pipeIds = getSelectedPipeIds();
  if (!pipeIds.length) {
    $('phasesAlerts').appendChild(alertEl('error', 'No boards selected. Go back to step 2.'));
    return;
  }
  const roleBoxes = document.querySelectorAll('#rolePickList input[type=checkbox]');
  if (roleBoxes.length && !document.querySelectorAll('#rolePickList input[type=checkbox]:checked').length) {
    $('phasesAlerts').appendChild(alertEl('error', 'Tick at least one role to search.'));
    return;
  }
  wizGroups.clear();
  _scanError = null;
  _appliedTotal = 0;
  resetZiflow();
  $('pipeGroups').innerHTML = '';
  const sum = $('scanSummary');
  sum.className = 'alert';
  sum.classList.remove('hidden');
  $('childBoardsAlert').classList.add('hidden');
  sum.textContent = wizOperation === 'assign'
    ? 'Scanning for cards that mention the client…'
    : (wizOperation === 'add'
      ? 'Scanning for jobs where a co-assignee can be added…'
      : 'Searching. Jobs appear below as they are found…');
  $('resultsPanel').classList.remove('hidden');
  $('resultsTitle').textContent = wizOperation === 'assign' ? 'Matching cards'
    : (wizOperation === 'add' ? 'Jobs ready for co-assignment' : 'Check their jobs');
  $('resultsHint').textContent = 'Nothing changes until you apply';
  $('resultsPanel').scrollIntoView({ behavior: 'smooth', block: 'start' });
  setBusy('scanSpin', 'scanStatus', true, 'Contacting server…');
  $('scanBtn').disabled = true;
  _scanCancelled = false;
  $('scanCancelBtn').classList.remove('hidden');
  startLogPolling();

  // Progress ticker + stall watchdog: the elapsed clock reassures the user
  // during long stretches (cold start, big pipes); if the stream goes fully
  // silent for 2 minutes we abort instead of spinning forever.
  _scanProg.startedAt = _scanProg.lastEventAt = Date.now();
  _scanProg.stage = 'Contacting server (may take ~30\u201360s if it was asleep)';
  const aborter = new AbortController();
  _scanAborter = aborter;
  _scanProg.ticker = setInterval(() => {
    _scanTick();
    if (Date.now() - _scanProg.lastEventAt > SCAN_STALL_LIMIT_MS) {
      aborter.abort();
    }
  }, 1000);

  try {
    const isAssign = wizOperation === 'assign';
    const endpoint = appUrl(isAssign ? '/api/assign/scan/stream' : '/api/wizard/scan/stream');
    const payload = isAssign ? {
      user: $('newUser').value.trim(),
      match_text: (wizUsers && wizUsers.match_text) || $('clientText').value.trim(),
      org_id: $('orgId').value.trim() || null,
      pipe_ids: pipeIds,
      exclude_phases_by_pipe: getExcludedPhasesByPipe(),
      roles_by_pipe: getSelectedRolesByPipe(),
      throttle_ms: parseInt($('throttleMs').value, 10) || 0,
      max_age_days: parseInt($('maxAgeSel').value, 10) || 0,
    } : {
      old_user: $('oldUser').value.trim(),
      new_user: $('newUser').value.trim(),
      operation: wizOperation,
      org_id: $('orgId').value.trim() || null,
      pipe_ids: pipeIds,
      exclude_phases_by_pipe: getExcludedPhasesByPipe(),
      roles_by_pipe: getSelectedRolesByPipe(),
      throttle_ms: parseInt($('throttleMs').value, 10) || 0,
      max_age_days: parseInt($('maxAgeSel').value, 10) || 0,
    };
    const resp = await fetch(endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      signal: aborter.signal,
      body: JSON.stringify(payload),
    });
    if (resp.status === 401) { showGate(); return; }
    if (!resp.ok || !resp.body) {
      const data = await resp.json().catch(() => ({}));
      throw new Error(data.error || ('HTTP ' + resp.status));
    }
    _scanStage('Resolving user');
    const reader = resp.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buf = '';
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      _scanProg.lastEventAt = Date.now();
      buf += decoder.decode(value, { stream: true });
      let nl;
      while ((nl = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, nl).trim();
        buf = buf.slice(nl + 1);
        if (!line) continue;
        try { handleScanEvent(JSON.parse(line)); } catch (_) {}
      }
    }
    buf = buf.trim();
    if (buf) { try { handleScanEvent(JSON.parse(buf)); } catch (_) {} }
    if (_scanError) throw new Error(_scanError);
    setBusy('scanSpin', 'scanStatus', false,
      `Scan complete in ${_fmtElapsed(Date.now() - _scanProg.startedAt)}. Review below.`);
  } catch (e) {
    setBusy('scanSpin', 'scanStatus', false, '');
    const s = $('scanSummary');
    if (_scanCancelled) {
      s.className = 'alert warn';
      s.textContent = 'Search cancelled. Results above are partial. ';
      appendRetryBtn(s, 'Rescan', runWizardScan);
    } else {
      s.className = 'alert error';
      s.textContent = ((e && e.name === 'AbortError')
        ? `Scan stopped: no response from the server for ${_fmtElapsed(SCAN_STALL_LIMIT_MS)}. `
          + 'The results below may be incomplete. Try again, or search fewer boards at once. '
        : 'Scan failed: ' + (e.message || e) + ' ');
      appendRetryBtn(s, 'Retry scan', runWizardScan);
    }
  } finally {
    clearInterval(_scanProg.ticker);
    _scanProg.ticker = null;
    _scanAborter = null;
    $('scanCancelBtn').classList.add('hidden');
    $('scanBtn').disabled = false;
  }
}

// Summary card shown when a scan completes with matches (replaces the
// plain alert). Flat slipstream coral — count badge, coral name, one chip
// per pipe (click scrolls to that pipe's group).
let _appliedTotal = 0;

function renderScanCard(host, totalPlans, withJobs) {
  const who = (wizUsers && wizUsers.old_user) ? (wizUsers.old_user.name || wizUsers.old_user.email) : 'This user';
  const target = wizUsers ? (wizUsers.new_user.name || wizUsers.new_user.email) : 'the new assignee';
  const matchText = (wizUsers && wizUsers.match_text) || '';
  const sub = (withJobs.length === 1 ? 'All within one pipe. ' : `Across ${withJobs.length} pipes. `)
    + (wizOperation === 'assign'
      ? `Review each match before adding ${target} to the selected role(s).`
      : (wizOperation === 'add'
        ? `Review each match before adding ${target}; client and product filters are optional.`
        : 'Review each match and apply where the fit is right.'));
  const headline = wizOperation === 'assign'
    ? `<span class="who">${escapeHtml(target)}</span> can be added to ${totalPlans} card${totalPlans === 1 ? '' : 's'} mentioning \u201c${escapeHtml(matchText)}\u201d`
    : (wizOperation === 'add'
      ? `<span class="who">${escapeHtml(target)}</span> can be added to ${totalPlans} job${totalPlans === 1 ? '' : 's'} held by ${escapeHtml(who)}`
      : `<span class="who">${escapeHtml(who)}</span> matched ${totalPlans} job${totalPlans === 1 ? '' : 's'}`);
  host.className = 'scan-card';
  host.innerHTML = `
    <div class="sc-body">
      <div class="sc-count">${totalPlans}</div>
      <div>
        <div class="sc-head">${headline}</div>
        <div class="sc-sub">${escapeHtml(sub)}</div>
        <div class="sc-chips">
          ${withJobs.map(g => `
            <button type="button" class="sc-chip" data-pipe="${escapeAttr(g.id)}">
              <span class="dot"></span>${escapeHtml(g.name)}&nbsp;<b>${g.plans}</b>
            </button>
          `).join('')}
        </div>
      </div>
    </div>
    <div class="sc-foot">
      <span class="note" id="scFootNote">Nothing has been submitted yet.</span>
      <button type="button" class="danger" id="scReviewBtn">Review matches</button>
    </div>
  `;
  host.querySelectorAll('.sc-chip').forEach(chip => {
    chip.addEventListener('click', () => {
      const g = wizGroups.get(chip.dataset.pipe);
      if (g) g.el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  });
  const rb = host.querySelector('#scReviewBtn');
  rb.addEventListener('click', () => {
    const first = withJobs[0] && wizGroups.get(withJobs[0].id);
    if (first) first.el.scrollIntoView({ behavior: 'smooth', block: 'start' });
  });
}

function handleScanEvent(evt) {
  const g = evt.pipe_id ? wizGroups.get(evt.pipe_id) : null;
  switch (evt.type) {
    case 'pipe_start':
      createPipeGroup(evt);
      _scanStage(`Scanning ${evt.pipe_name}`);
      break;
    case 'phase_skip':
      if (g) { g.skipped++; updateGroupStatus(g); }
      break;
    case 'phase_scan_start':
      if (g) { g.scanning++; updateGroupStatus(g); }
      break;
    case 'plan':
      if (g) addPlanToGroup(g, evt.plan);
      break;
    case 'progress':
    case 'summary':
      if (g) {
        g.scanned = evt.cards_scanned ?? g.scanned;
        updateGroupStatus(g);
        _scanStage(`Scanning ${g.name}: ${g.scanned} card${g.scanned === 1 ? '' : 's'} checked`);
      }
      break;
    case 'pipe_done':
      if (g) finalizePipeGroup(g, evt);
      break;
    case 'pipe_error':
      pipeGroupError(evt);
      break;
    case 'child_boards_warning':
      renderChildBoardsWarning(evt);
      break;
    case 'ziflow_enabled':
      zfState = 'checking';
      break;
    case 'ziflow_checking':
      _scanStage('Checking their Ziflow reviews');
      break;
    case 'ziflow_plan':
      zfPlanReady(evt);
      break;
    case 'ziflow_error':
      zfState = 'error';
      paintAllZf();
      renderZiflowError(evt.message);
      zfRunPending();
      break;
    case 'all_done': {
      const s = $('scanSummary');
      const withJobs = Array.from(wizGroups.values()).filter(x => x.plans > 0);
      if (evt.total_plans) {
        renderScanCard(s, evt.total_plans, withJobs);
      } else {
        s.className = 'alert ok';
        s.textContent = wizOperation === 'assign'
          ? 'No matching cards need this person added (outside the excluded phases).'
          : (wizOperation === 'add'
            ? 'No matching jobs need this co-assignee (outside the excluded phases).'
            : 'No jobs found in the selected pipes (outside the excluded phases).');
      }
      break;
    }
    case 'error':
      _scanError = evt.message || 'Scan failed.';
      break;
    default:
      break;
  }
}

// ---------- Ziflow reviews (replace mode) ----------
// The scan plans which open Ziflow review stages move to the new person.
// Each job row shows its own Ziflow stages; the Apply dialog asks whether to
// move them; after Apply, the jobs it changed move in the background and
// each row shows how it went, with Retry for stages that didn't move.
let zfPlan = null;
let zfState = 'off';              // off | checking | ready | error
let zfByCard = new Map();         // job card id -> planned stage changes
const zfCardRuns = new Map();     // job card id -> {results: Map(key -> item), activeRun, lastRun}
const zfRuns = new Map();         // run id -> {g, timer}
let _zfPending = [];              // applies made while Ziflow was still being checked
let _zfBaseTitle = '';

function zfName(label) {
  const s = String(label || '').trim();
  const i = s.indexOf(' <');
  return (i > 0 ? s.slice(0, i) : s) || 'the new person';
}

function zfPlural(n, one, many) { return `${n} ${n === 1 ? one : (many || one + 's')}`; }

function zfColumnOn() { return ['replace', 'add', 'assign'].includes(wizOperation) && zfState !== 'off'; }

// Replace moves reviews; Add co-assignee and Add to a client's cards add them.
function zfAdding() { return zfPlan ? zfPlan.kind === 'add' : wizOperation !== 'replace'; }

function resetZiflow() {
  zfPlan = null;
  zfState = 'off';
  zfByCard = new Map();
  _zfPending = [];
  zfRuns.forEach(r => clearTimeout(r.timer));
  zfRuns.clear();
  zfCardRuns.clear();
  const c = $('ziflowCard');
  c.innerHTML = '';
  c.classList.add('hidden');
  $('zfDevSkipped').textContent = 'Run a search to see which Ziflow reviews were left alone and why.';
}

function zfPlanReady(evt) {
  zfPlan = evt;
  zfState = 'ready';
  zfByCard = new Map();
  (evt.changes || []).forEach(c => {
    const id = String(c.card_id || '');
    if (!id) return;
    if (!zfByCard.has(id)) zfByCard.set(id, []);
    zfByCard.get(id).push(c);
  });
  paintAllZf();
  renderZfDevSkipped();
  zfRunPending();
}

function zfCard(id) {
  id = String(id);
  if (!zfCardRuns.has(id)) zfCardRuns.set(id, { results: new Map(), activeRun: null, lastRun: null });
  return zfCardRuns.get(id);
}

function zfCellHtml(cardId) {
  const id = String(cardId);
  const total = (zfByCard.get(id) || []).length;
  const st = zfCardRuns.get(id);
  if (st && (st.activeRun || st.results.size)) {
    const vals = Array.from(st.results.values());
    const moved = vals.filter(r => r.result === 'done' || r.result === 'already done').length;
    const failed = vals.filter(r => r.result === 'failed');
    const skipped = vals.filter(r => r.result === 'skipped');
    const adding = zfAdding();
    if (st.activeRun) return `<span class="zf-n"><i></i>${adding ? 'Adding' : 'Moving'}, ${moved} of ${total}</span>`;
    const verb = adding ? 'added' : 'moved';
    let h = `<span class="zf-n">${moved === total ? `${moved} ${verb}` : `${moved} of ${total} ${verb}`}</span>`;
    if (failed.length) {
      const miss = adding ? (failed.length === 1 ? "wasn't added" : "weren't added") : "didn't move";
      h += `<div class="zf-err small">${escapeHtml(failed.map(f => f.stage).join(', '))} ${miss}</div>` +
        `<button type="button" class="ghost sm zf-retry" data-run-id="${escapeAttr(st.lastRun || '')}">Retry</button>`;
    }
    if (skipped.length) {
      h += `<div class="small" style="color: var(--muted);">${escapeHtml(skipped.map(f => f.stage).join(', '))} changed since the search, so left as is</div>`;
    }
    return h;
  }
  if (zfState === 'checking') return '<span class="zf-none">Checking…</span>';
  if (zfState === 'error') return '<span class="zf-none">Couldn’t check</span>';
  return total ? `<span class="zf-n"><i></i>${zfPlural(total, 'stage')}</span>` : '<span class="zf-none">None</span>';
}

function zfStagesHtml(cardId) {
  const list = zfByCard.get(String(cardId)) || [];
  if (!list.length) return '';
  const who = escapeHtml(zfName(zfPlan && zfPlan.new));
  const chips = list.map(x => x.status === 'in_progress'
    ? `<span class="zf-chip now" title="Reviewing now">${escapeHtml(x.stage)}</span>`
    : `<span class="zf-chip">${escapeHtml(x.stage)}</span>`).join('');
  const prim = list.filter(x => x.primary).length;
  const primText = !prim ? '' : `${who} becomes primary decision maker on ` +
    (prim === list.length ? (prim === 1 ? 'it' : `all ${prim}`) : `${prim} of them`) + '.';
  const adding = zfAdding();
  const note = adding ? `${who} gets the same rights as ${escapeHtml(zfAnchorText())}. Primary decision maker stays the same.` : primText;
  return `<div class="zf-stages"><div class="lbl">${adding ? `Ziflow review stages ${who} joins` : `Ziflow review stages that move to ${who}`}</div>` +
    `<div class="zf-chips">${chips}</div>` +
    (note ? `<div class="small" style="margin-top: 6px; color: var(--muted);">${note}</div>` : '') + '</div>';
}

// Whose rights the added person copies, for the add modes.
function zfAnchorText() {
  return wizOperation === 'add' && zfPlan && zfPlan.old ? zfName(zfPlan.old) : 'the person already in that role';
}

function paintAllZf() {
  document.querySelectorAll('#pipeGroups td.zf-cell').forEach(td => {
    const id = td.dataset.cardId;
    td.innerHTML = zfCellHtml(id);
    const tr = td.closest('tr');
    const det = tr && tr.nextElementSibling;
    const slot = det && det.querySelector('.zf-stages-slot');
    if (slot) slot.innerHTML = zfStagesHtml(id);
  });
}

function zfSkippedHtml(skipped) {
  if (!skipped || !skipped.length) return 'Nothing was left alone.';
  const byReason = new Map();
  skipped.forEach(x => {
    if (!byReason.has(x.reason)) byReason.set(x.reason, []);
    byReason.get(x.reason).push(x);
  });
  return '<ul style="margin: 0; padding-left: 18px;">' + Array.from(byReason.entries()).map(([reason, items]) =>
    `<li><b>${escapeHtml(reason)}</b> (${items.length})<ul>` +
    items.slice(0, 30).map(x => `<li>${escapeHtml(x.proof)}${x.stage ? `, ${escapeHtml(x.stage)}` : ''}</li>`).join('') +
    (items.length > 30 ? `<li>and ${items.length - 30} more</li>` : '') + '</ul></li>').join('') + '</ul>';
}

function renderZfDevSkipped() {
  $('zfDevSkipped').innerHTML = zfSkippedHtml(zfPlan && zfPlan.skipped);
}

function renderZiflowError(message) {
  const c = $('ziflowCard');
  c.innerHTML = `<h3>Ziflow reviews</h3><p class="zf-err">${escapeHtml(message || "Couldn't check Ziflow reviews.")} ` +
    `Slipstream changes still work; Ziflow reviewers would need moving by hand.</p>`;
  c.classList.remove('hidden');
}

// What the Apply dialog says about Ziflow for the ticked jobs (null: say nothing).
function zfConfirmInfo(ids) {
  if (!zfColumnOn()) return null;
  const adding = zfAdding();
  const title = adding ? 'Also add them to Ziflow reviews' : 'Also move their Ziflow reviews';
  if (zfState === 'error') {
    return { title, enabled: false, text: adding
      ? "Ziflow couldn't be checked, so they won't be added to reviews. Add them by hand in Ziflow."
      : "Ziflow couldn't be checked, so their reviews won't move. Move them by hand in Ziflow." };
  }
  if (zfState === 'checking') {
    return { title, enabled: true, text: adding
      ? 'Still checking Ziflow. They join the reviews on these jobs as soon as that finishes.'
      : 'Still checking Ziflow. Their reviews on these jobs move as soon as that finishes.' };
  }
  const picked = ids.map(String).filter(id => (zfByCard.get(id) || []).length);
  if (!picked.length) return null;
  const stages = picked.reduce((n, id) => n + zfByCard.get(id).length, 0);
  const prim = picked.reduce((n, id) => n + zfByCard.get(id).filter(x => x.primary).length, 0);
  const who = zfName(zfPlan && zfPlan.new);
  if (adding) {
    return { title, enabled: true, text: `${zfPlural(stages, 'review stage')} on ${zfPlural(picked.length, 'job')}, ` +
      `with the same rights as ${zfAnchorText()}. Primary decision maker stays the same.` };
  }
  return {
    title,
    enabled: true,
    text: `${zfPlural(stages, 'review stage')} on ${zfPlural(picked.length, 'job')}.` +
      (prim ? ` ${who} becomes primary decision maker on ${prim === stages ? (stages === 1 ? 'it' : `all ${stages}`) : prim}.` : ''),
  };
}

async function maybeStartZiflow(g, applied) {
  if (!g.zfMove) return;
  // An addition saved for undo also saves the Ziflow stages it adds.
  const cover = (applied && applied.cover_saved > 0 && wizCoverBatchId) ? wizCoverBatchId : '';
  // Only the jobs this Apply changed: unticked jobs keep their Ziflow reviewers.
  const cardIds = ((applied && applied.plans) || [])
    .filter(p => p.status === 'ok' || p.status === 'partial')
    .map(p => String(p.card_id));
  if (!cardIds.length) return;
  if (zfState === 'checking') { _zfPending.push({ g, cardIds, cover }); return; }
  if (zfState !== 'ready') return;
  const ids = cardIds.filter(id => (zfByCard.get(id) || []).length);
  if (!ids.length) return;
  ids.forEach(id => { zfCard(id).activeRun = 'starting'; });
  paintAllZf();
  try {
    const data = await api('/api/ziflow/start', {
      token: zfPlan.token, pipe_id: g.id, card_ids: ids, operator_email: operatorEmail, cover_batch: cover,
    });
    if (data.run_id) {
      trackZiflowRun(data.run_id, g, ids);
    } else {
      ids.forEach(id => { zfCard(id).activeRun = null; });
      paintAllZf();
    }
  } catch (e) {
    ids.forEach(id => { zfCard(id).activeRun = null; });
    paintAllZf();
    zfBoardLine(g, `Ziflow didn't start: ${e.message || e}`, true);
  }
}

// The Ziflow run the server started after an Apply.
function followAppliedZiflow(g, data) {
  if (data.ziflow_error) { zfBoardLine(g, `Ziflow didn't start: ${data.ziflow_error}`, true); return; }
  if (!data.ziflow_run_id) return;
  const ids = (data.plans || []).filter(p => p.status === 'ok' || p.status === 'partial')
    .map(p => String(p.card_id)).filter(id => (zfByCard.get(id) || []).length);
  trackZiflowRun(data.ziflow_run_id, g, ids);
}

function zfRunPending() {
  const pending = _zfPending;
  _zfPending = [];
  pending.forEach(({ g, cardIds, cover }) => {
    maybeStartZiflow(g, { plans: cardIds.map(id => ({ card_id: id, status: 'ok' })), cover_saved: cover ? 1 : 0 });
  });
}

function zfBoardLine(g, text, isError) {
  const el = g.el.querySelector('.pg-zf-status');
  if (!el) return;
  el.textContent = text;
  el.classList.toggle('zf-err', !!isError);
}

function trackZiflowRun(runId, g, ids) {
  _watchedJobs.add(runId);
  ids.forEach(id => { zfCard(id).activeRun = runId; });
  zfRuns.set(runId, { g, timer: null });
  paintAllZf();
  zfBoardLine(g, `Ziflow: ${zfAdding() ? 'adding them to' : 'moving'} review stages in the background. You can keep working.`);
  const poll = async () => {
    let run;
    try { run = await api(`/api/ziflow/runs/${encodeURIComponent(runId)}`); }
    catch (e) { run = null; }
    const entry = zfRuns.get(runId);
    if (!entry) return;
    if (run) {
      (run.items || []).forEach(it => { zfCard(it.card_id).results.set(it.key, it); });
      if (run.status === 'running') {
        zfBoardLine(g, `Ziflow: ${run.kind === 'add' ? 'adding them to' : 'moving'} review stages, ${run.finished || 0} of ${run.total} done. You can keep working.`);
      }
    }
    if (!run || run.status === 'running') {
      paintAllZf();
      entry.timer = setTimeout(poll, 2000);
      return;
    }
    ids.forEach(id => {
      const st = zfCard(id);
      if (st.activeRun === runId) st.activeRun = null;
      st.lastRun = runId;
    });
    zfRuns.delete(runId);
    paintAllZf();
    finishZiflowRun(g, run);
  };
  zfRuns.get(runId).timer = setTimeout(poll, 1500);
}

function finishZiflowRun(g, run) {
  markJobSeen(run.id);
  const k = run.counts || {};
  const moved = (k['done'] || 0) + (k['already done'] || 0);
  const failed = k['failed'] || 0;
  const lead = run.retry_of ? 'Ziflow retry' : 'Ziflow';
  const what = run.kind === 'add' ? `added to ${zfPlural(moved, 'review stage')}` : `${zfPlural(moved, 'review stage')} moved`;
  zfBoardLine(g, failed
    ? `${lead}: ${what}, ${failed} didn't go through. Use Retry on the job.`
    : `${lead}: ${what}. Review tasks show in Slipstream within a minute.`, !!failed);
  try { loadHistory(); } catch (e) {}
  try { loadNotifications(); } catch (e) {}
  if (document.hidden) {
    if (!_zfBaseTitle) _zfBaseTitle = document.title;
    document.title = `(1) ${failed ? 'Ziflow needs a retry' : 'Ziflow done'} · ${_zfBaseTitle}`;
  }
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && _zfBaseTitle) {
    document.title = _zfBaseTitle;
    _zfBaseTitle = '';
  }
});

async function retryZiflow(runId, btn) {
  const entry = Array.from(wizGroups.values()).find(gr => gr.el.contains(btn));
  btn.disabled = true;
  try {
    const data = await api('/api/ziflow/retry', { run_id: runId, operator_email: operatorEmail });
    if (!data.run_id) { btn.disabled = false; return; }
    // The cards whose stages failed in that run.
    const ids = [];
    zfCardRuns.forEach((st, id) => {
      if (st.lastRun !== runId) return;
      let had = false;
      st.results.forEach((r, key) => { if (r.result === 'failed') { st.results.delete(key); had = true; } });
      if (had) ids.push(id);
    });
    if (entry) trackZiflowRun(data.run_id, entry, ids);
  } catch (e) {
    btn.disabled = false;
    if (entry) zfBoardLine(entry, `Ziflow retry didn't start: ${e.message || e}`, true);
  }
}

$('pipeGroups').addEventListener('click', (e) => {
  const b = e.target.closest('.zf-retry');
  if (b) retryZiflow(b.dataset.runId, b);
});

// Replace mode: the leaver is Account Manager / Traffic Manager on jobs that
// have child cards on boards that weren't ticked in step 2.
function renderChildBoardsWarning(evt) {
  const box = $('childBoardsAlert');
  const boards = evt.boards || [];
  if (!boards.length) { box.classList.add('hidden'); return; }
  const roles = (evt.roles || []).join(' and ') || 'Account Manager or Traffic Manager';
  const list = boards.map(b =>
    `<li><b>${escapeHtml(b.name)}</b>: child cards on ${b.jobs} job${b.jobs === 1 ? '' : 's'}</li>`).join('');
  box.innerHTML =
    `<b>Some of these jobs have child cards on boards you didn't pick.</b>` +
    `<div style="margin-top:4px;">This person is being replaced as ${escapeHtml(roles)}, and those roles carry over to child cards. ` +
    `Add these boards so they're replaced there too:</div>` +
    `<ul style="margin:6px 0 8px 18px;padding:0;">${list}</ul>` +
    `<button type="button" class="ghost sm" id="childBoardsAdd">Add these boards and search again</button>` +
    `<span class="small" id="childBoardsStatus" style="margin-left:10px;"></span>`;
  box.classList.remove('hidden');
  $('childBoardsAdd').addEventListener('click', () => {
    const prev = snapshotSelection();
    const newPipes = new Set();
    boards.forEach(b => {
      const cb = document.querySelector(`#pipePickList input[data-pipe="${CSS.escape(String(b.id))}"]`);
      if (cb && !cb.checked) { cb.checked = true; newPipes.add(String(b.id)); }
    });
    // On the added boards, tick the roles ticked elsewhere plus the roles
    // the warning is about (Account Manager / Traffic Manager).
    const roleKeys = new Set([...prev.roleKeys, ...(evt.roles || []).map(roleKey)]);
    _pendingRestore = { prev, newPipes, roleKeys };
    $('childBoardsAdd').disabled = true;
    $('childBoardsStatus').textContent = 'Adding the boards and searching again\u2026';
    $('pipesBtn').click();
  });
}

// ---------- per-pipe result groups ----------
function createPipeGroup(evt) {
  const el = document.createElement('section');
  el.className = 'pipe-group';
  el.dataset.pipeId = evt.pipe_id;
  el.innerHTML = `
    <div class="pg-head">
      <h3>${escapeHtml(evt.pipe_name)}</h3>
      ${evt.role ? `<span class="pill">${escapeHtml(evt.role)}</span>` : ''}
      <span class="pg-sub pg-count">scanning…</span>
      <span class="pg-status"></span>
    </div>
    <div class="pg-alert alert error hidden"></div>
    <div class="plan-filters pg-filters hidden" style="margin: 12px 18px 0;">
      <input type="search" class="pg-search" placeholder="Search cards…" autocomplete="off">
      <div class="filter-dd" data-attr="client">
        <button type="button" class="filter-dd-btn" aria-haspopup="true" aria-expanded="false">
          Client <span class="dd-badge">All</span> <span class="dd-caret">▾</span>
        </button>
        <div class="filter-dd-panel" hidden><div class="dd-list"></div></div>
      </div>
      <div class="filter-dd" data-attr="product">
        <button type="button" class="filter-dd-btn" aria-haspopup="true" aria-expanded="false">
          Product <span class="dd-badge">All</span> <span class="dd-caret">▾</span>
        </button>
        <div class="filter-dd-panel" hidden><div class="dd-list"></div></div>
      </div>
      <span class="small pg-filter-count"></span>
    </div>
    <div class="pg-body hidden">
      <table>
        <thead>
          <tr>
            <th style="width: 34px; text-align: center;"><input type="checkbox" class="pg-select-all" checked title="Select / deselect all"></th>
            <th style="width: 36px;">#</th>
            <th>Card</th>
            <th style="width: 180px;">Phase</th>
            <th>Change</th>
            ${zfColumnOn() ? '<th style="width: 140px;">Ziflow</th>' : ''}
            <th style="width: 96px;">Status</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
    <div class="pg-empty hidden"></div>
    <div class="pg-actions hidden">
      <button class="danger pg-apply" disabled>${wizOperation === 'replace' ? 'Apply changes…' : 'Add co-assignee…'}</button>
      <button class="ghost pg-cancel hidden">Cancel</button>
      <span class="spinner pg-spin"></span>
      <span class="small pg-apply-status"></span>
      <span class="small pg-zf-status"></span>
    </div>
  `;
  $('pipeGroups').appendChild(el);
  const g = {
    id: evt.pipe_id, name: evt.pipe_name, role: evt.role || '',
    token: null, plans: 0, scanned: 0, skipped: 0, scanning: 0, done: false,
    el,
    tbody: el.querySelector('tbody'),
    body: el.querySelector('.pg-body'),
    empty: el.querySelector('.pg-empty'),
    actions: el.querySelector('.pg-actions'),
    applyBtn: el.querySelector('.pg-apply'),
    cancelBtn: el.querySelector('.pg-cancel'),
    applyStatus: el.querySelector('.pg-apply-status'),
    spin: el.querySelector('.pg-spin'),
    alertBox: el.querySelector('.pg-alert'),
    count: el.querySelector('.pg-count'),
    status: el.querySelector('.pg-status'),
    filters: el.querySelector('.pg-filters'),
    filterText: '',
    hidden: { client: new Set(), product: new Set() },
  };
  g.applyBtn.addEventListener('click', () => askApplyGroup(g));
  g.cancelBtn.addEventListener('click', async () => {
    if (!g.applyId) return;
    g.cancelBtn.disabled = true;
    g.cancelBtn.textContent = 'Cancelling…';
    try { await api('/api/apply/cancel', { apply_id: g.applyId, operator_email: operatorEmail }); } catch (e) { /* apply may already be done */ }
  });
  el.querySelector('.pg-select-all').addEventListener('change', (e) => {
    g.tbody.querySelectorAll('tr.plan-row .card-pick:not(:disabled)').forEach(b => {
      if (b.closest('tr').style.display !== 'none') b.checked = e.target.checked;
    });
    updateGroupSelection(g);
  });
  g.tbody.addEventListener('change', (e) => {
    if (e.target.classList && e.target.classList.contains('card-pick')) updateGroupSelection(g);
  });
  // Filter wiring: text search + client/product dropdowns, all scoped to this group.
  el.querySelector('.pg-search').addEventListener('input', (e) => {
    g.filterText = (e.target.value || '').toLowerCase();
    applyGroupFilter(g);
  });
  el.querySelectorAll('.filter-dd').forEach(dd => {
    const btn = dd.querySelector('.filter-dd-btn');
    const panel = dd.querySelector('.filter-dd-panel');
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const willOpen = panel.hidden;
      document.querySelectorAll('.filter-dd-panel').forEach(p => { p.hidden = true; });
      document.querySelectorAll('.filter-dd-btn').forEach(b => b.setAttribute('aria-expanded', 'false'));
      panel.hidden = !willOpen;
      btn.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
    });
  });
  wizGroups.set(evt.pipe_id, g);
  return g;
}

// ---------- per-group filtering (search + client/product) ----------
function _groupDistinct(g, attr) {
  const map = new Map();
  g.tbody.querySelectorAll('tr.plan-row').forEach(tr => {
    const v = tr.dataset[attr] || '';
    map.set(v, (map.get(v) || 0) + 1);
  });
  return map;
}

function refreshGroupFilters(g) {
  // Only surface the bar when there's something worth filtering.
  g.filters.classList.toggle('hidden', g.plans < 2);
  g.el.querySelectorAll('.filter-dd').forEach(dd => {
    const attr = dd.dataset.attr;
    const counts = _groupDistinct(g, attr);
    const hiddenSet = g.hidden[attr];
    const list = dd.querySelector('.dd-list');
    const badge = dd.querySelector('.dd-badge');
    const keys = Array.from(counts.keys()).sort((a, b) => (a || '~').localeCompare(b || '~'));
    list.innerHTML = '';
    keys.forEach(k => {
      const row = document.createElement('label');
      row.className = 'dd-opt';
      const label = k || `(no ${attr})`;
      row.innerHTML = `
        <input type="checkbox" ${hiddenSet.has(k) ? '' : 'checked'}>
        <span class="dd-opt-name" title="${escapeAttr(label)}">${escapeHtml(label)}</span>
        <span class="dd-opt-n">${counts.get(k)}</span>
      `;
      row.querySelector('input').addEventListener('change', (e) => {
        if (e.target.checked) hiddenSet.delete(k); else hiddenSet.add(k);
        applyGroupFilter(g);
      });
      list.appendChild(row);
    });
    const active = keys.length - keys.filter(k => hiddenSet.has(k)).length;
    badge.textContent = active >= keys.length ? 'All' : (active === 0 ? 'None' : `${active}/${keys.length}`);
    dd.style.display = keys.length > 1 ? '' : 'none';  // hide pointless single-value dropdowns
  });
}

function applyGroupFilter(g) {
  let shown = 0, total = 0;
  g.tbody.querySelectorAll('tr.plan-row').forEach(tr => {
    total++;
    const visible = (!g.filterText || (tr.dataset.search || '').includes(g.filterText))
      && !g.hidden.client.has(tr.dataset.client || '')
      && !g.hidden.product.has(tr.dataset.product || '');
    tr.style.display = visible ? '' : 'none';
    const detail = tr.nextElementSibling;
    if (detail && detail.classList.contains('detail-row')) {
      detail.style.display = (visible && detail.dataset.open === '1') ? '' : 'none';
    }
    if (visible) shown++;
  });
  g.el.querySelector('.pg-filter-count').textContent =
    shown < total ? `showing ${shown} of ${total}` : '';
  refreshGroupFilters(g);
  updateGroupSelection(g);
}

// Close any open filter dropdown when clicking elsewhere.
document.addEventListener('click', (e) => {
  if (!e.target.closest || !e.target.closest('.filter-dd')) {
    document.querySelectorAll('.filter-dd-panel').forEach(p => { p.hidden = true; });
    document.querySelectorAll('.filter-dd-btn').forEach(b => b.setAttribute('aria-expanded', 'false'));
  }
});

function updateGroupStatus(g) {
  if (g.done) return;
  const bits = [];
  if (g.scanned) bits.push(`scanned ${g.scanned}`);
  if (g.skipped) bits.push(`${g.skipped} phase(s) skipped`);
  g.status.textContent = bits.join(' · ');
}

function addPlanToGroup(g, plan) {
  g.plans++;
  g.body.classList.remove('hidden');
  const showMeta = $('showMetaCb').checked;
  const { main, detail } = buildPlanRows(plan, g.plans, 'preview', showMeta);
  g.tbody.appendChild(main);
  g.tbody.appendChild(detail);
  g.count.textContent = `${g.plans} job${g.plans === 1 ? '' : 's'}`;
}

function finalizePipeGroup(g, evt) {
  g.done = true;
  g.token = evt.token || null;
  g.status.textContent = '';
  if (evt.no_fields) {
    g.count.textContent = evt.no_matching_roles ? 'no roles ticked' : 'no assignee fields';
    g.empty.textContent = evt.no_matching_roles
      ? 'No roles ticked for this board, so nothing was searched.'
      : `This board has no assignee fields, so there is nothing to ${wizOperation === 'replace' ? 'swap' : 'add'}.`;
    g.empty.classList.remove('hidden');
    return;
  }
  if (!g.plans) {
    g.count.textContent = wizOperation === 'assign' ? 'no matches' : 'no jobs';
    g.empty.textContent = wizOperation === 'assign'
      ? 'No cards mentioning the client need this person added (outside the excluded phases).'
      : 'No jobs found for this user (outside the excluded phases).';
    g.empty.classList.remove('hidden');
    return;
  }
  g.count.textContent = `${g.plans} job${g.plans === 1 ? '' : 's'}`;
  g.actions.classList.remove('hidden');
  refreshGroupFilters(g);
  updateGroupSelection(g);
}

function pipeGroupError(evt) {
  let g = wizGroups.get(evt.pipe_id);
  if (!g) g = createPipeGroup({ pipe_id: evt.pipe_id, pipe_name: evt.pipe_name || evt.pipe_id, role: null });
  g.done = true;
  g.count.textContent = 'error';
  g.status.textContent = '';
  g.alertBox.textContent = evt.message || 'Scan failed for this pipe.';
  g.alertBox.classList.remove('hidden');
}

function groupSelectedIds(g) {
  return Array.from(g.tbody.querySelectorAll('.card-pick:checked:not(:disabled)'))
    .filter(c => { const tr = c.closest('tr'); return tr && tr.style.display !== 'none'; })
    .map(c => c.dataset.cardId);
}

function updateGroupSelection(g) {
  const boxes = Array.from(g.tbody.querySelectorAll('.card-pick:not(:disabled)'))
    .filter(b => { const tr = b.closest('tr'); return tr && tr.style.display !== 'none'; });
  const checked = boxes.filter(b => b.checked);
  const sa = g.el.querySelector('.pg-select-all');
  if (sa) {
    sa.checked = boxes.length > 0 && checked.length === boxes.length;
    sa.indeterminate = checked.length > 0 && checked.length < boxes.length;
  }
  if (g.token && g.plans) {
    g.count.textContent = checked.length === g.plans
      ? `${g.plans} job${g.plans === 1 ? '' : 's'}`
      : `${checked.length} of ${g.plans} selected`;
  }
  g.applyBtn.disabled = !g.token || checked.length === 0;
}

// ---------- per-pipe apply (shared confirm modal) ----------
let _pendingApplyGroup = null;

function askApplyGroup(g) {
  const ids = groupSelectedIds(g);
  if (!g.token) { alert('Run the scan first.'); return; }
  if (!ids.length) { alert('Tick at least one card to change.'); return; }
  _pendingApplyGroup = g;
  if (wizOperation === 'assign') {
    const target = wizUsers ? (wizUsers.new_user.name || wizUsers.new_user.email) : 'the person';
    const matchText = (wizUsers && wizUsers.match_text) || 'the client';
    $('confirmText').textContent =
      `This will add ${target} to the selected role fields on ${ids.length} card${ids.length === 1 ? '' : 's'} mentioning \u201c${matchText}\u201d in \u201c${g.name}\u201d. ` +
      'All existing assignees will remain. Are you sure?';
  } else if (wizOperation === 'add') {
    const target = wizUsers ? (wizUsers.new_user.name || wizUsers.new_user.email) : 'the new assignee';
    $('confirmText').textContent =
      `This will add ${target} to the selected role fields on ${ids.length} card${ids.length === 1 ? '' : 's'} in “${g.name}”. ` +
      'All existing assignees will remain. Are you sure?';
  } else {
    $('confirmText').textContent =
      `This changes ${ids.length} job${ids.length === 1 ? '' : 's'} in \u201c${g.name}\u201d and can't be undone.`;
  }
  const sum = $('confirmSum');
  if (wizOperation === 'replace' && wizUsers) {
    const ou = wizUsers.old_user, nu = wizUsers.new_user;
    sum.innerHTML = `<div><small>Jobs</small><b>${ids.length}</b></div>` +
      `<div><small>From</small><b>${escapeHtml(ou.name || ou.email)}</b></div>` +
      `<div><small>To</small><b>${escapeHtml(nu.name || nu.email)}</b></div>`;
    sum.classList.remove('hidden');
  } else {
    sum.classList.add('hidden');
  }
  const zf = zfConfirmInfo(ids);
  $('zfConfirm').classList.toggle('hidden', !zf);
  if (zf) {
    $('zfConfirmTitle').textContent = zf.title;
    $('zfConfirmText').textContent = zf.text;
    $('zfConfirmCb').checked = zf.enabled;
    $('zfConfirmCb').disabled = !zf.enabled;
  }
  // Opt-in cover memory (add operation only, and only when the server has a
  // Sheet to store it in). Values persist across per-pipe applies so one
  // wizard run makes one named cover.
  const showCover = (wizOperation === 'add' || wizOperation === 'assign') && coversEnabled;
  $('coverForm').classList.toggle('hidden', !showCover);
  if (showCover && !$('coverName').value.trim() && wizUsers) {
    const nu = wizUsers.new_user, ou = wizUsers.old_user;
    $('coverName').value = wizOperation === 'assign'
      ? `${nu.name || nu.email} added to \u201c${wizUsers.match_text || ''}\u201d cards`
      : `${nu.name || nu.email} added alongside ${ou.name || ou.email}`;
  }
  $('confirmModal').classList.remove('hidden');
}

$('confirmCancel').addEventListener('click', () => {
  _pendingApplyGroup = null;
  $('confirmModal').classList.add('hidden');
});

$('confirmGo').addEventListener('click', async () => {
  const g = _pendingApplyGroup;
  _pendingApplyGroup = null;
  $('confirmModal').classList.add('hidden');
  if (!g || !g.token) return;
  g.zfMove = !$('zfConfirm').classList.contains('hidden') && $('zfConfirmCb').checked && !$('zfConfirmCb').disabled;
  const cover = ((wizOperation === 'add' || wizOperation === 'assign') && coversEnabled && $('coverSaveCb').checked) ? {
    save: true,
    batch_id: (wizCoverBatchId = wizCoverBatchId || newBatchId()),
    name: $('coverName').value.trim(),
    end_date: $('coverEnd').value || '',
  } : null;
  await applyGroup(g, cover);
});

async function applyGroup(g, cover) {
  if (!g || !g.token) return;
  g.lastCover = cover || null;
  // A retry after a lost reply reuses the id, so it finds the same change
  // instead of starting a second one.
  const applyId = g.unsettledApplyId || newBatchId();
  g.applyId = applyId;
  g.unsettledApplyId = applyId;
  g.applyBtn.disabled = true;
  g.spin.classList.add('on');
  g.applyStatus.textContent = wizOperation === 'replace' ? 'Applying…' : 'Adding co-assignee…';
  g.alertBox.classList.add('hidden');
  g.cancelBtn.disabled = false;
  g.cancelBtn.textContent = 'Cancel';
  g.cancelBtn.classList.remove('hidden');
  startLogPolling();
  try {
    // With the Ziflow plan ready, the server moves on to it by itself after
    // the cards, so it happens even if this page is closed.
    const zfToken = g.zfMove && zfState === 'ready' && zfPlan ? zfPlan.token : '';
    const { job_id: jobId } = await api('/api/apply', {
      token: g.token, card_ids: groupSelectedIds(g), operator_email: operatorEmail,
      cover, apply_id: applyId, ziflow: zfToken ? { token: zfToken } : null,
    });
    const job = await followJob(jobId, (j) => { g.applyStatus.textContent = jobLine(j) + ' You can close this page; it carries on.'; });
    g.unsettledApplyId = null;
    const data = job.result || {};
    if (job.error && !data.plans) throw new Error(job.error);
    if (job.error) data.errors = [job.error].concat(data.errors || []);
    renderGroupApply(g, data);
    if (data.cover_saved) loadCovers();
    // Move Ziflow reviewers after the board's Slipstream change, unless that
    // change failed outright (then the jobs still show the old person).
    const pipefyFailed = (data.errors || []).length && !data.cards_changed;
    if (!data.cancelled && !pipefyFailed && !job.error) {
      if (zfToken) followAppliedZiflow(g, data);
      else maybeStartZiflow(g, data);
    }
  } catch (e) {
    g.applyStatus.textContent = '';
    g.alertBox.textContent = 'Apply failed: ' + (e.message || e)
      + ' Retry picks up the same change; cards already done aren\u2019t changed twice. ';
    appendRetryBtn(g.alertBox, 'Retry apply', () => applyGroup(g, g.lastCover));
    g.alertBox.classList.remove('hidden');
    g.applyBtn.disabled = false;
  } finally {
    g.spin.classList.remove('on');
    g.cancelBtn.classList.add('hidden');
    g.applyId = null;
  }
}

function renderGroupApply(g, data) {
  const showMeta = $('showMetaCb').checked;
  g.tbody.innerHTML = '';
  (data.plans || []).forEach((p, i) => {
    const { main, detail } = buildPlanRows(p, i + 1, 'apply', showMeta);
    g.tbody.appendChild(main);
    g.tbody.appendChild(detail);
  });
  const errs = data.errors || [];
  if (errs.length) {
    g.alertBox.innerHTML = '<b>Errors:</b><br>' + errs.map(x => escapeHtml(x)).join('<br>');
    g.alertBox.classList.remove('hidden');
  } else {
    g.alertBox.classList.add('hidden');
  }
  const remaining = data.remaining || 0;
  const verb = data.operation === 'add' ? 'updated with the co-assignee' : 'changed';
  g.applyStatus.innerHTML =
    `${data.cards_changed} card(s) ${verb}.` +
    (data.cover_saved ? ' Saved. Undo any time from “Previous co-assignee additions” on the home page.' : '') +
    (data.cancelled
      ? ` Cancelled. ${remaining} card${remaining === 1 ? '' : 's'} left planned; Apply again to continue.`
      : (remaining ? ` ${remaining} left unticked. Tick them and Apply again.` : '')) +
    ' <button type="button" class="ghost pg-recent" style="padding:2px 8px;font-size:12px;">Recent applies</button>';
  g.applyStatus.querySelector('.pg-recent').addEventListener('click', openRecentModal);
  g.count.textContent = data.operation === 'add'
    ? `${data.cards_changed} added`
    : `${data.cards_changed} changed`;
  // Keep the summary card's footer honest across multiple per-pipe applies.
  _appliedTotal += data.cards_changed || 0;
  const note = document.getElementById('scFootNote');
  if (note && _appliedTotal > 0) {
    note.textContent = `${_appliedTotal} card${_appliedTotal === 1 ? '' : 's'} `
      + (data.operation === 'add' ? 'updated with the co-assignee.' : 'changed so far.');
  }
  if (!remaining) {
    g.token = null;
  }
  applyGroupFilter(g);
}

// Expand / collapse a card's "what changes" detail row (all groups).
$('pipeGroups').addEventListener('click', (e) => {
  const btn = e.target.closest && e.target.closest('.row-exp');
  if (!btn) return;
  const tr = btn.closest('tr');
  const detail = tr && tr.nextElementSibling;
  if (!detail || !detail.classList.contains('detail-row')) return;
  const open = detail.dataset.open === '1';
  detail.dataset.open = open ? '' : '1';
  detail.style.display = open ? 'none' : '';
  btn.setAttribute('aria-expanded', open ? 'false' : 'true');
  btn.textContent = open ? '▸' : '▾';
});

function actionsCellHtml(p, showMeta) {
  return (p.actions || []).map(a => {
    if (a.scope === 'card') {
      if (a.mode === 'add_only') {
        return '<div>Card assignees <span class="op-pill" style="background:var(--warn-bg);color:var(--warn);">add-only</span></div>';
      }
      return '<div>Card assignees</div>';
    }
    const label = a.field_label || a.field_id || 'field';
    const slug = showMeta && a.field_id && a.field_id !== a.field_label
      ? ` <span class="small mono">${escapeHtml(a.field_id)}</span>`
      : '';
    const mode = a.mode === 'add_only'
      ? ' <span class="op-pill" style="background:var(--coral-soft);color:var(--coral-deep);">co-assign</span>'
      : '';
    return `<div style="margin:2px 0;">${escapeHtml(label)}${slug}${mode}</div>`;
  }).join('');
}

function scopeLabel(a) {
  if (a.scope === 'card') return 'Card assignees';
  return a.field_label || a.field_id || 'Field';
}

function detailHtml(p) {
  const rows = (p.actions || []).map(a => {
    const before = (a.old_names && a.old_names.length ? a.old_names : (a.old_ids || []));
    const after = (a.new_names && a.new_names.length ? a.new_names : (a.new_ids || []));
    return `<div class="chg">
      <span class="chg-scope">${escapeHtml(scopeLabel(a))}:</span>
      <span class="chg-before">${escapeHtml(before.join(', ') || 'none')}</span>
      <span class="chg-arrow">→</span>
      <span class="chg-after">${escapeHtml(after.join(', ') || 'none')}</span>
    </div>`;
  }).join('');
  return rows || '<div class="small muted">No detail.</div>';
}

// Build the main row + its (hidden) detail row for one plan.
function buildPlanRows(p, i, mode, showMeta) {
  const acts = actionsCellHtml(p, showMeta);
  const addOnly = (p.actions || []).some(a => a.mode === 'add_only');
  let statusHtml = `<span class="badge ok">${addOnly ? 'to add' : 'planned'}</span>`;
  let stillPlanned = true;
  if (mode === 'apply') {
    stillPlanned = p.status === 'planned';
    if (p.status === 'ok') statusHtml = `<span class="badge ok">${addOnly ? 'added' : 'swapped'}</span>`;
    else if (p.status === 'error') statusHtml = '<span class="badge err">error</span>';
    else if (p.status === 'planned') statusHtml = '<span class="badge ok">planned</span>';
    else statusHtml = '<span class="badge warn">' + escapeHtml(p.status || '?') + '</span>';
  }
  const titleHtml = p.card_url
    ? `<a href="${escapeAttr(p.card_url)}" target="_blank" rel="noopener">${escapeHtml(p.title || '(untitled)')}</a>`
    : escapeHtml(p.title || '(untitled)');
  const client = p.client || '';
  const product = p.product || '';
  const subline = [client, product].filter(Boolean).join(' \u00b7 ');
  const pickCell = stillPlanned
    ? `<td style="text-align:center;"><input type="checkbox" class="card-pick" data-card-id="${escapeAttr(p.card_id)}" checked></td>`
    : `<td style="text-align:center;"><input type="checkbox" disabled ${p.status === 'ok' ? 'checked' : ''}></td>`;

  const main = document.createElement('tr');
  main.className = 'plan-row';
  main.dataset.phase = p.phase_name || '';
  main.dataset.client = client;
  main.dataset.product = product;
  main.dataset.search = `${p.title || ''} ${client} ${product}`.toLowerCase();
  main.innerHTML = `
    ${pickCell}
    <td class="num">${i}</td>
    <td>
      <button type="button" class="row-exp" aria-expanded="false" title="Show what changes">▸</button>
      ${titleHtml}
      ${subline ? `<div class="card-client">${escapeHtml(subline)}</div>` : ''}
      ${showMeta ? `<div class="small mono">id ${escapeHtml(p.card_id)}</div>` : ''}
    </td>
    <td>${escapeHtml(p.phase_name || '?')}</td>
    <td>${acts}</td>
    ${zfColumnOn() ? `<td class="zf-cell" data-card-id="${escapeAttr(p.card_id)}">${zfCellHtml(p.card_id)}</td>` : ''}
    <td>${statusHtml}</td>
  `;
  const detail = document.createElement('tr');
  detail.className = 'detail-row';
  detail.style.display = 'none';
  detail.innerHTML = `<td></td><td></td><td colspan="${zfColumnOn() ? 5 : 4}">${detailHtml(p)}` +
    `<div class="zf-stages-slot">${zfColumnOn() ? zfStagesHtml(p.card_id) : ''}</div></td>`;
  return { main, detail };
}

// ---------- developer panel: log polling ----------
let logSince = 0;
let logTimer = null;
let logsEnabled = true;  // switched off in hosted mode (dev panel hidden)
function fmtTs(t) {
  const d = new Date(t * 1000);
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  return `${hh}:${mm}:${ss}`;
}
async function pollLogs() {
  try {
    const data = await api('/api/logs', { since: logSince });
    const entries = data.entries || [];
    if (entries.length) {
      const showDebug = $('logDebug').checked;
      const view = $('logView');
      const follow = $('logFollow').checked;
      const wasAtBottom = follow || (view.scrollTop + view.clientHeight >= view.scrollHeight - 10);
      const frag = document.createDocumentFragment();
      entries.forEach(e => {
        logSince = Math.max(logSince, e.seq);
        if (!showDebug && e.level === 'DEBUG') return;
        const line = document.createElement('div');
        line.className = 'lvl-' + e.level;
        line.innerHTML = `<span class="ts">${fmtTs(e.ts)}</span> ${escapeHtml(e.level)} ${escapeHtml(e.msg)}`;
        frag.appendChild(line);
      });
      view.appendChild(frag);
      // cap rendered lines so DOM doesn't grow forever
      const max = 800;
      while (view.children.length > max) view.removeChild(view.firstChild);
      if (wasAtBottom) view.scrollTop = view.scrollHeight;
    }
    $('logStatus').textContent = entries.length ? `+${entries.length}` : 'idle';
  } catch (e) {
    $('logStatus').textContent = 'log error';
  }
}
function startLogPolling() {
  if (!logsEnabled || logTimer) return;
  logTimer = setInterval(pollLogs, 1500);
  pollLogs();
}
$('devPanel').addEventListener('toggle', () => {
  if ($('devPanel').open) startLogPolling();
});
$('logClear').addEventListener('click', () => { $('logView').innerHTML = ''; });

// ---------- sign-in gate ----------
const GATE_KEY = 'slipstream.operatorEmail' + STORAGE_SUFFIX;
let gatePasswordRequired = false;

async function tryAuth(email, password) {
  try {
    const r = await fetch(appUrl('/api/auth'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, password: password || '' }),
    });
    const data = await r.json().catch(() => ({}));
    return { ok: r.ok && data.ok, data };
  } catch (e) {
    return { ok: false, data: { error: 'Network error. Check your connection and try again.' } };
  }
}

function showGate() {
  $('gatePwRow').classList.toggle('hidden', !gatePasswordRequired);
  $('gateBackdrop').classList.remove('hidden');
  ($('gateEmail').value ? $('gatePw') : $('gateEmail')).focus();
}

function applyDeveloperAccess(email) {
  // Developer settings and the live log are only for the dydx.digital
  // engineering domain. The server enforces this too (/api/logs returns 403).
  const isDev = /@dydx\.digital$/i.test(email || '');
  logsEnabled = isDev;
  $('devPanel').classList.toggle('hidden', !isDev);
  // Other agencies only ever see their own agency's changes, so don't
  // mention developer errors or DYDX to them.
  $('notificationsScope').textContent = isDev
    ? "Other people's changes, plus developer warnings and errors. Your own changes are in History."
    : "Changes other people made that involve your agency. Your own changes are in History.";
  if (!isDev) $('devPanel').open = false;
}

function unlockApp(email) {
  operatorEmail = email;
  $('whoEmail').textContent = email || 'Signed in';
  $('gateBackdrop').classList.add('hidden');
  applyDeveloperAccess(email);
  loadCovers();
  loadHistory();
  loadNotifications();
  loadBackgroundJobs();
  $('oldUser').focus();
}

async function signOut() {
  try { await fetch(appUrl('/api/logout'), { method: 'POST' }); } catch (e) {}
  try { localStorage.removeItem(GATE_KEY); } catch (e) {}
  window.location.reload();
}

async function submitGate() {
  const email = ($('gateEmail').value || '').trim().toLowerCase();
  const password = $('gatePw').value || '';
  const errBox = $('gateError');
  errBox.classList.add('hidden');
  if (!email) { errBox.textContent = 'Enter your company email.'; errBox.classList.remove('hidden'); return; }
  if (gatePasswordRequired && !password) { errBox.textContent = 'Enter the access password.'; errBox.classList.remove('hidden'); return; }
  setBusy('gateSpin', null, true);
  const { ok, data } = await tryAuth(email, password);
  setBusy('gateSpin', null, false);
  if (ok) {
    try { localStorage.setItem(GATE_KEY, email); } catch (e) {}
    unlockApp(email);
  } else {
    errBox.textContent = (data && data.error) || 'That email is not on an approved domain.';
    errBox.classList.remove('hidden');
    /* if (data && data.allowed_domains) {
      $('gateDomains').textContent = 'Approved domains: ' + data.allowed_domains.join(', ');
    }*/
  }
}

$('gateGo').addEventListener('click', submitGate);
$('gateEmail').addEventListener('keydown', (e) => { if (e.key === 'Enter') submitGate(); });
$('gatePw').addEventListener('keydown', (e) => { if (e.key === 'Enter') submitGate(); });
$('signOutLink').addEventListener('click', (e) => { e.preventDefault(); signOut(); });

async function initGate() {
  let saved = '';
  try { saved = localStorage.getItem(GATE_KEY) || ''; } catch (e) {}
  if (saved) $('gateEmail').value = saved;
  // Ask the server whether we already have a signed session cookie.
  try {
    const r = await fetch(appUrl('/api/session'));
    const s = await r.json();
    gatePasswordRequired = !!s.password_required;
    applyDeveloperAccess(s.authed && s.developer ? s.email : '');
    if (s.authed) { unlockApp(s.email); return; }
  } catch (e) { /* fall through to the gate */ }
  // Local no-password mode: a previously saved email is enough.
  if (saved && !gatePasswordRequired) {
    const { ok } = await tryAuth(saved);
    if (ok) { unlockApp(saved); return; }
    try { localStorage.removeItem(GATE_KEY); } catch (e) {}
  }
  showGate();
}

// ---------- history ----------
function fmtHistTs(ts) {
  if (!ts) return '';
  const d = new Date(ts);
  if (isNaN(d.getTime())) return ts;
  return d.toLocaleString();
}

function fillHistoryOptions(id, values, allLabel) {
  const sel = $(id);
  const keep = sel.value;
  const vals = (values || []).slice();
  if (keep && !vals.includes(keep)) vals.unshift(keep);
  sel.innerHTML = `<option value="">${escapeHtml(allLabel)}</option>` +
    vals.map(v => `<option value="${escapeHtml(v)}">${escapeHtml(v)}</option>`).join('');
  sel.value = keep;
}

let _historySeq = 0;
async function loadHistory() {
  const period = $('historyDays').value;
  const custom = period === 'custom';
  $('historyCustom').classList.toggle('on', custom);
  if (custom && !$('historyFrom').value && !$('historyTo').value) {
    const d = new Date();
    $('historyTo').value = d.toISOString().slice(0, 10);
    d.setFullYear(d.getFullYear() - 1);
    $('historyFrom').value = d.toISOString().slice(0, 10);
  }
  const seq = ++_historySeq;
  $('historyStatus').textContent = 'Loading…';
  try {
    const params = new URLSearchParams({
      board: $('historyBoard').value,
      client: $('historyClient').value,
      user: $('historyUser').value,
      type: $('historyType').value,
      days: custom ? 'all' : period,
    });
    if (custom) {
      if ($('historyFrom').value) params.set('from', $('historyFrom').value);
      if ($('historyTo').value) params.set('to', $('historyTo').value);
    }
    const r = await fetch(appUrl('/api/history?' + params.toString()));
    const data = await r.json();
    if (seq !== _historySeq) return;
    const opts = data.options || {};
    fillHistoryOptions('historyBoard', opts.boards, 'All boards');
    fillHistoryOptions('historyClient', opts.clients, 'All clients');
    fillHistoryOptions('historyUser', opts.users, 'Anyone');
    const changes = data.changes || [];
    renderChanges(changes, $('historyTbody'));
    const sync = (data.source === 'sheet' || data.source === 'database')
      ? 'shared team history'
      : (data.sheet_sync ? 'shared history unavailable right now, showing this server only'
                         : 'this server only, resets when it restarts');
    const total = data.changes_in_range != null ? data.changes_in_range : changes.length;
    const shown = data.change_count != null ? data.change_count : changes.length;
    const jobs = changes.reduce((n, c) => n + (c.job_count || 0), 0);
    $('historyStatus').textContent =
      `Showing ${shown} of ${total} change${total === 1 ? '' : 's'} (${jobs} job${jobs === 1 ? '' : 's'}) · ${sync}`;
  } catch (e) {
    if (seq === _historySeq) $('historyStatus').textContent = 'Could not load history.';
  }
}

function fmtNoticeTs(ts) {
  return ts ? new Date(ts * 1000).toLocaleString() : '';
}

// Read/unread state lives in this browser, per signed-in email.
let _notifRows = [];
const NOTIF_READ_PREFIX = 'slipstream.notificationsRead' + STORAGE_SUFFIX + '.';

function notifKey(n) { return `${n.id}|${n.ts}`; }

function loadNotifReadState() {
  try {
    const raw = localStorage.getItem(NOTIF_READ_PREFIX + (operatorEmail || ''));
    const st = raw ? JSON.parse(raw) : null;
    return { upTo: Number(st && st.upTo) || 0, ids: Array.isArray(st && st.ids) ? st.ids : [] };
  } catch (e) { return { upTo: 0, ids: [] }; }
}

function saveNotifReadState(st) {
  try {
    st.ids = st.ids.slice(-500);
    localStorage.setItem(NOTIF_READ_PREFIX + (operatorEmail || ''), JSON.stringify(st));
  } catch (e) { /* private mode: read state just won't persist */ }
}

function isNotifRead(n, st) {
  return (Number(n.ts) || 0) <= st.upTo || st.ids.includes(notifKey(n));
}

function markNotifRead(n) {
  const st = loadNotifReadState();
  if (!st.ids.includes(notifKey(n))) st.ids.push(notifKey(n));
  saveNotifReadState(st);
  renderNotifications();
}

function markAllNotifsRead() {
  const st = loadNotifReadState();
  const newest = _notifRows.reduce((m, n) => Math.max(m, Number(n.ts) || 0), 0);
  st.upTo = Math.max(st.upTo, newest);
  st.ids = [];
  saveNotifReadState(st);
  renderNotifications();
}

function renderNotifications() {
  const st = loadNotifReadState();
  const rows = _notifRows;
  const unread = rows.filter(n => !isNotifRead(n, st)).length;
  const badge = $('notificationsBadge');
  badge.textContent = unread > 99 ? '99+' : String(unread);
  badge.classList.toggle('hidden', unread === 0);
  $('notificationsBell').setAttribute('aria-label', unread ? `Open notifications, ${unread} unread` : 'Open notifications');
  $('notificationsMarkAll').disabled = unread === 0;
  const list = $('notificationsList');
  list.innerHTML = '';
  if (!rows.length) {
    list.innerHTML = '<div class="small">No notifications.</div>';
  }
  rows.forEach(n => {
    const read = isNotifRead(n, st);
    const item = document.createElement('div');
    item.className = `notice ${n.severity || ''} ${read ? 'read' : 'unread'}`;
    const kind = n.severity === 'error' ? 'err' : (n.kind === 'change' ? 'change' : 'warn');
    const label = n.severity === 'change' ? 'change' : (n.severity || 'notice');
    const meta = [n.kind === 'change' ? n.title : '', n.by ? `by ${n.by}` : '', fmtNoticeTs(n.ts)].filter(Boolean).join(' · ');
    item.innerHTML =
      `<span class="badge ${kind}">${escapeHtml(label)}</span>` +
      `<div><div class="notice-message">${escapeHtml(n.message || '')}</div>` +
      `<div class="small">${escapeHtml(meta)}</div>` +
      (read ? '' : '<button type="button" class="linkish notice-read">Mark as read</button>') +
      `</div>`;
    const btn = item.querySelector('.notice-read');
    if (btn) btn.addEventListener('click', (e) => { e.stopPropagation(); markNotifRead(n); });
    list.appendChild(item);
  });
  $('notificationsStatus').textContent = rows.length
    ? (unread ? `${unread} unread` : 'All read')
    : '';
}

async function loadNotifications() {
  $('notificationsStatus').textContent = 'Loading…';
  try {
    const r = await fetch(appUrl('/api/notifications'));
    const data = await r.json();
    _notifRows = data.notifications || [];
    renderNotifications();
  } catch (e) {
    $('notificationsStatus').textContent = 'Could not load';
  }
}

// History section: one row per change (an Apply click), not per field.
function renderChanges(changes, tbody) {
  tbody.innerHTML = '';
  if (!changes.length) {
    tbody.innerHTML = '<tr><td colspan="4" class="small" style="padding:14px;">No changes match these filters. Try a longer period.</td></tr>';
    return;
  }
  const frag = document.createDocumentFragment();
  changes.forEach(c => {
    const tr = document.createElement('tr');
    const clients = c.clients || [];
    const clientText = clients.length > 3
      ? `${clients.slice(0, 3).join(', ')} and ${clients.length - 3} more`
      : clients.join(', ');
    const meta = [c.roles_text ? c.roles_text.charAt(0).toUpperCase() + c.roles_text.slice(1) : '',
                  c.mode === 'client' ? '' : clientText].filter(Boolean).join(' · ');
    let result;
    if (!c.failed_count) result = `<span class="tag ok">${c.ok_count} done</span>`;
    else if (!c.ok_count) result = `<span class="tag gap">${c.failed_count} failed</span>`;
    else result = `<span class="tag ok">${c.ok_count} done</span><div style="margin-top:4px;"><span class="tag gap">${c.failed_count} failed</span></div>`;
    tr.innerHTML =
      `<td class="small" style="white-space:nowrap;">${escapeHtml(fmtHistWhen(c.ts))}</td>` +
      `<td><span class="tag mode-${escapeHtml(c.mode)} chg-mode">${escapeHtml(c.mode_label || '')}</span>` +
      `<div class="chg-sentence">${escapeHtml(c.sentence || '')}</div>` +
      (meta ? `<div class="chg-meta">${escapeHtml(meta)}</div>` : '') +
      `<button type="button" class="linkish chg-toggle" aria-expanded="false">Show ${c.job_count === 1 ? 'job' : `all ${c.job_count} jobs`}</button></td>` +
      `<td class="small chg-by" title="${escapeHtml(c.operator_email || '')}">${escapeHtml(c.operator || '')}</td>` +
      `<td>${result}</td>`;
    const detail = document.createElement('tr');
    detail.className = 'chg-jobs hidden';
    const items = (c.cards || []).map(card => {
      const title = escapeHtml(card.title || card.card_id || 'Card');
      const name = card.card_url ? `<a href="${escapeHtml(card.card_url)}" target="_blank" rel="noopener">${title}</a>` : `<b>${title}</b>`;
      const sub = [card.client, (card.roles || []).join(', ')].filter(Boolean).map(escapeHtml).join(' · ');
      const status = card.status === 'ok' ? '' : ` <span class="tag gap">Failed</span>${card.error ? ` ${escapeHtml(card.error)}` : ''}`;
      return `<li><div>${name}${status}</div><span class="small">${sub}</span></li>`;
    }).join('');
    detail.innerHTML = `<td colspan="4"><ul class="jobs-list">${items}</ul></td>`;
    const btn = tr.querySelector('.chg-toggle');
    btn.addEventListener('click', () => {
      const open = detail.classList.toggle('hidden') === false;
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      btn.textContent = open ? 'Hide jobs' : `Show ${c.job_count === 1 ? 'job' : `all ${c.job_count} jobs`}`;
    });
    frag.appendChild(tr);
    frag.appendChild(detail);
  });
  tbody.appendChild(frag);
}

// Per-field renderer, used by the "Recent applies" modal.
function historyPerson(v) {
  const t = String(v || '').replace(/\s*<[^>]+>/, '').trim();
  if (!t.includes('@')) return t;
  return t.split('@')[0].split(/[._-]+/).filter(Boolean)
    .map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
}

function fmtHistWhen(ts) {
  const d = new Date(ts);
  if (!ts || isNaN(d.getTime())) return ts || '';
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: sameYear ? undefined : 'numeric' }) +
    ', ' + d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
}

function renderHistoryInto(rows, tbody, emptyText) {
  tbody.innerHTML = '';
  const cols = tbody.closest('table').querySelectorAll('thead th').length || 5;
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="${cols}" class="small" style="padding:14px;">${escapeHtml(emptyText || 'No applies recorded yet.')}</td></tr>`;
    return 0;
  }
  if (cols === 5) {
    // History section layout (mock-up): When / By / Card / Change / Result.
    const frag5 = document.createDocumentFragment();
    rows.forEach(rec => {
      const tr = document.createElement('tr');
      const role = rec.scope === 'card' ? 'Card assignee' : (rec.field_label || rec.scope || 'Role');
      const oldP = historyPerson(rec.old_user);
      const newP = historyPerson(rec.new_user) || (rec.after || '');
      const change = `${escapeHtml(role)}: ` + (rec.operation === 'add' || !oldP
        ? `+ ${escapeHtml(newP)}` : `${escapeHtml(oldP)} &rarr; ${escapeHtml(newP)}`);
      const title = escapeHtml(rec.title || rec.card_id || 'card');
      const cardLink = rec.card_url ? `<a href="${escapeHtml(rec.card_url)}" target="_blank" rel="noopener">${title}</a>` : title;
      const sub = [rec.pipe_name, rec.client].filter(Boolean).map(escapeHtml).join(' · ');
      const ok = rec.status === 'ok';
      const label = ok ? 'Done' : (rec.status === 'partial' ? 'Partly done' : (rec.status === 'error' ? 'Failed' : (rec.status || '')));
      tr.innerHTML =
        `<td class="small" style="white-space:nowrap;">${escapeHtml(fmtHistWhen(rec.ts))}</td>` +
        `<td class="small">${escapeHtml(rec.operator_email || rec.os_user || '')}</td>` +
        `<td class="c">${cardLink}${sub ? `<span>${sub}</span>` : ''}</td>` +
        `<td class="small">${change}</td>` +
        `<td><span class="tag ${ok ? 'ok' : 'gap'}">${escapeHtml(label)}</span>` +
        (rec.error ? `<div class="small" style="margin-top:4px;color:var(--muted);">${escapeHtml(rec.error)}</div>` : '') + `</td>`;
      frag5.appendChild(tr);
    });
    tbody.appendChild(frag5);
    return rows.length;
  }
  const frag = document.createDocumentFragment();
  rows.forEach(rec => {
    const tr = document.createElement('tr');
    const baseScope = rec.scope === 'card' ? 'Card-level' : (rec.field_label || rec.scope || '');
    const scope = rec.operation === 'add' ? `${baseScope} (add)` : baseScope;
    const change = `${escapeHtml(rec.before || 'none')} <span style="color:var(--muted);">→</span> ${escapeHtml(rec.after || 'none')}`;
    const cardCell = rec.card_url
      ? `<a href="${escapeHtml(rec.card_url)}" target="_blank" rel="noopener">${escapeHtml(rec.title || rec.card_id || 'card')}</a>`
      : escapeHtml(rec.title || rec.card_id || '');
    const stKind = rec.status === 'ok' ? 'ok' : (rec.status === 'error' ? 'err' : 'warn');
    tr.innerHTML =
      `<td class="small">${escapeHtml(fmtHistTs(rec.ts))}</td>` +
      `<td class="small">${escapeHtml(rec.operator_email || rec.os_user || '')}</td>` +
      `<td>${cardCell}</td>` +
      `<td class="small">${escapeHtml(scope)}</td>` +
      `<td class="small">${change}</td>` +
      `<td><span class="badge ${stKind}">${escapeHtml(rec.status || '')}</span></td>`;
    frag.appendChild(tr);
  });
  tbody.appendChild(frag);
  return rows.length;
}

// "Recent applies" modal — opened from the Apply results header.
async function openRecentModal() {
  $('recentModal').classList.remove('hidden');
  $('recentStatus').textContent = 'Loading…';
  $('recentSyncNote').textContent = '';
  try {
    const r = await fetch(appUrl('/api/history'));
    const data = await r.json();
    const rows = data.records || [];
    const n = renderHistoryInto(rows, $('recentTbody'));
    $('recentStatus').textContent = `${n} record${n === 1 ? '' : 's'} · last 30 days`;
    $('recentSyncNote').textContent = (data.source === 'sheet' || data.source === 'database')
      ? 'Shared team history, including changes made by everyone.'
      : 'Local history for this server only.';
  } catch (e) {
    $('recentStatus').textContent = 'load error';
  }
}

function closeRecentModal() { $('recentModal').classList.add('hidden'); }
$('recentClose').addEventListener('click', closeRecentModal);
$('recentModal').addEventListener('click', (e) => { if (e.target === $('recentModal')) closeRecentModal(); });

$('historyRefresh').addEventListener('click', loadHistory);
['historyBoard', 'historyClient', 'historyUser', 'historyType', 'historyDays', 'historyFrom', 'historyTo']
  .forEach(id => $(id).addEventListener('change', loadHistory));
$('historyClear').addEventListener('click', () => {
  ['historyBoard', 'historyClient', 'historyUser', 'historyType'].forEach(id => { $(id).value = ''; });
  $('historyDays').value = '30';
  loadHistory();
});
$('notificationsRefresh').addEventListener('click', loadNotifications);
$('notificationsMarkAll').addEventListener('click', markAllNotifsRead);
$('notificationsBell').addEventListener('click', (event) => {
  event.stopPropagation();
  const popover = $('notificationsPopover');
  popover.classList.toggle('hidden');
  if (!popover.classList.contains('hidden')) loadNotifications();
});
document.addEventListener('click', (event) => {
  if (!$('notificationsPopover').contains(event.target) && event.target !== $('notificationsBell')) {
    $('notificationsPopover').classList.add('hidden');
  }
});

// ---------- covers (undo a co-assignee add) ----------
let coversEnabled = false;   // true when the server has a Sheet to store covers in
let wizCoverBatchId = null;  // one batch per wizard run, shared across per-pipe applies
let _coverBatch = null;      // batch currently open in the end-cover modal
let _coverCards = [];        // grouped per card: {card_id, title, ..., roles: []}
let _coverBusy = false;

function newBatchId() {
  const a = new Uint8Array(9);
  crypto.getRandomValues(a);
  return Array.from(a, b => b.toString(16).padStart(2, '0')).join('');
}

// Toggle the name/date fields with the "save this cover" checkbox.
$('coverSaveCb').addEventListener('change', () => {
  $('coverFields').classList.toggle('hidden', !$('coverSaveCb').checked);
});

async function loadCovers() {
  try {
    const r = await fetch(appUrl('/api/covers'));
    if (!r.ok) return;
    const data = await r.json();
    coversEnabled = !!data.enabled;
    renderCovers(data.covers || []);
  } catch (e) { /* panel simply stays hidden */ }
}

function coverDatesLabel(b) {
  return b.end_date ? `undo planned for ${b.end_date}` : '';
}

function renderCovers(covers) {
  const host = $('coversList');
  host.innerHTML = '';
  const active = covers.filter(c => (c.status || 'active') === 'active');
  $('coversPanel').classList.toggle('hidden', active.length === 0);
  $('coversCount').textContent = `${active.length} saved`;
  if (!active.length) return;
  const today = new Date().toISOString().slice(0, 10);
  active.forEach(c => {
    const row = document.createElement('div');
    row.className = 'it';
    const overdue = c.end_date && c.end_date <= today;
    const meta = [
      `${c.cards_active} card${c.cards_active === 1 ? '' : 's'}`,
      c.pipe_names && c.pipe_names.length ? c.pipe_names.join(', ') : '',
      coverDatesLabel(c),
      c.created_by ? `by ${c.created_by}` : '',
    ].filter(Boolean).join(' \u00b7 ');
    row.innerHTML = `
      <div>
        <b>${escapeHtml(c.name || 'Unnamed change')}</b>
        <span>${escapeHtml(meta)}</span>
        ${overdue ? '<span class="tag part">Undo date reached</span>' : ''}
      </div>
      <button class="ghost sm" type="button">Undo</button>
    `;
    row.querySelector('button').addEventListener('click', () => openCoverModal(c));
    host.appendChild(row);
  });
}

function coverZfLine(html, isError) {
  const el = $('coverZfStatus');
  el.innerHTML = html;
  el.classList.remove('hidden');
  el.classList.toggle('zf-err', !!isError);
}

function trackCoverZiflow(runId, who) {
  _watchedJobs.add(runId);
  coverZfLine(`Ziflow: taking ${escapeHtml(who)} off the review stages this tool added them to\u2026`);
  const poll = async () => {
    let run = null;
    try { run = await api(`/api/ziflow/runs/${encodeURIComponent(runId)}`); } catch (e) { run = null; }
    if (!run || run.status === 'running') {
      if (run) coverZfLine(`Ziflow: taking ${escapeHtml(who)} off review stages, ${run.finished || 0} of ${run.total} done\u2026`);
      setTimeout(poll, 2000);
      return;
    }
    markJobSeen(runId);
    const k = run.counts || {};
    const off = (k['done'] || 0) + (k['already done'] || 0);
    const kept = run.items.filter(i => i.result === 'skipped');
    const failed = run.items.filter(i => i.result === 'failed');
    let h = `Ziflow: ${escapeHtml(who)} is off ${zfPlural(off, 'review stage')}.`;
    if (kept.length) {
      h += ` ${zfPlural(kept.length, 'stage')} left as is: ` +
        escapeHtml(kept.map(i => `${i.stage} (${String(i.detail || '').toLowerCase()})`).join(', ')) + '.';
    }
    if (failed.length) {
      h += ` ${escapeHtml(failed.map(i => i.stage).join(', '))} didn't go through. ` +
        `<button type="button" class="ghost sm" id="coverZfRetry">Retry</button>`;
    }
    coverZfLine(h, failed.length > 0);
    const btn = $('coverZfRetry');
    if (btn) btn.addEventListener('click', async () => {
      btn.disabled = true;
      try {
        const data = await api('/api/ziflow/retry', { run_id: runId, operator_email: operatorEmail });
        if (data.run_id) trackCoverZiflow(data.run_id, who);
      } catch (e) {
        btn.disabled = false;
        coverZfLine(`Ziflow retry didn't start: ${escapeHtml(e.message || String(e))}`, true);
      }
    });
    try { loadHistory(); } catch (e) {}
    try { loadNotifications(); } catch (e) {}
  };
  setTimeout(poll, 1500);
}

function groupCoverRows(rows) {
  const map = new Map();
  rows.forEach(r => {
    const key = String(r.card_id);
    const e = map.get(key) || {
      card_id: key, card_url: r.card_url, title: r.title,
      pipe_name: r.pipe_name, client: r.client, roles: [], zf: 0,
    };
    if (r.scope === 'ziflow') {
      e.zf += 1;  // a Ziflow review stage saved with this job
    } else {
      const role = r.scope === 'card' ? 'Card-level' : (r.field_label || r.field_id || r.scope);
      if (role && !e.roles.includes(role)) e.roles.push(role);
    }
    map.set(key, e);
  });
  return Array.from(map.values());
}

async function openCoverModal(batch) {
  _coverBatch = batch;
  _coverCards = [];
  const who = batch.cover_user_name || batch.cover_user_email || 'the co-assignee';
  $('coverModalTitle').textContent = batch.name || 'Undo change';
  $('coverModalMeta').textContent =
    `Removes ${who} from the cards below \u2014 only the roles this tool added them to. ` +
    'Untick anything they should stay on.';
  $('coverStatus').textContent = '';
  $('coverZfStatus').textContent = '';
  $('coverZfStatus').classList.add('hidden');
  $('coverSearch').value = '';
  $('coverRemoveBtn').disabled = true;
  $('coverTbody').innerHTML = '<tr><td colspan="6" class="small" style="padding:14px;">Loading\u2026</td></tr>';
  $('coverModal').classList.remove('hidden');
  try {
    const data = await api('/api/covers/cards', { batch_id: batch.batch_id });
    _coverCards = groupCoverRows(data.cards || []);
    buildCoverFilters();
    renderCoverRows();
    $('coverRemoveBtn').disabled = _coverCards.length === 0;
    if (!_coverCards.length) {
      $('coverTbody').innerHTML = '<tr><td colspan="6" class="small" style="padding:14px;">No active cards left on this cover.</td></tr>';
    }
  } catch (e) {
    $('coverTbody').innerHTML = `<tr><td colspan="6" class="small" style="padding:14px;">${escapeHtml(e.message || 'Could not load the cover.')}</td></tr>`;
  }
}

function _fillCoverSelect(sel, values, allLabel) {
  sel.innerHTML = '';
  const all = document.createElement('option');
  all.value = '';
  all.textContent = allLabel;
  sel.appendChild(all);
  values.forEach(v => {
    const o = document.createElement('option');
    o.value = v;
    o.textContent = v || '(none)';
    sel.appendChild(o);
  });
  sel.style.display = values.length > 1 ? '' : 'none';
}

function buildCoverFilters() {
  const pipes = Array.from(new Set(_coverCards.map(c => c.pipe_name || ''))).sort();
  const clients = Array.from(new Set(_coverCards.map(c => c.client || ''))).sort();
  _fillCoverSelect($('coverPipeFilter'), pipes, 'All pipes');
  _fillCoverSelect($('coverClientFilter'), clients, 'All clients');
}

function coverRowVisible(c) {
  const q = ($('coverSearch').value || '').toLowerCase();
  const pipe = $('coverPipeFilter').value;
  const client = $('coverClientFilter').value;
  if (pipe !== '' && (c.pipe_name || '') !== pipe) return false;
  if (client !== '' && (c.client || '') !== client) return false;
  if (q && !(`${c.title} ${c.client} ${c.pipe_name} ${c.roles.join(' ')}`.toLowerCase().includes(q))) return false;
  return true;
}

function renderCoverRows() {
  const tbody = $('coverTbody');
  tbody.innerHTML = '';
  let shown = 0;
  _coverCards.forEach(c => {
    const visible = coverRowVisible(c);
    const tr = document.createElement('tr');
    tr.dataset.cardId = c.card_id;
    tr.style.display = visible ? '' : 'none';
    if (visible) shown++;
    const cardCell = c.card_url
      ? `<a href="${escapeAttr(c.card_url)}" target="_blank" rel="noopener">${escapeHtml(c.title || c.card_id)}</a>`
      : escapeHtml(c.title || c.card_id);
    tr.innerHTML = `
      <td style="text-align:center;"><input type="checkbox" class="cover-pick" checked></td>
      <td>${cardCell}</td>
      <td class="small">${escapeHtml(c.pipe_name || '')}</td>
      <td class="small">${escapeHtml(c.client || '')}</td>
      <td class="small">${escapeHtml(c.roles.concat(c.zf ? [`Ziflow reviews (${c.zf})`] : []).join(', '))}</td>
      <td class="cover-state small">\u2014</td>
    `;
    tbody.appendChild(tr);
  });
  $('coverFilterCount').textContent = shown < _coverCards.length ? `showing ${shown} of ${_coverCards.length}` : '';
  updateCoverSelection();
}

function coverSelectedIds() {
  return Array.from($('coverTbody').querySelectorAll('tr'))
    .filter(tr => tr.style.display !== 'none')
    .filter(tr => { const cb = tr.querySelector('.cover-pick'); return cb && cb.checked && !cb.disabled; })
    .map(tr => tr.dataset.cardId);
}

function updateCoverSelection() {
  const n = coverSelectedIds().length;
  $('coverRemoveBtn').disabled = _coverBusy || n === 0;
  $('coverRemoveBtn').textContent = n ? `Remove from ${n} card${n === 1 ? '' : 's'}` : 'Remove co-assignee';
}

$('coverSearch').addEventListener('input', renderCoverRows);
$('coverPipeFilter').addEventListener('change', renderCoverRows);
$('coverClientFilter').addEventListener('change', renderCoverRows);
$('coverSelectAll').addEventListener('change', (e) => {
  $('coverTbody').querySelectorAll('tr').forEach(tr => {
    if (tr.style.display === 'none') return;
    const cb = tr.querySelector('.cover-pick');
    if (cb && !cb.disabled) cb.checked = e.target.checked;
  });
  updateCoverSelection();
});
$('coverTbody').addEventListener('change', (e) => {
  if (e.target.classList && e.target.classList.contains('cover-pick')) updateCoverSelection();
});

$('coverRemoveBtn').addEventListener('click', async () => {
  if (!_coverBatch || _coverBusy) return;
  const ids = coverSelectedIds();
  if (!ids.length) return;
  const who = _coverBatch.cover_user_name || _coverBatch.cover_user_email || 'the co-assignee';
  const withZf = _coverCards.some(c => c.zf && ids.includes(c.card_id));
  if (!window.confirm(`Remove ${who} from ${ids.length} card${ids.length === 1 ? '' : 's'}? ` +
    `Only the roles${withZf ? ' and Ziflow review stages' : ''} this tool added them to are touched.`)) return;
  _coverBusy = true;
  $('coverRemoveBtn').disabled = true;
  $('coverSpin').classList.add('on');
  $('coverStatus').textContent = 'Removing\u2026 one card at a time.';
  try {
    const { job_id: jobId } = await api('/api/covers/remove', {
      batch_id: _coverBatch.batch_id, card_ids: ids, operator_email: operatorEmail,
    });
    const job = await followJob(jobId, (j) => { $('coverStatus').textContent = jobLine(j) + ' You can close this page; it carries on.'; });
    if (job.error) throw new Error(job.error);
    const data = job.result || {};
    const byId = new Map((data.results || []).map(r => [String(r.card_id), r]));
    $('coverTbody').querySelectorAll('tr').forEach(tr => {
      const res = byId.get(tr.dataset.cardId);
      if (!res) return;
      const cell = tr.querySelector('.cover-state');
      const cb = tr.querySelector('.cover-pick');
      const okish = res.status === 'ok' || res.status === 'already_removed' || res.status === 'gone';
      if (cell) {
        const label = res.status === 'ok' ? 'removed'
          : res.status === 'already_removed' ? 'already removed'
          : res.status === 'gone' ? 'card deleted'
          : res.status;
        cell.innerHTML = `<span class="badge ${okish ? 'ok' : 'err'}">${escapeHtml(label)}</span>`;
      }
      if (cb && okish) { cb.checked = false; cb.disabled = true; }
    });
    const bits = [`${data.removed} removed`];
    if (data.skipped) bits.push(`${data.skipped} already gone`);
    if ((data.errors || []).length) bits.push(`${data.errors.length} error(s)`);
    $('coverStatus').textContent = bits.join(' \u00b7 ') + (data.batch_ended ? ' \u2014 fully undone; removed from Previous co-assignee additions.' : '');
    if (data.ziflow_run_id) trackCoverZiflow(data.ziflow_run_id, who);
    else if (data.ziflow_message) coverZfLine(escapeHtml(data.ziflow_message), true);
    loadCovers();
  } catch (e) {
    $('coverStatus').textContent = 'Remove failed: ' + (e.message || e);
  } finally {
    _coverBusy = false;
    $('coverSpin').classList.remove('on');
    updateCoverSelection();
  }
});

function closeCoverModal() { $('coverModal').classList.add('hidden'); _coverBatch = null; }
$('coverClose').addEventListener('click', closeCoverModal);
$('coverModal').addEventListener('click', (e) => { if (e.target === $('coverModal')) closeCoverModal(); });

initGate();
</script>
</body>
</html>
"""


# deploy/healthcheck.sh writes this file (in the app's working directory)
# just before it restarts an app that stopped responding, so the restart is
# reported on the next start instead of looking like a normal one.
HEALTH_RESTART_MARKER = ".healthcheck-restart"


def report_health_check_restart(marker: str = HEALTH_RESTART_MARKER) -> bool:
    """Log a warning if the last restart came from the health check. Returns
    True when it did. Never raises: a bad marker must not stop the app."""
    try:
        with open(marker, encoding="utf-8") as fh:
            note = fh.read(500).strip()
    except FileNotFoundError:
        return False
    except OSError as exc:
        note = f"marker unreadable: {exc}"
    try:
        os.remove(marker)
    except OSError:
        pass
    activity(
        "Restarted by the health check: the app stopped responding%s",
        f" ({note})" if note else "",
        level=logging.WARNING,
    )
    return True


# Gunicorn stops (instead of respawning the worker) when a worker exits with
# this code while booting. See gunicorn.arbiter.Arbiter.WORKER_BOOT_ERROR.
GUNICORN_WORKER_BOOT_ERROR = 3


def create_app(config_path: str = "config.ini", *, role: str = "web") -> Flask:
    """Build the app. A settings problem (bad SWAP_PIPES, no Pipefy token...)
    stops the process with exit code 3.

    The settings checks raise SystemExit with a message, which exits with
    code 1. Under gunicorn a worker exiting with 1 is simply respawned, at
    once and forever: a bad SWAP_PIPES on staging logged 2.7 million errors
    and filled 2 GB of disk in four days. Code 3 tells gunicorn the worker
    can't boot, so gunicorn stops and systemd retries on its slower,
    backed-off schedule instead.

    ``role="worker"`` builds the same app for the background worker
    (worker.py), which uses its job handlers and never serves a page.
    """
    try:
        return _build_app(config_path, role)
    except SystemExit as exc:
        if exc.code in (None, 0):
            raise
        reason = exc.code if isinstance(exc.code, str) else f"exit code {exc.code}"
        logging.getLogger(__name__).error("Can't start: %s", reason)
        print(f"user-management can't start: {reason}", file=sys.stderr, flush=True)
        raise SystemExit(GUNICORN_WORKER_BOOT_ERROR) from None


def _build_app(config_path: str, role: str = "web") -> Flask:
    app = Flask(__name__)
    started_at = time.time()
    cfg = load_config(config_path)
    url_prefix = url_prefix_from_env()
    # SWAP_ENV_LABEL (e.g. "Staging") puts a banner on the page so a test
    # copy can't be mistaken for the live tool. Empty on the live site.
    env_label = (os.environ.get("SWAP_ENV_LABEL") or "").strip()
    version = running_version()
    index_html = render_index_html(url_prefix, env_label, version)
    # SWAP_PIPES replaces the board list (e.g. staging -> a test pipe only).
    pipe_override = pipes_from_env()
    if pipe_override is not None:
        global KNOWN_PIPES
        KNOWN_PIPES = pipe_override
        log.info("Board list limited by SWAP_PIPES to: %s",
                 ", ".join(f"{p['name']} ({p['id']})" for p in pipe_override))

    def _pipes_refused(pipe_ids) -> Optional[Response]:
        """With SWAP_PIPES set, refuse any pipe that isn't in it, so a
        staging copy can't be pointed at a real board by a crafted request."""
        if pipe_override is None:
            return None
        allowed = {p["id"] for p in KNOWN_PIPES}
        bad = sorted({str(x) for x in pipe_ids if str(x) not in allowed})
        if not bad:
            return None
        return jsonify({"error": f"Pipe(s) {', '.join(bad)} aren't available on this copy of the tool."}), 403
    if not cfg.pipefy_api_token:
        raise SystemExit(
            "Pipefy API token missing. Set [Pipefy] pipefy_api_token in config.ini or PIPEFY_API_TOKEN env var."
        )

    # ---------- auth / session setup ----------
    # When SWAP_WEB_PASSWORD (or [Web] password) is set, every API route
    # requires a signed-in session (company email + shared password).
    password_required = bool(cfg.web_password)
    if cfg.web_secret_key:
        app.secret_key = cfg.web_secret_key
    elif cfg.web_password:
        # Stable across restarts/workers without a second secret to manage.
        app.secret_key = hashlib.sha256(b"swap-web-session:" + cfg.web_password.encode()).hexdigest()
    else:
        app.secret_key = secrets.token_hex(32)  # local, no-auth mode
    app.permanent_session_lifetime = timedelta(days=14)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # Keep the cookie root-scoped so local unprefixed development routes
        # and the reverse-proxied /user-management routes share a session,
        # but give it its own name so it can't clash with other apps served
        # from the same host (the default Flask cookie is just "session").
        SESSION_COOKIE_PATH="/",
        SESSION_COOKIE_NAME=session_cookie_name(url_prefix),
        # HTTPS-only cookies when hosted; opt out for local testing with a
        # password by setting SWAP_WEB_ALLOW_INSECURE_COOKIE=1.
        SESSION_COOKIE_SECURE=password_required
        and not os.environ.get("SWAP_WEB_ALLOW_INSECURE_COOKIE"),
    )
    # Render/Fly terminate TLS at a proxy; trust one hop of X-Forwarded-*.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # type: ignore[method-assign]
    app.wsgi_app = UserManagementPrefixMiddleware(app.wsgi_app, url_prefix)  # type: ignore[method-assign]

    _AUTH_FAIL_LOCK = threading.Lock()
    _auth_failures = {"count": 0, "window_start": 0.0}

    def _throttle_failed_auth() -> bool:
        """Cheap brute-force guard: after 10 failures in 10 min, refuse."""
        now = time.time()
        with _AUTH_FAIL_LOCK:
            if now - _auth_failures["window_start"] > 600:
                _auth_failures["window_start"] = now
                _auth_failures["count"] = 0
            _auth_failures["count"] += 1
            return _auth_failures["count"] > 10

    # Papertrail identifier matches the URL: user-management (live) or
    # user-management-staging, so the copies are easy to tell apart.
    papertrail_on = attach_papertrail(
        cfg.papertrail_token, cfg.papertrail_host, cfg.papertrail_port,
        log_url=cfg.papertrail_log_url, identifier=url_prefix.strip("/").replace("/", "-"),
    )
    _install_log_capture()
    # Shared history and saved changes: the database when configured and
    # reachable, otherwise the Google Sheet as before.
    audit_sheet_sink, cover_store = build_db_stores(cfg.database_url, ssl_ca=cfg.database_ssl_ca)
    shared_store = "database" if audit_sheet_sink is not None else ""
    if cfg.database_url and not shared_store:
        activity("Shared database unreachable at start; using the Google Sheet", level=logging.WARNING)
    if not shared_store:
        audit_sheet_sink = build_sheet_sink(
            cfg.audit_sheet_id,
            cfg.audit_service_account_file,
            service_account_json=cfg.audit_service_account_json,
        )
        cover_store = build_cover_store(
            cfg.audit_sheet_id,
            cfg.audit_service_account_file,
            service_account_json=cfg.audit_service_account_json,
        )
        shared_store = "sheet" if audit_sheet_sink is not None else ""
    database = audit_sheet_sink.db if shared_store == "database" else None
    if role == "worker" and database is None:
        # The web app queues in the shared database (or runs its own jobs).
        raise SystemExit("The background worker needs the shared database, and it can't be reached.")
    job_store, run_jobs_here = _build_job_store(database, url_prefix)
    if role == "worker" and run_jobs_here:
        raise SystemExit("The background worker couldn't set up the jobs tables in the shared database.")
    zf_runs = ziflow_runs.ZiflowRuns(job_store)
    activity(
        "%s started%s: boards %s; shared history %s; Papertrail %s",
        "Background worker" if role == "worker" else "App",
        f" ({env_label})" if env_label else "",
        ", ".join(p["name"] for p in KNOWN_PIPES),
        {"database": "in the database", "sheet": "in the Google Sheet"}.get(shared_store, "not configured"),
        "on" if papertrail_on else "off",
    )
    if role == "web":
        report_health_check_restart()
    client = PipefyClient(cfg.pipefy_api_url, cfg.pipefy_api_token)
    # Ziflow: move reviewers on open proofs with a replace, when a token is set.
    ziflow_enabled = bool(cfg.ziflow_token)
    try:
        ZIFLOW_PAUSE_SECONDS = max(0.0, float(os.environ.get("SWAP_ZIFLOW_PAUSE", "1")))
    except ValueError:
        ZIFLOW_PAUSE_SECONDS = 1.0
    audit_store = AuditStore()

    def _save_preview(entry: Dict[str, Any]) -> str:
        """Keep a board's scan for the Apply; returns its token."""
        return job_store.put_plan(
            "pipefy", {**entry, "plans": [card_plan_to_dict(p) for p in entry["plans"]]},
            ttl_seconds=_PREVIEW_TTL_SECONDS)

    @app.before_request
    def _require_session():
        """Server-side gate: with a password configured, every API route
        except sign-in/status needs an authenticated session."""
        if not password_required:
            return None
        path = request.path
        if not path.startswith("/api/") or path in ("/api/auth", "/api/session", "/api/health"):
            return None
        if session.get("operator_email"):
            return None
        return jsonify({"error": "Not signed in.", "auth_required": True}), 401

    @app.get("/")
    def index() -> Response:  # type: ignore[override]
        return Response(index_html, mimetype="text/html; charset=utf-8")

    @app.get("/api/health")
    def api_health():
        # For deploy/healthcheck.sh. Deliberately touches nothing outside this
        # process (no Pipefy, no Sheet): it answers "is the app responding?",
        # so a Pipefy outage never triggers a pointless restart.
        # deploy/autodeploy.sh reads `version` (did the new code start?) and
        # `searches` (would a restart cut someone off?).
        return jsonify({"ok": True, "uptime_seconds": int(time.time() - started_at),
                        "version": version, "searches": searches["n"]})

    searches = {"n": 0}
    searches_lock = threading.Lock()

    @app.after_request
    def _count_search(resp: Response) -> Response:
        """Searches are the streamed replies; each counts until it's closed."""
        if resp.mimetype == "application/x-ndjson":
            def _add(n: int) -> None:
                with searches_lock:
                    searches["n"] += n

            _add(1)
            resp.call_on_close(lambda: _add(-1))
        return resp

    @app.get("/api/session")
    def api_session():
        email = normalize_email(session.get("operator_email") or "")
        return jsonify({
            "authed": bool(email) and is_allowed_email(email),
            "email": email,
            "developer": email.endswith("@dydx.digital"),
            "password_required": password_required,
        })

    @app.post("/api/info")
    def info():
        return jsonify({
            "token_mask": mask_secret(cfg.pipefy_api_token),
            "default_excluded_phases": list(DEFAULT_EXCLUDED_PHASES),
            "allowed_domains": sorted(ALLOWED_EMAIL_DOMAINS),
            "covers_enabled": cover_store is not None,
        })

    @app.post("/api/auth")
    def api_auth():
        """Sign in: validate the operator email against the company allow-list
        and, when configured, the shared password. On success a signed session
        cookie is issued; every other API route requires it (see
        `_require_session`). Apply requests also re-check the email.
        """
        body = request.get_json(force=True, silent=True) or {}
        email = normalize_email(body.get("email"))
        if not is_allowed_email(email):
            activity("Sign-in refused: %s is not on an approved domain", email or "(blank)",
                     level=logging.WARNING)
            return jsonify({
                "ok": False,
                "error": "Enter a valid company email on an approved domain.",
                "allowed_domains": sorted(ALLOWED_EMAIL_DOMAINS),
            }), 403
        if password_required:
            supplied = str(body.get("password") or "")
            if not secrets.compare_digest(supplied, cfg.web_password or ""):
                if _throttle_failed_auth():
                    activity("Sign-in locked: too many wrong passwords (latest from %s)", email,
                             level=logging.WARNING)
                    return jsonify({"ok": False, "error": "Too many attempts. Try again later."}), 429
                activity("Sign-in failed: wrong password for %s", email, level=logging.WARNING)
                time.sleep(0.5)  # slow down guessing
                return jsonify({"ok": False, "error": "Wrong password."}), 403
        session.permanent = True
        session["operator_email"] = email
        activity("Signed in: %s", email)
        return jsonify({"ok": True, "email": email})

    @app.post("/api/logout")
    def api_logout():
        who = normalize_email(session.get("operator_email") or "")
        if who:
            activity("Signed out: %s", who)
        session.clear()
        return jsonify({"ok": True})

    def _load_history(args) -> "tuple[List[Dict[str, Any]], str]":
        """History rows (newest first) inside the requested date range.

        `days` is a number of days or "all"; `from`/`to` (YYYY-MM-DD) give a
        custom range and win over `days`. Reads the shared Sheet when it is
        configured, because the local JSONL file is wiped whenever a hosted
        free-tier instance sleeps or redeploys.
        """
        date_from = (args.get("from") or "").strip()
        date_to = (args.get("to") or "").strip()
        days_raw = str(args.get("days") or "30").strip().casefold()
        lo = float("-inf")
        hi = float("inf")
        fetch_days: Optional[int] = None
        if date_from or date_to:
            try:
                if date_from:
                    lo = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
                if date_to:
                    hi = datetime.strptime(date_to, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() + 86400
            except ValueError:
                lo, hi = float("-inf"), float("inf")
        elif days_raw != "all":
            try:
                fetch_days = max(1, int(days_raw))
            except ValueError:
                fetch_days = 30
            lo = time.time() - fetch_days * 86400

        rows: List[Dict[str, Any]] = []
        source = "local"
        if audit_sheet_sink is not None:
            try:
                rows = audit_sheet_sink.recent(limit=0, days=fetch_days)
                source = shared_store
            except Exception as exc:  # noqa: BLE001 - shared store down; local still works
                log.warning("history: shared %s read failed, falling back to local: %s", shared_store, exc)
        if source == "local":
            rows = audit_store.recent(limit=0, days=fetch_days)
        rows = [r for r in rows if lo <= _record_epoch(r) < hi]
        return rows, source

    def _history_people(record: Dict[str, Any]) -> List[str]:
        old = "" if client_match_text(record) else record.get("old_user")
        return [p for p in (_person_label(old), _person_label(record.get("new_user"))) if p]

    def _filter_history(rows: List[Dict[str, Any]], args) -> List[Dict[str, Any]]:
        board = (args.get("board") or "").strip().casefold()
        client_filter = (args.get("client") or "").strip().casefold()
        user_filter = (args.get("user") or "").strip().casefold()
        type_filter = (args.get("type") or "").strip().casefold()
        if type_filter:
            rows = [r for r in rows if change_mode(r) == type_filter]
        if board:
            rows = [r for r in rows if board in f"{r.get('pipe_name', '')} {r.get('pipe_id', '')}".casefold()]
        if client_filter:
            rows = [r for r in rows if client_filter in str(r.get("client") or "").casefold()]
        if user_filter:
            rows = [
                r for r in rows
                if user_filter in f"{r.get('old_user', '')} {r.get('new_user', '')}".casefold()
                or user_filter in " ".join(_history_people(r)).casefold()
            ]
        return rows

    @app.get("/api/history")
    def api_history():
        """Applies, newest first, filtered by board/pipe, client, swapped
        user and date range. Prefers the shared Google Sheet (everyone's
        applies, survives redeploys and free-tier restarts); falls back to
        the local JSONL store when the Sheet is unconfigured or unreachable."""
        def query_int(name: str, default: int, minimum: int, maximum: int) -> int:
            try:
                return max(minimum, min(maximum, int(request.args.get(name, default))))
            except (TypeError, ValueError):
                return default

        limit = query_int("limit", 500, 1, 2000)
        in_range, source = _load_history(request.args)
        rows = _filter_history(in_range, request.args)
        total = len(rows)
        changes = group_changes(rows)
        all_changes = len(changes)
        rows = rows[:limit]
        options = {
            "boards": sorted({str(r.get("pipe_name") or "").strip() for r in in_range} - {""}, key=str.casefold),
            "clients": sorted({str(r.get("client") or "").strip() for r in in_range} - {""}, key=str.casefold),
            "users": sorted({p for r in in_range for p in _history_people(r)}, key=str.casefold),
        }
        return jsonify({
            "changes": changes[:limit],
            "change_count": all_changes,
            "changes_in_range": len(group_changes(in_range)),
            "records": rows,
            "count": len(rows),
            "total": total,
            "in_range": len(in_range),
            "options": options,
            "source": source,
            "retention_days": audit_store.retention_days,
            "sheet_sync": bool(cfg.audit_webhook_url) or audit_sheet_sink is not None,
        })

    @app.get("/api/notifications")
    def api_notifications():
        viewer = normalize_email(session.get("operator_email") or "")
        viewer_domain = email_domain(viewer)
        is_developer = viewer_domain == "dydx.digital"
        records, _source = _load_history({"days": "30"})
        notifications: List[Dict[str, Any]] = []
        # Changes of yours that finished after you closed the page.
        unseen = [j for j in job_store.active_for(viewer) if j["status"] in FINISHED] if viewer else []
        unseen_ids = {j["id"] for j in unseen}
        for job in unseen:
            if (job["result"] or {}).get("error"):
                notifications.append({
                    "id": f"job:{job['id']}", "ts": job["finished_at"], "kind": "change", "severity": "warning",
                    "title": "A background change stopped", "message": job["result"]["error"], "by": "",
                })
        for change in group_changes(records):
            domains = _email_domains_in_text(
                change.get("operator_email"), change.get("old_user"), change.get("new_user")
            )
            if not (is_developer or viewer_domain in domains):
                continue
            failed = change["failed_count"]
            # Your own changes that fully worked are noise in the bell (you
            # already know about them; History has them). Keep your own
            # failures, ones that finished while you were away, and
            # everything other people did.
            if (viewer and normalize_email(change.get("operator_email")) == viewer and not failed
                    and change.get("run_id") not in unseen_ids
                    and not str(change.get("mode") or "").startswith("ziflow")):
                continue
            notifications.append({
                "id": "change:" + (change.get("run_id") or f"{change.get('ts')}:{change.get('pipe_id')}:{change.get('mode')}"),
                "ts": _record_epoch({"ts": change.get("ts")}),
                "kind": "change",
                "severity": "change" if not failed else "warning",
                "title": change["mode_label"],
                "message": change["sentence"] + (f" {failed} could not be changed." if failed else ""),
                "by": change["operator"],
            })
        with _LOG_LOCK:
            if is_developer:
                notifications.extend(reversed(_NOTIFICATION_RING))
        notifications.sort(key=lambda item: float(item.get("ts") or 0), reverse=True)
        return jsonify({"notifications": notifications, "count": len(notifications)})

    @app.get("/api/pipes")
    def api_pipes():
        return jsonify({"pipes": KNOWN_PIPES})

    @app.post("/api/logs")
    def api_logs():
        if not session.get("operator_email", "").casefold().endswith("@dydx.digital"):
            activity("Developer settings refused for %s (not a dydx.digital account)",
                     session.get("operator_email") or "a signed-out user", level=logging.WARNING)
            return jsonify({"error": "Developer settings are restricted."}), 403
        body = request.get_json(force=True, silent=True) or {}
        try:
            since = int(body.get("since") or 0)
        except (TypeError, ValueError):
            since = 0
        with _LOG_LOCK:
            entries = [dict(e) for e in _LOG_RING if e["seq"] > since]
            latest = _LOG_SEQ["n"]
        return jsonify({"entries": entries, "latest": latest})

    @app.post("/api/load")
    def api_load():
        body = request.get_json(force=True, silent=True) or {}
        pipe_id = (body.get("pipe_id") or "").strip()
        refused = _pipes_refused([pipe_id] if pipe_id else [])
        if refused is not None:
            return refused
        old_user = (body.get("old_user") or "").strip()
        new_user = (body.get("new_user") or "").strip()
        org_id_override = (body.get("org_id") or "").strip() or cfg.org_id

        if not pipe_id or not old_user or not new_user:
            return jsonify({"error": "pipe_id, old_user, and new_user are required."}), 400
        if old_user.lower() == new_user.lower():
            return jsonify({"error": "Old user and new user are the same value."}), 400

        try:
            pipe_ctx, old_u, new_u = _resolve_users(client, pipe_id, old_user, new_user, org_id_override)
        except UserResolutionError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # network / API failure
            log.exception("load failed")
            return jsonify({"error": f"Pipefy API error: {exc}"}), 500

        if old_u.id == new_u.id:
            return jsonify({"error": "Old user and new user resolved to the same Pipefy user id."}), 400

        warnings: List[str] = []
        member_ids = {m.id for m in pipe_ctx.get("members", [])}
        if new_u.id not in member_ids:
            warnings.append(
                f"New user {new_u.name} <{new_u.email}> is NOT listed as a member of this pipe. "
                f"Pipefy may reject the assignment. Add them to the pipe (any role) before applying."
            )

        try:
            fields_meta = visible_role_fields(discover_assignee_fields(client, pipe_id))
        except Exception as exc:
            return jsonify({"error": f"Could not discover fields: {exc}"}), 500

        fields = sorted(
            ({"id": fid, **meta} for fid, meta in fields_meta.items()),
            key=lambda f: (str(f.get("label") or "").lower(), f["id"]),
        )

        return jsonify({
            "pipe_id": pipe_ctx.get("pipe_id") or pipe_id,
            "pipe_name": pipe_ctx.get("pipe_name") or "",
            "old_user": {"id": old_u.id, "name": old_u.name, "email": old_u.email},
            "new_user": {"id": new_u.id, "name": new_u.name, "email": new_u.email},
            "fields": fields,
            "warnings": warnings,
        })

    def _iter_preview_events(body: Dict[str, Any]):
        """Generator that yields preview events as dicts.

        Event types:
          - {"type":"resolved", "old_user":..., "new_user":..., "pipe_name":...}
          - {"type":"phase_skip", "phase":..., "cards_count":...}
          - {"type":"phase_scan_start", "phase":..., "cards_count":...}
          - {"type":"plan", "plan":{...}}
          - {"type":"progress", "cards_scanned":N, "plans":M, "in_excluded":X, "already_swapped":Y}
          - {"type":"summary", ...}
          - {"type":"done", "token":...}
          - {"type":"error", "message":...}

        Designed so both the JSON `/api/preview` and the NDJSON streaming
        endpoint can drive identical work.
        """
        pipe_id = (body.get("pipe_id") or "").strip()
        old_user = (body.get("old_user") or "").strip()
        new_user = (body.get("new_user") or "").strip()
        org_id_override = (body.get("org_id") or "").strip() or cfg.org_id
        include_card_level = bool(body.get("include_card_level", True))
        card_add_only = bool(body.get("card_add_only", False))
        operation = str(body.get("operation") or "replace").strip().lower()
        if operation not in {"replace", "add"}:
          raise ValueError(f"Unsupported assignment operation: {operation}")
        field_ids = list(body.get("field_ids") or [])
        exclude_phases = list(body.get("exclude_phases") or DEFAULT_EXCLUDED_PHASES)
        try:
            max_age_days = int(body.get("max_age_days") or 0)
        except (TypeError, ValueError):
            max_age_days = 0
        age_cutoff = (time.time() - max_age_days * 86400) if max_age_days > 0 else None

        pipe_ctx, old_u, new_u = _resolve_users(client, pipe_id, old_user, new_user, org_id_override)
        yield {
            "type": "resolved",
            "pipe_id": pipe_ctx.get("pipe_id") or pipe_id,
            "pipe_name": pipe_ctx.get("pipe_name") or "",
            "old_user": {"id": old_u.id, "name": old_u.name, "email": old_u.email},
            "new_user": {"id": new_u.id, "name": new_u.name, "email": new_u.email},
        }

        field_filter = {f for f in field_ids if not is_hidden_role_field(f)}
        use_fast_path = include_card_level or bool(field_filter)

        # Emit phase metadata up-front so the UI can show what we're
        # skipping vs. scanning before any cards arrive. We do this even
        # for field-only scans so the user can see which phases match
        # the done-name patterns / `done` flag — for field scans these
        # are filtered client-side after findCards returns, but knowing
        # what's classified as terminal is still useful.
        if use_fast_path:
            try:
                phases_info = fetch_active_phases(client, pipe_id, exclude_phases=exclude_phases)
                for ph in phases_info["skipped"]:
                    yield {"type": "phase_skip", "phase": ph["name"], "cards_count": ph["cards_count"], "done": ph["done"]}
                for ph in phases_info["active"]:
                    yield {"type": "phase_scan_start", "phase": ph["name"], "cards_count": ph["cards_count"]}
            except Exception as exc:  # noqa: BLE001
                log.warning("phase meta probe failed: %s", exc)

        plans: List[Any] = []
        cards_scanned = 0
        cards_in_excluded = 0
        cards_already_swapped = 0

        if use_fast_path:
            log.info(
                "Web preview: fast scan pipe %s (card_level=%s, fields=%d) old_user=%s",
                pipe_id, include_card_level, len(field_filter), old_u.id,
            )
            card_source = iter_cards_fast_union(
                client, pipe_id, old_u.id,
                include_card_level=include_card_level,
                field_ids=field_filter,
                old_user_email=old_u.email,
                exclude_phases=exclude_phases,
            )
        else:
            log.info("Web preview: nothing selected; falling back to full scan of %s", pipe_id)
            card_source = iter_cards(client, pipe_id, exclude_phases=exclude_phases)

        for card in card_source:
            cards_scanned += 1
            if is_review_task_card(card) or card_older_than(card, age_cutoff):
                cards_in_excluded += 1
                plan = None
            else:
                plan = plan_card(
                    card,
                    old_id=old_u.id,
                    new_id=new_u.id,
                    excluded_phases=exclude_phases,
                    include_card_level=include_card_level,
                    field_filter=field_filter,
                    card_add_only=card_add_only,
                    operation=operation,
                    id_names={old_u.id: old_u.name, new_u.id: new_u.name},
                )
            if plan is None:
                pass
            elif plan.skipped_reason:
                cards_in_excluded += 1
            elif not plan.actions:
                cards_already_swapped += 1
            else:
                plans.append(plan)
                yield {"type": "plan", "plan": _plan_to_dict(plan)}

            # Heartbeat every card so the browser progress UI feels alive,
            # but throttle on big runs to keep payload sane.
            if cards_scanned <= 50 or cards_scanned % 25 == 0:
                yield {
                    "type": "progress",
                    "cards_scanned": cards_scanned,
                    "plans": len(plans),
                    "in_excluded": cards_in_excluded,
                    "already_swapped": cards_already_swapped,
                }

        log.info("Web preview: %d scanned, %d to swap", cards_scanned, len(plans))

        card_level_changes = sum(1 for p in plans for a in p.actions if a.scope == "card")
        field_level_changes = sum(1 for p in plans for a in p.actions if a.scope.startswith("field:"))

        summary = {
            "cards_scanned": cards_scanned,
            "cards_in_excluded": cards_in_excluded,
            "cards_already_swapped": cards_already_swapped,
            "card_level_changes": card_level_changes,
            "field_level_changes": field_level_changes,
        }

        token = _save_preview({
            "plans": plans,
            "throttle_ms": int(body.get("throttle_ms", 250)),
            "summary": summary,
            "pipe_id": pipe_ctx.get("pipe_id") or pipe_id,
            "pipe_name": pipe_ctx.get("pipe_name") or "",
            "old_user": f"{old_u.name} <{old_u.email}>".strip(),
            "new_user": f"{new_u.name} <{new_u.email}>".strip(),
            "old_user_id": old_u.id,
            "new_user_id": new_u.id,
            "new_user_name": new_u.name or "",
            "new_user_email": new_u.email or "",
            "operation": operation,
        })

        yield {"type": "summary", **summary}
        yield {"type": "done", "token": token, "operation": operation}

    def _run_preview(body: Dict[str, Any]) -> Dict[str, Any]:
        """Back-compat single-shot preview — drains the event stream."""
        resolved: Dict[str, Any] = {}
        plan_dicts: List[Dict[str, Any]] = []
        summary: Dict[str, Any] = {}
        token: str = ""
        for evt in _iter_preview_events(body):
            t = evt.get("type")
            if t == "resolved":
                resolved = evt
            elif t == "plan":
                plan_dicts.append(evt["plan"])
            elif t == "summary":
                summary = {k: v for k, v in evt.items() if k != "type"}
            elif t == "done":
                token = evt.get("token", "")
        return {
            "token": token,
            **summary,
            "plans": plan_dicts,
            "pipe_id": resolved.get("pipe_id", ""),
            "pipe_name": resolved.get("pipe_name", ""),
            "old_user": resolved.get("old_user"),
            "new_user": resolved.get("new_user"),
        }

    @app.post("/api/preview")
    def api_preview():
        body = request.get_json(force=True, silent=True) or {}
        refused = _pipes_refused([str(body.get("pipe_id") or "").strip()] if body.get("pipe_id") else [])
        if refused is not None:
            return refused
        try:
            return jsonify(_run_preview(body))
        except UserResolutionError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            log.exception("preview failed")
            return jsonify({"error": f"Preview failed: {exc}"}), 500

    @app.post("/api/preview/stream")
    def api_preview_stream():
        body = request.get_json(force=True, silent=True) or {}
        refused = _pipes_refused([str(body.get("pipe_id") or "").strip()] if body.get("pipe_id") else [])
        if refused is not None:
            return refused

        def _gen():
            try:
                for evt in _iter_preview_events(body):
                    yield json.dumps(evt) + "\n"
            except UserResolutionError as exc:
                yield json.dumps({"type": "error", "message": str(exc), "kind": "resolution"}) + "\n"
            except Exception as exc:  # noqa: BLE001
                log.exception("preview stream failed")
                yield json.dumps({"type": "error", "message": f"Preview failed: {exc}"}) + "\n"

        # text/plain-friendly NDJSON; disable proxy buffering when we can.
        resp = Response(_gen(), mimetype="application/x-ndjson")
        resp.headers["Cache-Control"] = "no-cache, no-transform"
        resp.headers["X-Accel-Buffering"] = "no"
        return resp

    @app.post("/api/discover/stream")
    def api_discover_stream():
        """Probe every curated pipe for the given user (NDJSON stream).

        Cheap `first:1` index lookups only — one card-level probe per pipe
        plus one findCards probe per assignee field (retried with the email
        when the id finds nothing). No full scans, no fallbacks: probe
        failures surface as "unknown" rather than eating the API budget.
        """
        body = request.get_json(force=True, silent=True) or {}
        user_input = (body.get("old_user") or "").strip()
        org_id_override = (body.get("org_id") or "").strip() or cfg.org_id
        if not user_input:
            return jsonify({"error": "old_user is required."}), 400

        def _gen():
            try:
                try:
                    user = _discover_resolve_user(client, KNOWN_PIPES, user_input, org_id_override)
                except UserResolutionError as exc:
                    yield json.dumps({"type": "error", "message": str(exc), "kind": "resolution"}) + "\n"
                    return
                yield json.dumps({
                    "type": "start",
                    "user": {"id": user.id, "name": user.name, "email": user.email},
                    "pipes": len(KNOWN_PIPES),
                }) + "\n"
                hits = 0
                for p in KNOWN_PIPES:
                    pid = p["id"]
                    role = None
                    try:
                        ctx = fetch_pipe_context(client, pid)
                        for m in ctx.get("members") or []:
                            if str(m.id) == str(user.id):
                                role = m.role
                                break
                    except Exception as exc:  # noqa: BLE001
                        log.warning("discover: pipe context failed for %s: %s", pid, exc)
                    card_hit = probe_card_level_assignee(client, pid, user.id)
                    fields_out = []
                    try:
                        fields = visible_role_fields(discover_assignee_fields(client, pid))
                    except Exception as exc:  # noqa: BLE001
                        log.warning("discover: field discovery failed for %s: %s", pid, exc)
                        fields = {}
                    for fid, meta in fields.items():
                        hit = probe_field_value(client, pid, fid, user.id)
                        if hit is False and user.email:
                            hit = probe_field_value(client, pid, fid, user.email)
                        fields_out.append({"id": fid, "label": meta.get("label") or fid, "hit": hit})
                    any_hit = bool(card_hit) or any(f["hit"] for f in fields_out)
                    unknown = card_hit is None or any(f["hit"] is None for f in fields_out)
                    if any_hit:
                        hits += 1
                    yield json.dumps({
                        "type": "pipe",
                        "pipe_id": pid,
                        "pipe_name": p["name"],
                        "role": role,
                        "card_level": card_hit,
                        "fields": fields_out,
                        "any_hit": any_hit,
                        "unknown": unknown,
                    }) + "\n"
                yield json.dumps({"type": "done", "hits": hits, "checked": len(KNOWN_PIPES)}) + "\n"
            except Exception as exc:  # noqa: BLE001
                log.exception("discover stream failed")
                yield json.dumps({"type": "error", "message": f"Discovery failed: {exc}"}) + "\n"

        resp = Response(_gen(), mimetype="application/x-ndjson")
        resp.headers["Cache-Control"] = "no-cache, no-transform"
        resp.headers["X-Accel-Buffering"] = "no"
        return resp

    # ---------- user-first wizard ----------

    @app.post("/api/wizard/users")
    def api_wizard_users():
        """Step 1: resolve both users org-wide.

        Returns the curated pipe list for the picker. We deliberately do NOT
        report per-pipe membership: most people get pipe access through
        Pipefy user groups ("restricted view"), which the API's
        `pipe.members` list does not include — filtering on it silently
        misses real assignees. The operator picks which pipes to scan.
        """
        body = request.get_json(force=True, silent=True) or {}
        old_input = (body.get("old_user") or "").strip()
        new_input = (body.get("new_user") or "").strip()
        operation = str(body.get("operation") or "replace").strip().lower()
        if operation not in {"replace", "add"}:
            return jsonify({"error": "operation must be 'replace' or 'add'."}), 400
        org_id_override = (body.get("org_id") or "").strip() or cfg.org_id
        if not old_input or not new_input:
            return jsonify({"error": "old_user and new_user are required."}), 400
        if old_input.lower() == new_input.lower():
            return jsonify({"error": "Old user and new user are the same value."}), 400
        try:
            old_u = _discover_resolve_user(client, KNOWN_PIPES, old_input, org_id_override)
            new_u = _discover_resolve_user(client, KNOWN_PIPES, new_input, org_id_override)
        except UserResolutionError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001 - network / API failure
            log.exception("wizard users failed")
            return jsonify({"error": f"Pipefy API error: {exc}"}), 500
        if old_u.id == new_u.id:
            return jsonify({"error": "Old user and new user resolved to the same Pipefy user id."}), 400

        return jsonify({
            "old_user": {"id": old_u.id, "name": old_u.name, "email": old_u.email},
            "new_user": {"id": new_u.id, "name": new_u.name, "email": new_u.email},
            "operation": operation,
            "pipes": [{"id": p["id"], "name": p["name"]} for p in KNOWN_PIPES],
        })

    @app.post("/api/wizard/phases")
    def api_wizard_phases():
        """Step 2: phases AND roles across the selected pipes.

        Phases: union of names with card counts; `suggested` marks the ones
        we recommend excluding. Roles: assignee-field labels deduped via
        `_norm_role_label` — the UI offers them as a narrowing filter so a
        scan for e.g. "Account Manager" only queries those fields.
        """
        body = request.get_json(force=True, silent=True) or {}
        pipe_ids = [str(x) for x in (body.get("pipe_ids") or []) if x]
        refused = _pipes_refused(pipe_ids)
        if refused is not None:
            return refused
        if not pipe_ids:
            return jsonify({"error": "pipe_ids is required."}), 400

        def _norm(s):
            return " ".join((s or "").strip().lower().split())

        default_norm = {_norm(n) for n in DEFAULT_EXCLUDED_PHASES}
        phases_by_pipe: List[Dict[str, Any]] = []
        roles_by_pipe: List[Dict[str, Any]] = []
        errors: List[str] = []
        names = {p["id"]: p["name"] for p in KNOWN_PIPES}
        for pid in pipe_ids:
            try:
                info = fetch_active_phases(client, pid)
            except Exception as exc:  # noqa: BLE001
                log.warning("wizard: phase fetch failed for %s: %s", pid, exc)
                errors.append(f"Could not fetch phases for {names.get(pid, pid)}.")
                continue
            pipe_phases: List[Dict[str, Any]] = []
            for kind in ("active", "skipped"):
                for ph in info[kind]:
                    pipe_phases.append({
                        "name": ph["name"],
                        "cards_count": int(ph.get("cards_count") or 0),
                        "suggested": kind == "skipped" or _norm(ph["name"]) in default_norm,
                    })
            pipe_phases.sort(key=lambda e: (not e["suggested"], str(e["name"]).lower()))
            phases_by_pipe.append({
                "pipe_id": pid,
                "pipe_name": names.get(pid, pid),
                "phases": pipe_phases,
            })
            try:
                fields = visible_role_fields(discover_assignee_fields(client, pid))
            except Exception as exc:  # noqa: BLE001
                log.warning("wizard: field discovery failed for %s: %s", pid, exc)
                errors.append(f"Could not list roles for {names.get(pid, pid)}.")
                continue
            # Dedupe near-identical labels WITHIN this pipe ("Reviewer" +
            # "Reviewer(s)" -> one entry) but keep pipes separate so the
            # operator sees exactly which pipe each role belongs to.
            pipe_roles: Dict[str, Dict[str, Any]] = {}
            for meta in fields.values():
                label = meta.get("label") or meta.get("id") or ""
                key = _norm_role_label(label)
                if not key:
                    continue
                ent = pipe_roles.setdefault(key, {
                    "key": key, "label": label, "fields": 0, "phases": [],
                })
                ent["fields"] += 1
                ph_name = meta.get("phase") or ""
                if ph_name and ph_name not in ent["phases"]:
                    ent["phases"].append(ph_name)
            roles_by_pipe.append({
                "pipe_id": pid,
                "pipe_name": names.get(pid, pid),
                "roles": sorted(pipe_roles.values(), key=lambda e: str(e["label"]).lower()),
            })
        return jsonify({
            "phases_by_pipe": phases_by_pipe,
            "roles_by_pipe": roles_by_pipe,
            "errors": errors,
        })

    @app.post("/api/wizard/scan/stream")
    def api_wizard_scan_stream():
        """Step 3: field-level scan of the selected pipes (NDJSON stream).

        Runs the existing single-pipe preview machinery once per pipe with
        ALL of that pipe's assignee fields selected and card-level OFF.
        Every event is tagged with its pipe_id; each pipe finishes with a
        `pipe_done` event carrying that pipe's apply token, so the existing
        /api/apply endpoint works per pipe unchanged.
        """
        body = request.get_json(force=True, silent=True) or {}
        old_input = (body.get("old_user") or "").strip()
        new_input = (body.get("new_user") or "").strip()
        operation = str(body.get("operation") or "replace").strip().lower()
        if operation not in {"replace", "add"}:
          return jsonify({"error": "operation must be 'replace' or 'add'."}), 400
        org_id_override = (body.get("org_id") or "").strip() or None
        pipe_ids = [str(x) for x in (body.get("pipe_ids") or []) if x]
        refused = _pipes_refused(pipe_ids)
        if refused is not None:
            return refused
        exclude_phases = list(body.get("exclude_phases") or [])
        # Per-pipe phase exclusions {pipe_id: [names]}; falls back to the
        # flat `exclude_phases` list for any pipe not in the map.
        raw_excl = body.get("exclude_phases_by_pipe") or {}
        exclude_by_pipe = {
            str(pid): [str(n) for n in (names_ or []) if n]
            for pid, names_ in raw_excl.items()
        } if isinstance(raw_excl, dict) else {}
        # Optional role narrowing. Preferred: `roles_by_pipe` {pipe_id: [keys]}
        # so a role ticked under Creative doesn't widen the Media scan.
        # Legacy: flat `roles` list applied to every pipe.
        raw_by_pipe = body.get("roles_by_pipe") or {}
        roles_by_pipe = {
            str(pid): {_norm_role_label(r) for r in (keys or []) if r}
            for pid, keys in raw_by_pipe.items()
        } if isinstance(raw_by_pipe, dict) else {}
        global_role_keys = {
            _norm_role_label(r) for r in (body.get("roles") or []) if r
        }
        roles_narrowed = bool(roles_by_pipe) or bool(global_role_keys)
        throttle_ms = body.get("throttle_ms", 250)
        try:
            max_age_days = int(body.get("max_age_days") or 0)
        except (TypeError, ValueError):
            max_age_days = 0
        if not old_input or not new_input or not pipe_ids:
            return jsonify({"error": "old_user, new_user, and pipe_ids are required."}), 400
        names = {p["id"]: p["name"] for p in KNOWN_PIPES}

        def _gen():
            try:
                try:
                    # Early validation: fail fast with a clean error before any
                    # pipe work if the leaver can't be resolved at all.
                    old_u = _discover_resolve_user(
                        client, KNOWN_PIPES, old_input, org_id_override or cfg.org_id
                    )
                except UserResolutionError as exc:
                    yield json.dumps({"type": "error", "message": str(exc), "kind": "resolution"}) + "\n"
                    return
                new_u = None
                if operation in ("replace", "add") and ziflow_enabled:
                    try:
                        new_u = _discover_resolve_user(
                            client, KNOWN_PIPES, new_input, org_id_override or cfg.org_id
                        )
                    except UserResolutionError:
                        new_u = None  # the Pipefy scan reports this itself
                    if new_u is not None:
                        yield json.dumps({"type": "ziflow_enabled"}) + "\n"
                total_plans = 0
                pipes_scanned = 0
                # Replace mode: jobs where the leaver is swapped as Account
                # Manager / Traffic Manager. Their child cards on unticked
                # boards would keep the leaver, so warn at the end.
                crucial_jobs: Dict[str, List[str]] = {}
                for pid in pipe_ids:
                    pname = names.get(pid, pid)
                    try:
                        fields = visible_role_fields(discover_assignee_fields(client, pid))
                    except Exception as exc:  # noqa: BLE001
                        yield json.dumps({
                            "type": "pipe_error", "pipe_id": pid, "pipe_name": pname,
                            "message": f"Could not discover fields: {exc}",
                        }) + "\n"
                        continue
                    # Role narrowing: keep only fields whose label matches a
                    # role selected for THIS pipe. Fewer fields = fewer calls.
                    if roles_narrowed:
                        keys = roles_by_pipe.get(pid, global_role_keys)
                        fields = {
                            fid: m for fid, m in fields.items()
                            if _norm_role_label(m.get("label") or fid) in keys
                        }
                    yield json.dumps({
                        "type": "pipe_start", "pipe_id": pid, "pipe_name": pname,
                        "fields": len(fields),
                    }) + "\n"
                    if not fields:
                        yield json.dumps({
                            "type": "pipe_done", "pipe_id": pid, "token": None,
                            "plans": 0, "no_fields": True,
                            "no_matching_roles": roles_narrowed,
                        }) + "\n"
                        pipes_scanned += 1
                        continue
                    sub_body = {
                        "pipe_id": pid,
                        "old_user": old_input,
                        "new_user": new_input,
                        "org_id": org_id_override,
                        "include_card_level": False,   # wizard is field-level only
                        "card_add_only": False,
                        "operation": operation,
                        "field_ids": list(fields.keys()),
                        "exclude_phases": exclude_by_pipe.get(pid, exclude_phases),
                        "throttle_ms": throttle_ms,
                        "max_age_days": max_age_days,
                    }
                    plans_n = 0
                    try:
                        for evt in _iter_preview_events(sub_body):
                            t = evt.get("type")
                            if t == "plan":
                                plans_n += 1
                                if operation == "replace":
                                    plan_d = evt.get("plan") or {}
                                    roles = crucial_roles_in_plan(plan_d)
                                    if roles and plan_d.get("card_id"):
                                        crucial_jobs[str(plan_d["card_id"])] = roles
                            if t == "done":
                                yield json.dumps({
                                    "type": "pipe_done", "pipe_id": pid,
                                    "token": evt.get("token"), "plans": plans_n,
                                    "operation": operation,
                                }) + "\n"
                            else:
                                yield json.dumps({**evt, "pipe_id": pid}) + "\n"
                        total_plans += plans_n
                        pipes_scanned += 1
                    except UserResolutionError as exc:
                        yield json.dumps({
                            "type": "pipe_error", "pipe_id": pid, "pipe_name": pname,
                            "message": str(exc),
                        }) + "\n"
                    except Exception as exc:  # noqa: BLE001
                        log.exception("wizard scan failed for pipe %s", pid)
                        yield json.dumps({
                            "type": "pipe_error", "pipe_id": pid, "pipe_name": pname,
                            "message": f"Scan failed: {exc}",
                        }) + "\n"
                if crucial_jobs:
                    try:
                        boards = find_unselected_child_boards(
                            client, list(crucial_jobs), set(pipe_ids), KNOWN_PIPES,
                        )
                    except Exception as exc:  # noqa: BLE001 - a warning must never break the scan
                        log.warning("child board check failed: %s", exc)
                        boards = []
                    if boards:
                        roles_seen = sorted({r for rs in crucial_jobs.values() for r in rs})
                        yield json.dumps({
                            "type": "child_boards_warning",
                            "boards": boards,
                            "roles": roles_seen,
                            "jobs_checked": len(crucial_jobs),
                        }) + "\n"
                if operation in ("replace", "add") and ziflow_enabled and new_u is not None:
                    yield json.dumps({"type": "ziflow_checking"}) + "\n"
                    if operation == "replace":
                        yield json.dumps(_ziflow_scan_event(old_u, new_u, pipe_ids)) + "\n"
                    else:
                        yield json.dumps(_ziflow_add_scan_event(new_u, pipe_ids, anchor_u=old_u)) + "\n"
                yield json.dumps({
                  "type": "all_done", "pipes_scanned": pipes_scanned,
                  "total_plans": total_plans, "operation": operation,
                }) + "\n"
            except Exception as exc:  # noqa: BLE001
                log.exception("wizard scan stream failed")
                yield json.dumps({"type": "error", "message": f"Scan failed: {exc}"}) + "\n"

        resp = Response(_gen(), mimetype="application/x-ndjson")
        resp.headers["Cache-Control"] = "no-cache, no-transform"
        resp.headers["X-Accel-Buffering"] = "no"
        return resp

    # ---------- Ziflow: move reviewers on open proofs (replace mode) ----------

    def _user_label(u) -> str:
        name, email = (getattr(u, "name", "") or "").strip(), (getattr(u, "email", "") or "").strip()
        return f"{name} <{email}>" if name and email else (name or email)

    def _ziflow_scan_event(old_u, new_u, pipe_ids) -> Dict[str, Any]:
        """Plan the Ziflow side of a replace. Never raises: a Ziflow problem
        is reported in the scan, and the Pipefy swap still works."""
        old_email = (getattr(old_u, "email", "") or "").strip()
        new_email = (getattr(new_u, "email", "") or "").strip()
        if not old_email or not new_email:
            return {"type": "ziflow_error",
                    "message": "Ziflow reviews can't be checked without both people's email addresses."}
        try:
            zc = build_ziflow_client(cfg)
            proofs = list(zc.search_reviewer_proofs(old_email))
            unreadable: set = set()
            boards = fetch_card_boards(client, [c for c in (proof_card_id(p) for p in proofs) if c],
                                       unreadable=unreadable)
            plan = plan_reviewer_swap(proofs, old_email, new_email, card_boards=boards,
                                      ticked_boards={str(x) for x in pipe_ids}, unreadable_cards=unreadable)
            token = zf_runs.store_plan(
                plan, card_boards=boards, board_names={p["id"]: p["name"] for p in KNOWN_PIPES},
                old_label=_user_label(old_u), new_label=_user_label(new_u),
            )
            return {"type": "ziflow_plan", **zf_runs.plan_view(token)}
        except Exception as exc:  # noqa: BLE001 - never break the scan
            log.warning("Ziflow plan failed: %s", exc)
            return {"type": "ziflow_error", "message": f"Couldn't check Ziflow reviews: {exc}"}

    def _ziflow_add_scan_event(new_u, pipe_ids, *, anchor_u=None, card_people=None,
                               card_pipes=None, old_label: str = "") -> Dict[str, Any]:
        """Plan the Ziflow side of an add. Co-assignee: ``anchor_u`` is the
        person they're added next to. Client cards: ``card_people`` maps each
        matched job card to the emails of the people in the chosen role on
        it, and ``card_pipes`` gives each card's board. Never raises."""
        new_email = (getattr(new_u, "email", "") or "").strip()
        try:
            if not new_email:
                raise ValueError("their email address isn't known")
            zc = build_ziflow_client(cfg)
            if card_people is None:
                anchor_email = (getattr(anchor_u, "email", "") or "").strip()
                if not anchor_email:
                    raise ValueError("the other person's email address isn't known")
                proofs = list(zc.search_reviewer_proofs(anchor_email))
                unreadable: set = set()
                boards = fetch_card_boards(client, [c for c in (proof_card_id(p) for p in proofs) if c],
                                           unreadable=unreadable)
                plan = plan_reviewer_add({anchor_email: proofs}, new_email, card_boards=boards,
                                         ticked_boards={str(x) for x in pipe_ids}, unreadable_cards=unreadable)
                old_label = _user_label(anchor_u)
            else:
                emails = sorted({e for es in card_people.values() for e in es if e})
                by_anchor = {e: list(zc.search_reviewer_proofs(e)) for e in emails}
                boards = {str(k): str(v) for k, v in (card_pipes or {}).items()}
                plan = plan_reviewer_add(by_anchor, new_email, card_anchors=card_people, card_boards=boards,
                                         ticked_boards={str(x) for x in pipe_ids})
            token = zf_runs.store_plan(
                plan, card_boards=boards, board_names={p["id"]: p["name"] for p in KNOWN_PIPES},
                old_label=old_label, new_label=_user_label(new_u),
            )
            return {"type": "ziflow_plan", **zf_runs.plan_view(token)}
        except Exception as exc:  # noqa: BLE001 - never break the scan
            log.warning("Ziflow add plan failed: %s", exc)
            return {"type": "ziflow_error", "message": f"Couldn't check Ziflow reviews: {exc}"}

    def _emails_for_ids(ids, pipe_ids, org_id) -> Dict[str, str]:
        """{Pipefy user id: email} from the boards' members (cached), then
        the organisation's users for anyone not found."""
        want = {str(i) for i in ids}
        out: Dict[str, str] = {}
        for pid in pipe_ids:
            if want <= set(out):
                break
            try:
                for m in fetch_pipe_context(client, pid).get("members") or []:
                    if str(m.id) in want and m.email:
                        out[str(m.id)] = m.email
            except Exception as exc:  # noqa: BLE001
                log.warning("member emails: pipe %s: %s", pid, exc)
        if not want <= set(out) and org_id:
            try:
                for u in fetch_org_users(client, org_id):
                    if str(u.id) in want and u.email:
                        out.setdefault(str(u.id), u.email)
            except Exception as exc:  # noqa: BLE001
                log.warning("member emails: org users: %s", exc)
        return out

    _ZF_STATUS = {"done": "ok", "already done": "ok", "skipped": "skipped", "failed": "error"}
    _ZF_OPERATION = {KIND_ADD: "ziflow_add", KIND_REMOVE: "ziflow_remove"}
    _ZF_FIELD = {KIND_ADD: "Ziflow reviewer (added)", KIND_REMOVE: "Ziflow reviewer (removed)"}
    _ZF_VERB = {KIND_ADD: "added", KIND_REMOVE: "taken off"}

    def _record_ziflow_item(run: Dict[str, Any], change, res: Dict[str, str]) -> None:
        """One History row and one Papertrail line per stage. An addition
        saved for undo also remembers the stage with the saved change."""
        kind = run.get("kind") or "swap"
        pipe_id, board = run["pipe_id"], run["board"]
        if not pipe_id:  # an undo run spans boards
            pipe_id = run["boards"].get(str(change.card_id), "")
            board = run["board_names"].get(pipe_id, "")
        card_url = f"https://app.pipefy.com/open-cards/{change.card_id}" if change.card_id else ""
        rec = {c: "" for c in AUDIT_COLUMNS}
        rec.update({
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "operator_email": run["operator_email"], "os_user": "web", "source": "ziflow",
            "pipe_id": pipe_id, "pipe_name": board, "card_id": change.card_id,
            "card_url": card_url,
            "title": change.proof_name, "phase": change.stage_name, "scope": "ziflow",
            "field_label": _ZF_FIELD.get(kind)
            or "Ziflow reviewer" + (" (primary decision maker)" if change.was_primary else ""),
            "old_user": run["old_label"], "new_user": run["new_label"],
            "before": "" if kind == KIND_ADD else run["old_email"],
            "after": "" if kind == KIND_REMOVE else run["new_email"],
            "status": _ZF_STATUS.get(res["result"], "error"),
            "error": "" if res["result"] in ("done", "already done") else res.get("detail", ""),
            "operation": _ZF_OPERATION.get(kind, "ziflow"), "run_id": run["id"],
        })
        cover_batch = (run.get("meta") or {}).get("cover_batch")
        if kind == KIND_ADD and cover_batch and res["result"] == "done" and cover_store is not None:
            try:
                cover_store.record({"batch_id": cover_batch}, [{
                    "pipe_id": pipe_id, "pipe_name": board, "card_id": change.card_id, "card_url": card_url,
                    "title": change.proof_name, "scope": "ziflow",
                    "field_id": f"{change.proof_id}:{change.stage_id}",
                    "field_label": f"Ziflow: {change.stage_name}",
                }])
            except Exception:  # noqa: BLE001 - the stage is added; only the undo record failed
                log.exception("saving a Ziflow stage for undo failed")
        try:
            audit_store.append([rec])
        except Exception as exc:  # noqa: BLE001
            log.error("Failed to write local audit store: %s", exc)
        if audit_sheet_sink is not None:
            from .sheets_sink import safe_append
            safe_append(audit_sheet_sink, [rec])
        failed = res["result"] == "failed"
        who = (run["old_label"] if kind == KIND_REMOVE else run["new_label"]) or "someone"
        activity("Ziflow %s, %s: %s %s%s (run %s)%s", change.proof_name, change.stage_name,
                 who, _ZF_VERB.get(kind, ""), f", {res['result']}" if kind in _ZF_VERB else f" {res['result']}",
                 run["id"],
                 f": {res.get('detail')}" if failed or res["result"] == "skipped" else "",
                 card_id=change.card_id or None, level=logging.ERROR if failed else logging.INFO)

    def _run_ziflow_job(job: Dict[str, Any], ctl: JobControl) -> Dict[str, Any]:
        return zf_runs.run_job(job, ctl, client_factory=lambda: build_ziflow_client(cfg),
                               on_item=_record_ziflow_item, pause=ZIFLOW_PAUSE_SECONDS)

    def _ziflow_operator(body) -> str:
        return normalize_email(session.get("operator_email") or body.get("operator_email"))

    @app.post("/api/ziflow/start")
    def api_ziflow_start():
        body = request.get_json(force=True, silent=True) or {}
        operator_email = _ziflow_operator(body)
        if not is_allowed_email(operator_email):
            return jsonify({"error": "A valid company email is required before applying changes."}), 403
        if not ziflow_enabled:
            return jsonify({"error": "Ziflow isn't set up on this server."}), 400
        token, pipe_id = str(body.get("token") or ""), str(body.get("pipe_id") or "")
        # Only the job cards the Apply changed: unticked cards keep their reviewers.
        card_ids = body.get("card_ids")
        if not isinstance(card_ids, list):
            return jsonify({"error": "card_ids is required."}), 400
        card_ids = {str(c) for c in card_ids if str(c).strip()}
        if not card_ids:
            return jsonify({"run_id": None, "message": "No cards were changed, so no Ziflow reviews move."})
        try:
            cover_batch = str(body.get("cover_batch") or "").strip()
            run_id = zf_runs.start_run(
                token, pipe_id, card_ids=card_ids, operator_email=operator_email,
                meta={"cover_batch": cover_batch} if cover_batch else None,
            )
        except KeyError as exc:
            return jsonify({"error": str(exc.args[0] if exc.args else exc)}), 404
        if run_id is None:
            return jsonify({"run_id": None, "message": "No Ziflow reviews to move on this board."})
        activity("Ziflow run %s started by %s in %s", run_id, operator_email,
                 next((p["name"] for p in KNOWN_PIPES if p["id"] == pipe_id), pipe_id))
        return jsonify({"run_id": run_id, **(zf_runs.run_status(run_id) or {})})

    @app.route("/api/ziflow/runs/<run_id>", methods=["GET", "POST"])
    def api_ziflow_run(run_id):
        status = zf_runs.run_status(run_id)
        if status is None:
            return jsonify({"error": "That Ziflow run is no longer available."}), 404
        return jsonify(status)

    @app.post("/api/ziflow/retry")
    def api_ziflow_retry():
        body = request.get_json(force=True, silent=True) or {}
        operator_email = _ziflow_operator(body)
        if not is_allowed_email(operator_email):
            return jsonify({"error": "A valid company email is required before applying changes."}), 403
        try:
            run_id = zf_runs.retry_failed(str(body.get("run_id") or ""), operator_email=operator_email)
        except KeyError as exc:
            return jsonify({"error": str(exc.args[0] if exc.args else exc)}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 409
        if run_id is None:
            return jsonify({"run_id": None, "message": "Nothing failed, so there's nothing to retry."})
        return jsonify({"run_id": run_id, **(zf_runs.run_status(run_id) or {})})

    # ---------- client-match assign mode ----------

    @app.post("/api/assign/users")
    def api_assign_users():
        """Assign mode step 1: resolve the single person to add, org-wide."""
        body = request.get_json(force=True, silent=True) or {}
        user_input = (body.get("user") or "").strip()
        org_id_override = (body.get("org_id") or "").strip() or cfg.org_id
        if not user_input:
            return jsonify({"error": "user is required."}), 400
        try:
            user = _discover_resolve_user(client, KNOWN_PIPES, user_input, org_id_override)
        except UserResolutionError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001 - network / API failure
            log.exception("assign users failed")
            return jsonify({"error": f"Pipefy API error: {exc}"}), 500
        return jsonify({
            "user": {"id": user.id, "name": user.name, "email": user.email},
            "pipes": [{"id": p["id"], "name": p["name"]} for p in KNOWN_PIPES],
        })

    @app.post("/api/assign/scan/stream")
    def api_assign_scan_stream():
        """Assign mode scan (NDJSON stream): full-scan the selected pipes and
        match cards whose title OR client field contains `match_text`
        (case-insensitive). Matched cards get a plan adding the user to the
        selected role fields. Events mirror the wizard scan, so the existing
        /api/apply endpoint works per pipe unchanged (operation="add", covers
        supported).
        """
        body = request.get_json(force=True, silent=True) or {}
        user_input = (body.get("user") or "").strip()
        match_text = (body.get("match_text") or "").strip()
        org_id_override = (body.get("org_id") or "").strip() or cfg.org_id
        pipe_ids = [str(x) for x in (body.get("pipe_ids") or []) if x]
        refused = _pipes_refused(pipe_ids)
        if refused is not None:
            return refused
        exclude_phases = list(body.get("exclude_phases") or [])
        raw_excl = body.get("exclude_phases_by_pipe") or {}
        exclude_by_pipe = {
            str(pid): [str(n) for n in (names_ or []) if n]
            for pid, names_ in raw_excl.items()
        } if isinstance(raw_excl, dict) else {}
        raw_by_pipe = body.get("roles_by_pipe") or {}
        roles_by_pipe = {
            str(pid): {_norm_role_label(r) for r in (keys or []) if r}
            for pid, keys in raw_by_pipe.items()
        } if isinstance(raw_by_pipe, dict) else {}
        throttle_ms = body.get("throttle_ms", 250)
        try:
            assign_max_age_days = int(body.get("max_age_days") or 0)
        except (TypeError, ValueError):
            assign_max_age_days = 0
        age_cutoff = (time.time() - assign_max_age_days * 86400) if assign_max_age_days > 0 else None
        if not user_input or not match_text or not pipe_ids:
            return jsonify({"error": "user, match_text, and pipe_ids are required."}), 400
        names = {p["id"]: p["name"] for p in KNOWN_PIPES}

        def _gen():
            try:
                try:
                    user = _discover_resolve_user(client, KNOWN_PIPES, user_input, org_id_override)
                except UserResolutionError as exc:
                    yield json.dumps({"type": "error", "message": str(exc), "kind": "resolution"}) + "\n"
                    return
                zf_on = ziflow_enabled and bool(getattr(user, "email", ""))
                if zf_on:
                    yield json.dumps({"type": "ziflow_enabled"}) + "\n"
                # Matched job card -> the people already in the chosen roles
                # on it: the new person joins the Ziflow stages they review.
                card_people_ids: Dict[str, set] = {}
                card_pipes: Dict[str, str] = {}
                total_plans = 0
                pipes_scanned = 0
                for pid in pipe_ids:
                    pname = names.get(pid, pid)
                    try:
                        fields = visible_role_fields(discover_assignee_fields(client, pid))
                    except Exception as exc:  # noqa: BLE001
                        yield json.dumps({
                            "type": "pipe_error", "pipe_id": pid, "pipe_name": pname,
                            "message": f"Could not discover fields: {exc}",
                        }) + "\n"
                        continue
                    keys = roles_by_pipe.get(pid) or set()
                    fields = {
                        fid: m for fid, m in fields.items()
                        if _norm_role_label(m.get("label") or fid) in keys
                    }
                    yield json.dumps({
                        "type": "pipe_start", "pipe_id": pid, "pipe_name": pname,
                        "fields": len(fields),
                    }) + "\n"
                    if not fields:
                        yield json.dumps({
                            "type": "pipe_done", "pipe_id": pid, "token": None,
                            "plans": 0, "no_fields": True, "no_matching_roles": True,
                        }) + "\n"
                        pipes_scanned += 1
                        continue
                    excl = exclude_by_pipe.get(pid) or exclude_phases or list(DEFAULT_EXCLUDED_PHASES)
                    try:
                        phases_info = fetch_active_phases(client, pid, exclude_phases=excl)
                        for ph in phases_info["skipped"]:
                            yield json.dumps({"type": "phase_skip", "pipe_id": pid, "phase": ph["name"], "cards_count": ph["cards_count"], "done": ph["done"]}) + "\n"
                        for ph in phases_info["active"]:
                            yield json.dumps({"type": "phase_scan_start", "pipe_id": pid, "phase": ph["name"], "cards_count": ph["cards_count"]}) + "\n"
                    except Exception as exc:  # noqa: BLE001
                        log.warning("assign: phase meta probe failed for %s: %s", pid, exc)
                    plans: List[Any] = []
                    seen_ids: set = set()
                    cards_scanned = 0
                    cards_in_excluded = 0
                    cards_already = 0

                    def _plan_events(card):
                        """Plan one matched card; returns NDJSON lines to emit."""
                        nonlocal cards_in_excluded, cards_already
                        plan = plan_assign_card(
                            card,
                            new_id=user.id,
                            field_ids=set(fields.keys()),
                            excluded_phases=excl,
                            id_names={user.id: user.name},
                            field_meta=fields,
                        )
                        if plan.skipped_reason:
                            cards_in_excluded += 1
                            return []
                        if not plan.actions:
                            cards_already += 1
                            return []
                        plans.append(plan)
                        people = {str(i) for a in plan.actions for i in (a.old_ids or []) if str(i) != str(user.id)}
                        if zf_on and people:
                            card_people_ids[str(plan.card_id)] = people
                            card_pipes[str(plan.card_id)] = pid
                        return [json.dumps({"type": "plan", "pipe_id": pid, "plan": _plan_to_dict(plan)}) + "\n"]

                    def _progress():
                        return json.dumps({
                            "type": "progress", "pipe_id": pid,
                            "cards_scanned": cards_scanned, "plans": len(plans),
                            "in_excluded": cards_in_excluded, "already_swapped": cards_already,
                        }) + "\n"

                    # Fast path: server-side title search only downloads hits.
                    title_search_ok = True
                    try:
                        for card in iter_cards_by_title(client, pid, match_text, exclude_phases=excl):
                            cards_scanned += 1
                            cid = str(card.get("id") or "")
                            if cid:
                                seen_ids.add(cid)
                            if is_review_task_card(card) or card_older_than(card, age_cutoff):
                                cards_in_excluded += 1
                            else:
                                for line in _plan_events(card):
                                    yield line
                            yield _progress()
                    except Exception as exc:  # noqa: BLE001
                        title_search_ok = False
                        log.warning("assign: server-side title search failed for %s (%s); using full scan", pid, exc)

                    # Fallback: full scan with client-side title matching, only
                    # when the server-side title search errored.
                    if not title_search_ok:
                        try:
                            for card in iter_cards(client, pid, exclude_phases=excl):
                                cards_scanned += 1
                                cid = str(card.get("id") or "")
                                if (not cid or cid not in seen_ids) \
                                        and match_text.lower() in (card.get("title") or "").lower():
                                    if is_review_task_card(card) or card_older_than(card, age_cutoff):
                                        cards_in_excluded += 1
                                    else:
                                        for line in _plan_events(card):
                                            yield line
                                if cards_scanned <= 50 or cards_scanned % 25 == 0:
                                    yield _progress()
                        except Exception as exc:  # noqa: BLE001
                            log.exception("assign scan failed for pipe %s", pid)
                            yield json.dumps({
                                "type": "pipe_error", "pipe_id": pid, "pipe_name": pname,
                                "message": f"Scan failed: {exc}",
                            }) + "\n"
                            continue
                    summary = {
                        "cards_scanned": cards_scanned,
                        "cards_in_excluded": cards_in_excluded,
                        "cards_already_swapped": cards_already,
                        "card_level_changes": 0,
                        "field_level_changes": sum(len(p.actions) for p in plans),
                    }
                    token = None
                    if plans:
                        token = _save_preview({
                            "plans": plans,
                            "throttle_ms": int(throttle_ms or 250),
                            "summary": summary,
                            "pipe_id": pid,
                            "pipe_name": pname,
                            "old_user": f'client match \u201c{match_text}\u201d',
                            "new_user": f"{user.name} <{user.email}>".strip(),
                            "old_user_id": "",
                            "new_user_id": user.id,
                            "new_user_name": user.name or "",
                            "new_user_email": user.email or "",
                            "operation": "add",
                        })
                    yield json.dumps({"type": "summary", "pipe_id": pid, **summary}) + "\n"
                    yield json.dumps({
                        "type": "pipe_done", "pipe_id": pid, "token": token,
                        "plans": len(plans), "operation": "add",
                    }) + "\n"
                    total_plans += len(plans)
                    pipes_scanned += 1
                if zf_on:
                    yield json.dumps({"type": "ziflow_checking"}) + "\n"
                    emails = _emails_for_ids({i for ids in card_people_ids.values() for i in ids},
                                             pipe_ids, org_id_override)
                    card_people = {cid: {emails[i] for i in ids if i in emails}
                                   for cid, ids in card_people_ids.items()}
                    yield json.dumps(_ziflow_add_scan_event(
                        user, pipe_ids, card_people=card_people, card_pipes=card_pipes,
                        old_label=f'client match \u201c{match_text}\u201d',
                    )) + "\n"
                yield json.dumps({
                    "type": "all_done", "pipes_scanned": pipes_scanned,
                    "total_plans": total_plans, "operation": "add",
                }) + "\n"
            except Exception as exc:  # noqa: BLE001
                log.exception("assign scan stream failed")
                yield json.dumps({"type": "error", "message": f"Scan failed: {exc}"}) + "\n"

        resp = Response(_gen(), mimetype="application/x-ndjson")
        resp.headers["Cache-Control"] = "no-cache, no-transform"
        resp.headers["X-Accel-Buffering"] = "no"
        return resp

    @app.post("/api/apply")
    def api_apply():
        body = request.get_json(force=True, silent=True) or {}

        # Hard gate: a valid company email is required to mutate anything.
        # Prefer the signed session identity; fall back to the request body
        # only in local no-password mode.
        operator_email = normalize_email(
            session.get("operator_email") or body.get("operator_email")
        )
        if not is_allowed_email(operator_email):
            return jsonify({
                "error": "A valid company email is required before applying changes.",
                "allowed_domains": sorted(ALLOWED_EMAIL_DOMAINS),
            }), 403

        token = str(body.get("token") or "")
        apply_id = str(body.get("apply_id") or "").strip()[:64]
        # The same Apply sent twice (its reply was lost, then Retry) follows
        # the job already added instead of failing or running again.
        existing = job_store.by_ref(apply_id, operator_email)
        if existing:
            return jsonify({"job_id": existing["id"]})

        # Take the ticked cards out of the saved scan and give them to the
        # job, so no other Apply can pick them up. The rest stay for later.
        raw_ids = body.get("card_ids")
        wanted = {str(x) for x in raw_ids} if isinstance(raw_ids, list) and raw_ids else None
        taken: Dict[str, Any] = {}

        def _take(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            plans = entry.pop("plans")
            taken["entry"] = entry
            taken["selected"] = [p for p in plans if wanted is None or p["card_id"] in wanted]
            rest = [p for p in plans if wanted is not None and p["card_id"] not in wanted]
            return {**entry, "plans": rest} if rest else None

        job_store.update_plan(token, _take, extend_seconds=_PREVIEW_TTL_SECONDS)
        if not taken:
            return jsonify({"error": "Preview expired or token unknown. Run Test run again."}), 400
        entry, selected = taken["entry"], taken["selected"]
        # Opt-in cover memory: when adding a co-assignee the operator can ask
        # us to remember exactly which cards/fields were touched so the add
        # can be undone later (see /api/covers/*).
        cover = body.get("cover") if isinstance(body.get("cover"), dict) else None
        if not (cover and cover.get("save") and entry.get("operation") == "add" and cover_store is not None):
            cover = None
        else:
            cover = {**cover, "batch_id": str(cover.get("batch_id") or "").strip() or secrets.token_urlsafe(8)}
        zf = body.get("ziflow") if isinstance(body.get("ziflow"), dict) else {}
        try:
            job_id = job_store.enqueue(
                "apply",
                {"token": token, "entry": entry, "plans": selected, "cover": cover,
                 "ziflow_token": str(zf.get("token") or "") if ziflow_enabled else ""},
                operator_email=operator_email, total=len(selected), client_ref=apply_id, plan_token=token,
                label=entry.get("pipe_name") or entry.get("pipe_id") or "")
        except Exception:
            _give_back(token, entry, selected)
            raise
        return jsonify({"job_id": job_id})

    def _give_back(token: str, entry: Dict[str, Any], plans: List[Dict[str, Any]]) -> None:
        """Return cards an Apply didn't get to, so they can be applied later."""
        if plans:
            job_store.update_plan(token, lambda cur: {**entry, "plans": plans + (cur.get("plans") or [])},
                                  extend_seconds=_PREVIEW_TTL_SECONDS, revive=True)

    def _run_apply_job(job: Dict[str, Any], ctl: JobControl) -> Dict[str, Any]:
        """The worker's side of an Apply: one card at a time. Cards with a
        saved result are skipped, so a restarted job carries on."""
        params, run_id, operator_email = job["params"], job["id"], job["operator_email"]
        entry, selected, cover_req = params["entry"], params["plans"], params.get("cover")
        pipe_id, pipe_name = entry.get("pipe_id", ""), entry.get("pipe_name", "")
        old_user, new_user = entry.get("old_user", ""), entry.get("new_user", "")
        operation = entry.get("operation", "replace")
        change_words = describe_change(operation, old_user, new_user)
        started = time.time()
        if ctl.done:
            activity("Apply by %s picked up again after a restart: %d of %d card(s) already done (run %s)",
                     operator_email, len(ctl.done), len(selected), run_id)
        else:
            activity("Apply started by %s: %s on %d card(s) in %s (run %s)",
                     operator_email, change_words, len(selected), pipe_name or pipe_id, run_id)

        # Pipefy sets the whole assignee list, worked out at the scan. After a
        # long outage that list may be out of date, so stop instead of
        # overwriting newer changes.
        too_old = time.time() - job["created_at"] > _PREVIEW_TTL_SECONDS and any(
            p["card_id"] not in ctl.done for p in selected)
        cancelled = False
        for raw in selected:
            if too_old:
                break
            if raw["card_id"] in ctl.done:
                continue
            cancelled = ctl.cancelled()
            if cancelled:
                break
            plan = card_plan_from_dict(raw)
            results = execute_plan(client, plan, throttle_ms=entry.get("throttle_ms", 250))
            err_msgs = [str(err) for _, err in results if err]
            any_ok = any(not err for _, err in results)
            status = "ok" if any_ok and not err_msgs else ("partial" if any_ok else "error")
            d = _plan_to_dict(plan)
            d["status"] = status
            cover_rows = [{
                "pipe_id": pipe_id, "pipe_name": pipe_name, "card_id": plan.card_id, "card_url": plan.card_url,
                "title": plan.title, "client": plan.client or "", "product": plan.product or "",
                "scope": action.scope, "field_id": action.field_id or "", "field_label": action.field_label or "",
            } for action, err in results if not err] if cover_req else []
            roles = _action_roles(d)
            if status == "ok":
                activity("%s: %s (%s) done (run %s)", plan.title or "Card", change_words, roles, run_id,
                         card_id=plan.card_id)
            else:
                activity("%s: %s (%s) %s: %s (run %s)", plan.title or "Card", change_words, roles,
                         "partly failed" if status == "partial" else "failed", "; ".join(err_msgs), run_id,
                         card_id=plan.card_id, level=logging.ERROR)
            # Audit every applied card (local store + shared history).
            try:
                record_swap(
                    store=audit_store,
                    webhook_url=cfg.audit_webhook_url,
                    operator_email=operator_email,
                    source="web",
                    pipe_id=pipe_id,
                    pipe_name=pipe_name,
                    old_user=old_user,
                    new_user=new_user,
                    plan_dict=d,
                    status=status,
                    error="; ".join(err_msgs),
                    operation=operation,
                    sheet_sink=audit_sheet_sink,
                    run_id=run_id,
                )
            except Exception:  # noqa: BLE001 - audit must never block apply
                log.exception("audit logging failed for card %s", plan.card_id)
            ctl.add_item(plan.card_id, status, {"plan": d, "errors": err_msgs, "cover_rows": cover_rows})

        done = [ctl.done[p["card_id"]] for p in selected if p["card_id"] in ctl.done]
        left = [p for p in selected if p["card_id"] not in ctl.done]
        changed = [i for i in done if i["result"] in ("ok", "partial")]
        failed_cards = sum(1 for i in done if i["result"] != "ok")
        errors = [f"{i['plan']['card_url'] or i['key']}: {m}" for i in done for m in i["errors"]]
        saved = dict(job.get("result") or {})  # one-off steps an earlier try already did

        took = time.time() - started
        if too_old:
            activity("Apply by %s stopped: it waited too long to start, so the scan is out of date. "
                     "%d of %d card(s) done (run %s)", operator_email, len(done), len(selected), run_id,
                     level=logging.WARNING)
        elif cancelled:
            activity("Apply cancelled by %s after %d of %d card(s): %d changed, %d failed, %.0fs (run %s)",
                     operator_email, len(done), len(selected), len(changed), failed_cards, took, run_id)
        else:
            activity("Apply finished by %s in %s: %d changed, %d failed, %.0fs (run %s)",
                     operator_email, pipe_name or pipe_id, len(changed), failed_cards, took, run_id,
                     level=logging.WARNING if failed_cards else logging.INFO)

        cover_rows = [r for i in done for r in i["cover_rows"]]
        if cover_rows and cover_req and "cover_saved" not in saved:
            cover_saved = 0
            try:
                cover_saved = cover_store.record(
                    {
                        "batch_id": cover_req["batch_id"],
                        "name": str(cover_req.get("name") or "").strip()
                        or f"{entry.get('new_user_name') or new_user} covering {old_user}",
                        "leaver": old_user,
                        "cover_user_id": entry.get("new_user_id") or "",
                        "cover_user_name": entry.get("new_user_name") or "",
                        "cover_user_email": entry.get("new_user_email") or "",
                        "start_date": str(cover_req.get("start_date") or "").strip(),
                        "end_date": str(cover_req.get("end_date") or "").strip(),
                        "created_by": operator_email,
                    },
                    cover_rows,
                )
                activity("Saved for undo by %s: \"%s\", %d card(s)%s (run %s)",
                         operator_email,
                         str(cover_req.get("name") or "").strip() or change_words,
                         len({r["card_id"] for r in cover_rows}),
                         f", undo planned {cover_req.get('end_date')}" if cover_req.get("end_date") else "",
                         run_id)
            except Exception:  # noqa: BLE001 - cover memory must never block apply
                log.exception("cover store write failed (apply succeeded)")
            saved["cover_saved"] = cover_saved
            ctl.save_result({"cover_saved": cover_saved})

        # Ziflow follows on its own, so it happens even if the page is closed.
        if params.get("ziflow_token") and changed and not cancelled and "ziflow_run_id" not in saved:
            try:
                zf_run_id = zf_runs.start_run(
                    params["ziflow_token"], pipe_id, card_ids={i["key"] for i in changed},
                    operator_email=operator_email,
                    meta={"cover_batch": cover_req["batch_id"]} if cover_req and saved.get("cover_saved") else None)
                saved["ziflow_run_id"] = zf_run_id
                ctl.save_result({"ziflow_run_id": zf_run_id})
                if zf_run_id:
                    activity("Ziflow run %s started by %s in %s", zf_run_id, operator_email, pipe_name or pipe_id)
            except Exception as exc:  # noqa: BLE001 - Pipefy is already updated
                log.warning("Ziflow didn't start after apply %s: %s", run_id, exc)
                saved["ziflow_error"] = str(exc.args[0] if exc.args else exc)

        # Cards left by a cancel go back to "planned" for a later Apply.
        if cancelled:
            _give_back(params["token"], entry, left)
        remaining = (job_store.get_plan(params["token"]) or {}).get("plans") or []
        out = [i["plan"] for i in done]
        for raw in (left if too_old else []) + remaining:
            out.append({**_plan_to_dict(card_plan_from_dict(raw)), "status": "planned"})
        result = {
            **(entry.get("summary") or {}), **saved,
            "cards_changed": len(changed),
            "cards_failed": failed_cards,
            "errors": errors,
            "plans": out,
            "remaining": len(remaining),
            "operation": operation,
            "cover_saved": saved.get("cover_saved", 0),
            "cancelled": cancelled,
        }
        if too_old:
            result["error"] = (f"This change waited too long, so its scan is out of date. {len(left)} card(s) "
                               "weren't changed. Find the jobs again to finish them.")
        return result

    @app.post("/api/apply/cancel")
    def api_apply_cancel():
        """Stop an apply after the card it's currently on. The page's own
        ``apply_id`` works even before the page knows the job's id."""
        body = request.get_json(force=True, silent=True) or {}
        apply_id = str(body.get("apply_id") or "").strip()[:64]
        if not apply_id:
            return jsonify({"error": "apply_id is required."}), 400
        job_store.cancel_by_ref(apply_id, _job_operator(body))
        log.info("apply %s: cancel requested", apply_id)
        return jsonify({"ok": True})

    # ---------- background jobs ----------

    def _job_operator(body: Dict[str, Any]) -> str:
        return normalize_email(session.get("operator_email") or body.get("operator_email"))

    def _job_view(job: Dict[str, Any], *, full: bool) -> Dict[str, Any]:
        finished = job["status"] in FINISHED
        out = {k: job[k] for k in ("id", "kind", "status", "label", "total", "client_ref", "created_at", "finished_at")}
        out["finished"] = job_store.count_items(job["id"])
        result = job["result"] or {}
        if job["status"] == JOB_QUEUED and time.time() - job["created_at"] > 30:
            age = job_store.worker_age_seconds()
            out["worker_down"] = age is None or age > 90
        if finished:
            if job["kind"] == "ziflow":
                counts = result.get("counts") or {}
                out["changed"] = counts.get("done", 0) + counts.get("already done", 0)
                out["failed"] = counts.get("failed", 0)
            elif job["kind"] == "undo":
                out["changed"], out["failed"] = result.get("removed", 0), result.get("failed", 0)
            else:
                out["changed"], out["failed"] = result.get("cards_changed", 0), result.get("cards_failed", 0)
            out["error"] = result.get("error", "")
            if full:
                out["result"] = result
        return out

    @app.post("/api/jobs")
    def api_jobs():
        """The viewer's changes still running, and finished ones they
        haven't seen (they closed the page before the end)."""
        me = _job_operator(request.get_json(force=True, silent=True) or {})
        return jsonify({"jobs": [_job_view(j, full=False) for j in job_store.active_for(me)] if me else []})

    @app.post("/api/jobs/<job_id>")
    def api_job(job_id):
        me = _job_operator(request.get_json(force=True, silent=True) or {})
        job = job_store.get(job_id)
        if job is None or job["operator_email"] != me:
            return jsonify({"error": "That change isn't available."}), 404
        return jsonify(_job_view(job, full=True))

    @app.post("/api/jobs/<job_id>/seen")
    def api_job_seen(job_id):
        me = _job_operator(request.get_json(force=True, silent=True) or {})
        return jsonify({"ok": job_store.mark_seen(job_id, me)})

    # ---------- cover batches (undo a co-assignee add) ----------

    @app.get("/api/covers")
    def api_covers():
        if cover_store is None:
            return jsonify({"covers": [], "enabled": False})
        try:
            return jsonify({"covers": cover_store.list_batches(), "enabled": True})
        except Exception as exc:  # noqa: BLE001 - sheet unreachable
            log.exception("cover list failed")
            return jsonify({"error": f"Could not read covers: {exc}"}), 500

    @app.post("/api/covers/cards")
    def api_cover_cards():
        if cover_store is None:
            return jsonify({"error": "Cover storage is not configured."}), 400
        body = request.get_json(force=True, silent=True) or {}
        batch_id = str(body.get("batch_id") or "").strip()
        if not batch_id:
            return jsonify({"error": "batch_id is required."}), 400
        try:
            return jsonify({"cards": cover_store.list_cards(batch_id)})
        except Exception as exc:  # noqa: BLE001
            log.exception("cover cards failed")
            return jsonify({"error": f"Could not read cover cards: {exc}"}), 500

    @app.post("/api/covers/remove")
    def api_cover_remove():
        """Undo a cover: remove the co-assignee from the selected stored cards.

        Per card: one fresh read (Pipefy mutations SET the whole assignee
        list, so we must compute `current minus user`), then one write per
        recorded scope where the user is still present. Cards where they're
        already gone are marked removed without any mutation — the whole
        flow is idempotent and safe to re-run.
        """
        if cover_store is None:
            return jsonify({"error": "Cover storage is not configured."}), 400
        body = request.get_json(force=True, silent=True) or {}
        operator_email = normalize_email(
            session.get("operator_email") or body.get("operator_email")
        )
        if not is_allowed_email(operator_email):
            return jsonify({
                "error": "A valid company email is required before applying changes.",
                "allowed_domains": sorted(ALLOWED_EMAIL_DOMAINS),
            }), 403
        batch_id = str(body.get("batch_id") or "").strip()
        if not batch_id:
            return jsonify({"error": "batch_id is required."}), 400
        try:
            throttle_ms = int(body.get("throttle_ms", 250))
        except (TypeError, ValueError):
            throttle_ms = 250

        try:
            rows = cover_store.list_cards(batch_id)
            batches = [b for b in cover_store.list_batches(status=None) if b["batch_id"] == batch_id]
        except Exception as exc:  # noqa: BLE001
            log.exception("cover read failed")
            return jsonify({"error": f"Could not read the cover from the Sheet: {exc}"}), 500
        if not batches:
            return jsonify({"error": "Cover not found. It may already be ended."}), 404
        batch = batches[0]
        user_id = str(batch.get("cover_user_id") or "")
        if not user_id:
            return jsonify({"error": "This cover has no stored user id; remove manually in Pipefy."}), 400
        user_label = f"{batch.get('cover_user_name') or ''} <{batch.get('cover_user_email') or ''}>".strip()

        raw_ids = body.get("card_ids")
        if isinstance(raw_ids, list) and raw_ids:
            wanted = {str(x) for x in raw_ids}
            rows = [r for r in rows if str(r.get("card_id")) in wanted]
        if not rows:
            return jsonify({"error": "No matching active cards in this cover."}), 400

        n_cards = len({str(r.get("card_id")) for r in rows if (r.get("scope") or "") != "ziflow"})
        job_id = job_store.enqueue(
            "undo", {"batch": batch, "rows": rows, "throttle_ms": throttle_ms},
            operator_email=operator_email, total=n_cards, label=batch.get("name") or user_label)
        return jsonify({"job_id": job_id})

    def _run_undo_job(job: Dict[str, Any], ctl: JobControl) -> Dict[str, Any]:
        """The worker's side of an undo. See ``api_cover_remove``."""
        params, run_id, operator_email = job["params"], job["id"], job["operator_email"]
        batch, rows, throttle_ms = params["batch"], params["rows"], params["throttle_ms"]
        batch_id, user_id = batch["batch_id"], str(batch.get("cover_user_id") or "")
        user_label = f"{batch.get('cover_user_name') or ''} <{batch.get('cover_user_email') or ''}>".strip()

        # Ziflow stages saved with the change are undone in Ziflow, not Pipefy.
        zf_rows = [r for r in rows if (r.get("scope") or "") == "ziflow"]
        rows = [r for r in rows if (r.get("scope") or "") != "ziflow"]

        # Group the stored rows by card: each card gets ONE read + the
        # removal scopes recorded for it.
        by_card: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            by_card.setdefault(str(r.get("card_id")), []).append(r)

        def _done(card_id: str, res: Dict[str, Any], errs: List[str]) -> None:
            ctl.add_item(card_id, res["status"], {"res": res, "errors": errs})

        undo_name = batch.get("name") or user_label
        activity("Undo %s by %s: remove %s from %d card(s) of \"%s\" (run %s)",
                 "picked up again after a restart" if ctl.done else "started", operator_email,
                 _person_label(user_label, fallback="someone"), len(by_card), undo_name, run_id)
        for card_id, card_rows in by_card.items():
            if card_id in ctl.done:
                continue
            if ctl.cancelled():
                break
            field_ids = {r["field_id"] for r in card_rows if r.get("field_id")}
            include_card_level = any((r.get("scope") or "") == "card" for r in card_rows)
            base = {
                "card_id": card_id,
                "card_url": card_rows[0].get("card_url") or "",
                "title": card_rows[0].get("title") or "",
                "pipe_name": card_rows[0].get("pipe_name") or "",
            }
            try:
                card = fetch_card(client, card_id)
            except Exception as exc:  # noqa: BLE001 - network/API
                _done(card_id, {**base, "status": "error", "detail": str(exc)},
                      [f"{base['card_url'] or card_id}: {exc}"])
                continue
            if card is None:
                # Card deleted — nothing left to undo; clear the record.
                _done(card_id, {**base, "status": "gone", "detail": "Card no longer exists."}, [])
                continue
            plan = plan_remove_card(
                card,
                user_id=user_id,
                field_ids=field_ids,
                include_card_level=include_card_level,
                id_names={user_id: batch.get("cover_user_name") or ""},
            )
            if not plan.actions:
                _done(card_id, {**base, "status": "already_removed",
                                "detail": "User no longer on the recorded fields."}, [])
                continue
            exec_results = execute_plan(client, plan, throttle_ms=throttle_ms)
            err_msgs = [str(err) for _, err in exec_results if err]
            any_ok = any(err is None for _, err in exec_results)
            status = "ok" if any_ok and not err_msgs else ("partial" if any_ok else "error")
            d = _plan_to_dict(plan)
            if status == "ok":
                activity("%s: removed %s (%s), undo of \"%s\" (run %s)", base["title"] or "Card",
                         _person_label(user_label, fallback="someone"), _action_roles(d), undo_name, run_id,
                         card_id=card_id)
            else:
                activity("%s: undo of \"%s\" failed: %s (run %s)", base["title"] or "Card", undo_name,
                         "; ".join(err_msgs), run_id, card_id=card_id, level=logging.ERROR)
            # Audit the removal like any other apply.
            try:
                record_swap(
                    store=audit_store,
                    webhook_url=cfg.audit_webhook_url,
                    operator_email=operator_email,
                    source="web",
                    pipe_id=card_rows[0].get("pipe_id") or "",
                    pipe_name=base["pipe_name"],
                    old_user=user_label,
                    new_user="",
                    plan_dict=d,
                    status=status,
                    error="; ".join(err_msgs),
                    operation="remove",
                    sheet_sink=audit_sheet_sink,
                    run_id=run_id,
                )
            except Exception:  # noqa: BLE001 - audit must never block
                log.exception("audit logging failed for cover removal %s", card_id)
            _done(card_id, {**base, "status": status, "detail": "; ".join(err_msgs), "actions": d["actions"]},
                  [f"{base['card_url'] or card_id}: {m}" for m in err_msgs])

        items = [ctl.done[c] for c in by_card if c in ctl.done]
        results = [i["res"] for i in items]
        errors = [e for i in items for e in i["errors"]]
        removed = sum(1 for i in items if i["result"] == "ok")
        skipped = sum(1 for i in items if i["result"] in ("gone", "already_removed"))
        done_ids = {i["key"] for i in items if i["result"] in ("ok", "gone", "already_removed")}
        activity("Undo finished by %s for \"%s\": %d removed, %d already gone, %d failed (run %s)",
                 operator_email, undo_name, removed, skipped, len(by_card) - removed - skipped, run_id,
                 level=logging.WARNING if len(by_card) - removed - skipped else logging.INFO)
        saved = job.get("result") or {}  # an earlier try may have started Ziflow already
        zf_run_id, zf_total, zf_message = saved.get("ziflow_run_id"), saved.get("ziflow_total", 0), ""
        if zf_rows and not zf_run_id:
            zf_email = str(batch.get("cover_user_email") or "").strip()
            if not ziflow_enabled:
                zf_message = "Ziflow isn't set up on this server, so their Ziflow reviews weren't changed."
            elif not zf_email:
                zf_message = "This saved change has no email address, so their Ziflow reviews weren't changed."
            else:
                try:
                    zplan = plan_reviewer_remove([{
                        "proof_id": str(r.get("field_id") or "").partition(":")[0],
                        "stage_id": str(r.get("field_id") or "").partition(":")[2],
                        "proof_name": r.get("title") or "",
                        "stage_name": str(r.get("field_label") or "").replace("Ziflow: ", "", 1),
                        "card_id": r.get("card_id") or "",
                    } for r in zf_rows], zf_email)
                    ztoken = zf_runs.store_plan(
                        zplan, card_boards={str(r.get("card_id")): str(r.get("pipe_id") or "") for r in zf_rows},
                        board_names={p["id"]: p["name"] for p in KNOWN_PIPES},
                        old_label=user_label, new_label="",
                    )
                    zf_total = len(zplan.changes)
                    zf_run_id = zf_runs.start_run(
                        ztoken, "", operator_email=operator_email, meta={"undo_of": batch_id})
                    ctl.save_result({"ziflow_run_id": zf_run_id, "ziflow_total": zf_total})
                except Exception as exc:  # noqa: BLE001 - Pipefy is already undone
                    log.exception("Ziflow undo failed to start")
                    zf_message = f"Couldn't start taking them off Ziflow reviews: {exc}"
        if zf_rows:
            # Cards with only Ziflow stages left are handled by that run.
            done_ids |= {str(r.get("card_id")) for r in zf_rows} - set(by_card)

        batch_ended = False
        if done_ids:
            try:
                batch_ended = cover_store.mark_cards_removed(batch_id, done_ids)
            except Exception:  # noqa: BLE001 - Pipefy is already updated
                log.exception("cover store update failed after removal")
                errors.append(
                    "Pipefy was updated, but the cover records could not be marked "
                    "removed. Running it again is safe (already-removed "
                    "cards are skipped)."
                )

        return {
            "removed": removed,
            "skipped": skipped,
            "failed": len(by_card) - removed - skipped,
            "errors": errors,
            "results": results,
            "batch_ended": batch_ended,
            "ziflow_run_id": zf_run_id,
            "ziflow_total": zf_total,
            "ziflow_message": zf_message,
        }

    runner = JobRunner(
        job_store, {"apply": _run_apply_job, "undo": _run_undo_job, ziflow_runs.JOB_KIND: _run_ziflow_job},
        concurrency=JOB_CONCURRENCY)
    app.extensions["swap_jobs"] = {"store": job_store, "runner": runner}
    if role == "web" and run_jobs_here:
        runner.start_when_needed()
    return app


def _plan_to_dict(plan) -> Dict[str, Any]:
    return {
        "card_id": plan.card_id,
        "card_url": plan.card_url,
        "title": plan.title,
        "phase_name": plan.phase_name,
        "client": getattr(plan, "client", "") or "",
        "product": getattr(plan, "product", "") or "",
        "actions": [
            {
                "scope": a.scope,
                "field_id": a.field_id,
                "field_label": a.field_label,
                "old_ids": list(a.old_ids),
                "new_ids": list(a.new_ids),
                "old_names": list(getattr(a, "old_names", []) or []),
                "new_names": list(getattr(a, "new_names", []) or []),
                "mode": getattr(a, "mode", "swap"),
            }
            for a in plan.actions
        ],
    }


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="swap-assignee-web", description="Web UI for the Pipefy assignee swap (local dev server; use gunicorn when hosting).")
    parser.add_argument("--config", default="config.ini")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"), help="Bind host (default 127.0.0.1; set SWAP_WEB_PASSWORD before exposing beyond localhost).")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "5000")))
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = create_app(args.config)

    url = f"http://{args.host}:{args.port}/"
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    print(f"\nPipefy Assignee Swap UI running at {url}\nPress Ctrl+C to stop.\n")
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
