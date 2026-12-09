"""Configuration loading: config.ini + env-var overrides + secret masking."""
from __future__ import annotations

import configparser
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


DEFAULT_API_URL = "https://api.pipefy.com/graphql"
DEFAULT_PAPERTRAIL_HOST = "logs.papertrailapp.com"


@dataclass
class Config:
    pipefy_api_url: str
    pipefy_api_token: str
    source: str = "up-and-up"
    org_id: Optional[str] = None
    papertrail_token: Optional[str] = None
    papertrail_host: Optional[str] = None
    papertrail_port: Optional[int] = None
    # HTTPS log endpoint (preferred). Same key as the other integrations' segredo.ini.
    papertrail_log_url: Optional[str] = None
    audit_webhook_url: Optional[str] = None
    audit_sheet_id: Optional[str] = None
    audit_service_account_file: Optional[str] = None
    audit_service_account_json: Optional[str] = None
    web_password: Optional[str] = None
    web_secret_key: Optional[str] = None
    # Shared database (AWS Aurora / RDS) for history and saved changes. When
    # set, it replaces the Google Sheet; see swap_assignee/db_store.py.
    database_url: Optional[str] = None
    database_ssl_ca: Optional[str] = None
    # Ziflow API, for moving reviewers on open proofs with a swap.
    ziflow_token: Optional[str] = None
    ziflow_api_url: str = "https://api.ziflow.io/v1"

    def mask_token(self) -> str:
        return mask_secret(self.pipefy_api_token)


def mask_secret(value: Optional[str]) -> str:
    if not value:
        return ""
    if len(value) <= 4:
        return "****"
    return "****" + value[-4:]


def _clean(value):
    """Strip whitespace and any trailing inline comment (`;` or `#`)."""
    if value is None:
        return None
    s = str(value)
    # Cut at the first ' ;' or ' #' (require whitespace so URLs with # are safe).
    for marker in (" ;", "\t;", " #", "\t#"):
        i = s.find(marker)
        if i != -1:
            s = s[:i]
    return s.strip() or None


