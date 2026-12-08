"""Copy the tool's Google Sheet data into the shared database.

    python -m swap_assignee.migrate_sheet_to_db            # dry run: reads only, changes nothing
    python -m swap_assignee.migrate_sheet_to_db --apply    # copy the rows

Reads the Audit, Covers and CoverCards tabs of the Sheet in [Audit] sheet_id
and copies them into the database in [Database] (see deploy/README.md).

- The Sheet is only read, never changed. It stays as an archive.
- Safe to run more than once. Each copied row carries a key, so a rerun
  copies only rows added since. For saved co-assignee additions, a status
  changed in the Sheet since the last run (e.g. a card undone) is updated.
- Columns are matched by the Sheet's header names, so older tabs without
  the newest columns (e.g. run_id) copy fine.
"""
from __future__ import annotations

import argparse
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .audit import AUDIT_COLUMNS
from .config import load_config
from .cover_store import BATCH_COLUMNS, BATCH_TAB, CARD_COLUMNS, CARD_TAB
from .db_store import Database, _parse_ts, _text, row_keys

AUDIT_TAB = "Audit"
CHUNK = 500


def _col_letter(n: int) -> str:
    out = ""
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


class SheetReader:
    """Read-only access to the Sheet's tabs (never writes headers or tabs)."""

    def __init__(self, sheet_id: str, credentials: Any) -> None:
        from .sheets_sink import ThreadLocalSheetsService

        self.sheet_id = sheet_id
        self._svc = ThreadLocalSheetsService(credentials).get()

    def tab(self, name: str, columns: Sequence[str]) -> List[Dict[str, str]]:
        """Rows of a tab as {column: value}, matched by header name. A missing
        tab reads as empty."""
        meta = self._svc.spreadsheets().get(spreadsheetId=self.sheet_id).execute()
        if name not in [s["properties"]["title"] for s in meta.get("sheets", [])]:
            return []
        resp = self._svc.spreadsheets().values().get(
            spreadsheetId=self.sheet_id, range=f"{name}!A1:{_col_letter(60)}"
        ).execute()
        values = resp.get("values") or []
        if not values:
            return []
        header = [str(h).strip() for h in values[0]]
        index = {h: i for i, h in enumerate(header) if h in columns}
        if not index:
            # No recognisable header: fall back to the canonical column order.
            index = {c: i for i, c in enumerate(columns)}
            data = values
        else:
            data = values[1:]
        out = []
        for raw in data:
            if not any(str(v).strip() for v in raw):
                continue  # blank row
            out.append({c: (_text(raw[i]) if i < len(raw) else "") for c, i in index.items()})
        return out


def _plan_table(
    sheet_rows: List[Dict[str, str]],
    columns: Sequence[str],
    prefix: str,
    existing: Dict[str, Tuple[Any, str]],
    *,
    identity_excludes: Sequence[str] = (),
) -> Tuple[List[Dict[str, Any]], List[Tuple[Any, str]]]:
    """Rows to insert, and (id, new_status) pairs to update.

    A row's key comes from its values minus `identity_excludes` (the status
    of cover rows, which the app changes), so a status change updates the
    copied row instead of adding a second one."""
    ident_cols = [c for c in columns if c not in identity_excludes]
    keys = row_keys(([r.get(c, "") for c in ident_cols] for r in sheet_rows), prefix)
    inserts, updates = [], []
    for key, r in zip(keys, sheet_rows):
        rec = {c: _text(r.get(c, "")) for c in columns}
        if key in existing:
            row_id, status = existing[key]
            sheet_status = rec.get("status", "")
            # Statuses only move forward (active -> removed / ended). Copy a
            # Sheet change only if the database copy is still active, so a
            # rerun after the switch never undoes a change made in the app.
            if identity_excludes and (status or "active") == "active" and sheet_status not in ("", "active"):
                updates.append((row_id, sheet_status))
            continue
        rec["row_key"] = key
        inserts.append(rec)
    return inserts, updates


