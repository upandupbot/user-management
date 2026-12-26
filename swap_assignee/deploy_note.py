"""Send one line about a deploy to Papertrail. Used by deploy/autodeploy.sh.

    python -m swap_assignee.deploy_note --name user-management --level warning "text"

Run from the app folder. Reads the Papertrail settings the app uses, from
config.ini or .env (systemd loads .env for the app, but not for this).
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from .config import load_config
from .papertrail_logger import ACTIVITY_LOGGER, PapertrailHTTPHandler, format_line

_ENV_NAMES = ("PAPERTRAIL_LOG_URL", "PAPERTRAIL_LOG_TOKEN")


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip() in _ENV_NAMES:
            os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="deploy-note", description=__doc__.splitlines()[0])
    parser.add_argument("--name", required=True, help="Papertrail name, e.g. user-management")
    parser.add_argument("--level", choices=("info", "warning", "error"), default="info")
    parser.add_argument("message")
    args = parser.parse_args(argv)
    _load_env_file(Path(".env"))
    cfg = load_config("config.ini")
    if not (cfg.papertrail_log_url and cfg.papertrail_token):
        print("Papertrail isn't configured; not sent.", file=sys.stderr)
        return 0
    record = logging.LogRecord(
        ACTIVITY_LOGGER, getattr(logging, args.level.upper()), __file__, 0, args.message, None, None)
    try:
        PapertrailHTTPHandler._post(cfg.papertrail_log_url, cfg.papertrail_token, format_line(args.name, record))
    except Exception as exc:  # noqa: BLE001 - a deploy never fails over its log line
        print(f"Couldn't send to Papertrail: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
