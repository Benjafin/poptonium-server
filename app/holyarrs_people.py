"""HolyArrs asks made as the actual person, not the owner's key.

HolyArrs records who asked from the session that makes the ask, and has no "on
behalf of" field for API keys. So for each person we keep a HolyArrs session of
their own and make their asks with it:

* Silo users: ``POST /silo/auth/login`` has their password once, so it also signs
  them in to HolyArrs (``POST /api/v1/auth/media-server/silo``). Without the password
  that cannot be repeated later; when the session ends we fall back to the owner key
  until their next app sign-in.
* Plex users (only with ``HOLYARRS_FORWARD_AUTH`` on): we sign them in through
  HolyArrs' trusted-proxy sign-in (``POST /api/v1/auth/forward/login``), naming
  them in ``Remote-User`` (``plex:<Plex account id>``, stable across renames) and
  ``Remote-Name`` (their Plex username). HolyArrs must trust this container's own
  address as a forward-auth peer; see docs/silo-gateway.md for the exact settings.
  HolyArrs matches that name only to a person with a trusted-proxy link, or makes a
  new member when joining is on; it does not match by Plex link.

Every failure falls back to the owner key, so asking always works. Sessions live in
SQLite (``holyarrs_people``), keyed by person: ``silo:<user id>`` or ``plex:<plex id>``.
"""

import json
import re
import time
from typing import Optional

from .config import log, settings
from .db import get_db
from .http_client import http_client

# After a refused sign-in, wait this long before trying that person again.
_RETRY_AFTER = 3600


def _base() -> str:
    return settings.HOLYARRS_URL.strip().rstrip("/")


def enabled() -> bool:
    return bool(_base())


async def _ensure(db) -> None:
    await db.execute("""
        CREATE TABLE IF NOT EXISTS holyarrs_people (
            person TEXT PRIMARY KEY,
            cookies TEXT,
            csrf TEXT,
            failed_until REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        )
    """)


async def _get(person: str) -> Optional[dict]:
    db = await get_db()
    try:
        await _ensure(db)
        cur = await db.execute("SELECT * FROM holyarrs_people WHERE person = ?", (person,))
        row = await cur.fetchone()
        return dict(row) if row else None
    finally:
        await db.close()