def _existing(db: Database, table, prefix: str) -> Dict[str, Tuple[Any, str]]:
    from sqlalchemy import inspect, select

    if not inspect(db.engine).has_table(table.name):
        return {}
    status = table.c.status if "status" in table.c else None
    cols = [table.c.row_key, table.c.id] + ([status] if status is not None else [])
    with db.engine.connect() as conn:
        rows = conn.execute(select(*cols).where(table.c.row_key.like(prefix + ":%")))
        return {r[0]: (r[1], r[2] if status is not None else "") for r in rows}


def run(cfg, reader, *, apply: bool, out=print) -> Dict[str, Dict[str, int]]:
    from sqlalchemy import update

    db = Database(cfg.database_url, ssl_ca=cfg.database_ssl_ca, create=False)
    out(f"Database: {db.describe()}")
    out(f"Sheet:    {cfg.audit_sheet_id}")
    out("Mode:     " + ("APPLY (copying rows)" if apply else "dry run (nothing is changed)"))
    if apply:
        db.create_tables()

    plan = [
        (AUDIT_TAB, db.audit, AUDIT_COLUMNS, "sheet-audit", ()),
        (BATCH_TAB, db.batches, BATCH_COLUMNS, "sheet-covers", ("status",)),
        (CARD_TAB, db.cards, CARD_COLUMNS, "sheet-cards", ("status",)),
    ]
    summary: Dict[str, Dict[str, int]] = {}
    for tab, table, columns, prefix, excludes in plan:
        rows = reader.tab(tab, columns)
        existing = _existing(db, table, prefix)
        inserts, updates = _plan_table(rows, columns, prefix, existing, identity_excludes=excludes)
        if table is db.audit:
            for rec in inserts:
                rec["ts_at"] = _parse_ts(rec.get("ts"))
        if apply and (inserts or updates):
            with db.engine.begin() as conn:
                for i in range(0, len(inserts), CHUNK):
                    conn.execute(table.insert(), inserts[i:i + CHUNK])
                for row_id, status in updates:
                    conn.execute(update(table).where(table.c.id == row_id).values(status=status))
        summary[tab] = {
            "in_sheet": len(rows),
            "already_copied": len(rows) - len(inserts),
            "to_copy" if not apply else "copied": len(inserts),
            "status_updates": len(updates),
        }
        out(f"  {tab:<11} {len(rows):>6} in Sheet   {len(rows) - len(inserts):>6} already copied   "
            f"{len(inserts):>6} {'copied' if apply else 'to copy'}   {len(updates):>4} status updates")

    if apply:
        # Check every Sheet row now has a copy.
        for tab, table, columns, prefix, excludes in plan:
            have = len(_existing(db, table, prefix))
            want = summary[tab]["in_sheet"]
            flag = "OK" if have == want else "MISMATCH"
            out(f"  check {tab:<11} {have} of {want} rows in the database: {flag}")
            summary[tab]["verified"] = have
    else:
        out("Nothing was changed. Run again with --apply to copy the rows.")
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", default="config.ini")
    ap.add_argument("--apply", action="store_true", help="copy the rows (default is a dry run)")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    if not cfg.database_url:
        print("No database configured: add a [Database] section to config.ini (see deploy/README.md).")
        return 2
    if not cfg.audit_sheet_id:
        print("No Sheet configured: [Audit] sheet_id is empty.")
        return 2
    from .sheets_sink import load_sheet_credentials

    creds = load_sheet_credentials(cfg.audit_service_account_file, cfg.audit_service_account_json)
    if creds is None:
        print("Could not load the Google service-account key in [Audit] service_account_file.")
        return 2
    summary = run(cfg, SheetReader(cfg.audit_sheet_id, creds), apply=args.apply)
    if args.apply and any(s.get("verified") != s["in_sheet"] for s in summary.values()):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