def load_config(path: str | os.PathLike[str] = "config.ini") -> Config:
    # inline_comment_prefixes makes configparser strip `; ...` / `# ...` from values.
    parser = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    p = Path(path)
    if p.exists():
        parser.read(p, encoding="utf-8")

    pipefy = parser["Pipefy"] if parser.has_section("Pipefy") else {}
    paper = parser["PaperTrail"] if parser.has_section("PaperTrail") else {}
    audit = parser["Audit"] if parser.has_section("Audit") else {}
    web = parser["Web"] if parser.has_section("Web") else {}

    api_url = _clean(pipefy.get("pipefy_api_url") if pipefy else None) or DEFAULT_API_URL
    # Defensive: the brief notes app.pipefy.com/graphql is wrong; rewrite it.
    if "app.pipefy.com" in api_url:
        api_url = DEFAULT_API_URL

    token = os.environ.get("PIPEFY_API_TOKEN") or _clean(pipefy.get("pipefy_api_token") if pipefy else None) or ""
    source = _clean(pipefy.get("source") if pipefy else None) or "up-and-up"
    org_id = _clean(pipefy.get("org_id") if pipefy else None)

    pt_token = os.environ.get("PAPERTRAIL_LOG_TOKEN") or _clean(paper.get("papertrail_log_token") if paper else None)
    pt_host = _clean(paper.get("papertrail_host") if paper else None) or DEFAULT_PAPERTRAIL_HOST
    pt_port_raw = _clean(paper.get("papertrail_port") if paper else None)
    pt_port = int(pt_port_raw) if pt_port_raw else None
    pt_log_url = os.environ.get("PAPERTRAIL_LOG_URL") or _clean(paper.get("papertrail_log_url") if paper else None)

    audit_webhook = (
        os.environ.get("SWAP_AUDIT_WEBHOOK_URL")
        or _clean(audit.get("webhook_url") if audit else None)
    )
    audit_sheet_id = (
        os.environ.get("SWAP_AUDIT_SHEET_ID")
        or _clean(audit.get("sheet_id") if audit else None)
    )
    audit_sa_file = (
        os.environ.get("SWAP_AUDIT_SERVICE_ACCOUNT_FILE")
        or _clean(audit.get("service_account_file") if audit else None)
    )
    # Raw JSON key content for hosted deployments where there is no key file
    # on disk (paste the whole key file into this env var).
    audit_sa_json = os.environ.get("SWAP_AUDIT_SERVICE_ACCOUNT_JSON")

    web_password = os.environ.get("SWAP_WEB_PASSWORD") or _clean(web.get("password") if web else None)
    web_secret_key = os.environ.get("SWAP_WEB_SECRET_KEY") or _clean(web.get("secret_key") if web else None)

    db = parser["Database"] if parser.has_section("Database") else {}
    database_url = database_url_from(db)
    database_ssl_ca = os.environ.get("SWAP_DB_SSL_CA") or _clean(db.get("ssl_ca") if db else None)

    zf = parser["Ziflow"] if parser.has_section("Ziflow") else {}
    ziflow_token = os.environ.get("ZIFLOW_TOKEN") or _clean(zf.get("ziflow_token") if zf else None)
    ziflow_api_url = (os.environ.get("ZIFLOW_API_URL") or _clean(zf.get("ziflow_api_url") if zf else None)
                      or "https://api.ziflow.io/v1")

    return Config(
        pipefy_api_url=api_url,
        pipefy_api_token=token,
        source=source,
        org_id=org_id,
        papertrail_token=pt_token or None,
        papertrail_host=pt_host,
        papertrail_port=pt_port,
        papertrail_log_url=pt_log_url or None,
        audit_webhook_url=audit_webhook or None,
        audit_sheet_id=audit_sheet_id or None,
        audit_service_account_file=audit_sa_file or None,
        audit_service_account_json=audit_sa_json or None,
        web_password=web_password or None,
        web_secret_key=web_secret_key or None,
        database_url=database_url,
        database_ssl_ca=database_ssl_ca or None,
        ziflow_token=ziflow_token or None,
        ziflow_api_url=ziflow_api_url.rstrip("/"),
    )


# SQLAlchemy driver per engine name in [Database] engine.
_DB_DRIVERS = {"mysql": "mysql+pymysql", "postgresql": "postgresql+psycopg"}


def database_url_from(section) -> Optional[str]:
    """The database URL, from SWAP_DB_URL or the [Database] section.

    Either one `url = mysql+pymysql://user:pass@host:3306/user_management`
    line, or the parts (engine, host, port, name, user, password), which
    are assembled with escaping so a password may contain any character.
    SWAP_DB_PASSWORD overrides the password, to keep it out of the file.
    Returns None when no database is configured.
    """
    url = os.environ.get("SWAP_DB_URL") or _clean(section.get("url") if section else None)
    if url:
        return url
    host = os.environ.get("SWAP_DB_HOST") or _clean(section.get("host") if section else None)
    if not host:
        return None
    engine = (_clean(section.get("engine") if section else None) or "mysql").lower()
    if engine not in _DB_DRIVERS:
        raise SystemExit(f"[Database] engine must be one of {', '.join(_DB_DRIVERS)}, not {engine!r}")
    port = _clean(section.get("port") if section else None)
    name = _clean(section.get("name") if section else None) or "user_management"
    user = os.environ.get("SWAP_DB_USER") or _clean(section.get("user") if section else None)
    # Read raw so a "%" in the password isn't treated as interpolation.
    raw_pw = section.get("password", raw=True) if hasattr(section, "parser") else (section or {}).get("password")
    password = os.environ.get("SWAP_DB_PASSWORD") or (raw_pw or "").strip()
    from sqlalchemy.engine import URL  # lazy: only needed when a database is configured

    query = {"charset": "utf8mb4"} if engine == "mysql" else {}
    return URL.create(
        _DB_DRIVERS[engine],
        username=user or None,
        password=password or None,
        host=host,
        port=int(port) if port else None,
        database=name,
        query=query,
    ).render_as_string(hide_password=False)