async def _put(person: str, cookies: Optional[dict], csrf: Optional[str], failed_until: float = 0) -> None:
    db = await get_db()
    try:
        await _ensure(db)
        await db.execute(
            "INSERT OR REPLACE INTO holyarrs_people (person, cookies, csrf, failed_until, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (person, json.dumps(cookies) if cookies else None, csrf, failed_until, time.time()))
        await db.commit()
    finally:
        await db.close()


def _cookie_header(cookies: dict) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def _session_from(resp, jar: Optional[dict] = None) -> Optional[tuple[dict, str]]:
    """(cookies, csrf) from a HolyArrs sign-in answer, or None (refused, two-factor)."""
    if resp.status_code != 200:
        return None
    try:
        body = resp.json()
    except ValueError:
        return None
    csrf = body.get("csrf") if isinstance(body, dict) else None
    cookies = dict(jar or {})
    cookies.update({k: v for k, v in resp.cookies.items() if k.startswith("holyarrs_session")})
    if not csrf or not any(k.startswith("holyarrs_session") for k in cookies):
        return None
    return {k: v for k, v in cookies.items() if k.startswith("holyarrs_session")}, csrf


# ---------- Silo ----------

async def sign_in_silo(user_id: str, username: str, password: str) -> bool:
    """Sign a Silo user in to HolyArrs with the password they just gave the gateway."""
    if not enabled():
        return False
    person = f"silo:{user_id}"
    try:
        r = await http_client().post(f"{_base()}/api/v1/auth/media-server/silo",
                                     json={"name": username, "password": password}, timeout=20)
    except Exception as e:
        log.info("HolyArrs sign-in for %s failed: %s (asks use the owner key)", person, e)
        return False
    got = _session_from(r)
    if got is None:
        log.info("HolyArrs refused the Silo sign-in for %s: %s %s (asks use the owner key)",
                 person, r.status_code, r.text[:200])
        return False
    await _put(person, got[0], got[1])
    log.info("HolyArrs: %s signed in, asks are credited to them", person)
    return True


# ---------- Plex (trusted-proxy sign-in) ----------

def forward_enabled() -> bool:
    return enabled() and settings.HOLYARRS_FORWARD_AUTH.strip().lower() in ("1", "on", "true", "yes")


async def plex_session(plex_id, username: Optional[str], force: bool = False) -> Optional[tuple[dict, str]]:
    """The HolyArrs session of a Plex person, signing them in through the trusted
    proxy when needed. None (owner key) when that is off or HolyArrs refuses."""
    if not forward_enabled():
        return None
    person = f"plex:{plex_id}"
    row = await _get(person)
    if row and row.get("cookies") and not force:
        return json.loads(row["cookies"]), row["csrf"]
    if row and row.get("failed_until", 0) > time.time() and not force:
        return None  # refused recently: HolyArrs counts refusals against our address
    headers = {"Remote-User": person}
    if username:
        headers["Remote-Name"] = re.sub(r"[\x00-\x1f,]", "", username)[:200]
    try:
        r = await http_client().post(f"{_base()}/api/v1/auth/forward/login", headers=headers, timeout=20)
    except Exception as e:
        log.info("HolyArrs proxy sign-in for %s failed: %s (asks use the owner key)", person, e)
        return None
    got = _session_from(r)
    if got is None:
        log.info("HolyArrs refused the proxy sign-in for %s: %s %s (asks use the owner key)",
                 person, r.status_code, r.text[:200])
        await _put(person, None, None, failed_until=time.time() + _RETRY_AFTER)
        return None
    await _put(person, got[0], got[1])
    log.info("HolyArrs: %s signed in through the trusted proxy, asks are credited to them", person)
    return got


# ---------- asking ----------

async def person_for(token: Optional[str]) -> Optional[tuple[str, Optional[dict], Optional[str]]]:
    """(person key, cookies, csrf) for the caller; cookies None when we have no session."""
    from . import silo
    from .client_auth import resolve_caller_identity
    if not token or not enabled():
        return None
    if silo.is_gateway_token(token):
        s = await silo.session_for(token)
        if s is None:
            return None
        row = await _get(f"silo:{s.user_id}")
        if row and row.get("cookies"):
            return f"silo:{s.user_id}", json.loads(row["cookies"]), row["csrf"]
        return f"silo:{s.user_id}", None, None
    if not forward_enabled():
        return None
    identity = await resolve_caller_identity(token)
    if not identity or identity.get("plex_id") is None:
        return None
    got = await plex_session(identity["plex_id"], identity.get("username"))
    person = f"plex:{identity['plex_id']}"
    return (person, got[0], got[1]) if got else (person, None, None)


async def ask(token: Optional[str], body: dict) -> Optional[dict]:
    """Make the ask as the caller. Returns HolyArrs' answer, or None when the caller
    has no usable HolyArrs session (the caller then asks with the owner key)."""
    try:
        who = await person_for(token)
    except Exception as e:
        log.info("HolyArrs person lookup failed: %s", e)
        return None
    if not who or who[1] is None:
        return None
    person, cookies, csrf = who
    for attempt in (0, 1):
        try:
            r = await http_client().post(f"{_base()}/api/v1/asks", json=body, timeout=30,
                                         headers={"Cookie": _cookie_header(cookies), "X-CSRF-Token": csrf})
        except Exception as e:
            log.info("HolyArrs ask as %s failed: %s", person, e)
            return None
        rotated = {k: v for k, v in r.cookies.items() if k.startswith("holyarrs_session")}
        if rotated:
            cookies = {**cookies, **rotated}
            await _put(person, cookies, csrf)
        if r.status_code in (200, 201):
            return r.json()
        if r.status_code in (401, 403):
            await _put(person, None, None)
            if attempt == 0 and person.startswith("plex:"):
                got = await plex_session(person.split(":", 1)[1], None, force=True)
                if got:
                    cookies, csrf = got
                    continue
            log.info("HolyArrs session for %s ended (%s); asks use the owner key", person, r.status_code)
            return None
        log.info("HolyArrs ask as %s: %s %s; retrying with the owner key", person, r.status_code, r.text[:200])
        return None
    return None  # pragma: no cover
