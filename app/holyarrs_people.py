"""HolyArrs asks made as the actual person, not the owner's key.

HolyArrs records who asked from the session that makes the ask, and has no "on
behalf of" field for API keys. So for each person we keep a HolyArrs session of
their own and make their asks with it:

* Silo users: ``POST /silo/auth/login`` has their password once, so it also signs
  them in to HolyArrs (``POST /api/v1/auth/media-server/silo``). Without the password
  that cannot be repeated later; when the session ends we fall back to the owner key
  until their next app sign-in.
* Plex users: we start a HolyArrs Plex PIN, approve it on plex.tv with the caller's
  own Plex token (``PUT /api/v2/pins/link``), then finish it. A server-scoped token
  (what the apps send for shared users) cannot approve a PIN; those asks use the
  owner key and the reason is logged.

Every failure falls back to the owner key, so asking always works. Sessions live in
SQLite (``holyarrs_people``), keyed by person: ``silo:<user id>`` or ``plex:<plex id>``.
"""

import asyncio
import json
import time
from typing import Optional
from urllib.parse import parse_qs, urlsplit

from .config import log, settings
from .db import get_db
from .http_client import http_client

PLEX_LINK_URL = "https://plex.tv/api/v2/pins/link"
# After a failed Plex link, wait this long before trying that person again.
_RETRY_AFTER = 3600
_FINISH_TRIES = 4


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


# ---------- Plex ----------

async def _link_plex(person: str, plex_token: str) -> Optional[tuple[dict, str]]:
    """Run the HolyArrs Plex PIN sign-in approved with the caller's token."""
    base = _base()
    start = await http_client().post(f"{base}/api/v1/auth/plex/start", json={}, timeout=20)
    if start.status_code != 200:
        log.info("HolyArrs Plex start for %s: %s %s", person, start.status_code, start.text[:200])
        return None
    data = start.json()
    pin_id = data.get("id")
    frag = urlsplit(data.get("auth_url") or "").fragment.lstrip("?")
    q = parse_qs(frag)
    client_id, code = (q.get("clientID") or [None])[0], (q.get("code") or [None])[0]
    if not (pin_id and client_id and code):
        log.info("HolyArrs Plex start for %s: no PIN in the answer", person)
        return None
    jar = dict(start.cookies.items())
    link = await http_client().put(PLEX_LINK_URL, data={"code": code}, timeout=15, headers={
        "X-Plex-Token": plex_token, "X-Plex-Client-Identifier": client_id,
        "X-Plex-Product": "Poptonium", "Accept": "application/json"})
    if link.status_code not in (200, 201, 204):
        log.info("Plex would not approve the HolyArrs PIN for %s (%s): the app sent a token "
                 "plex.tv does not accept (likely server-scoped); asks use the owner key",
                 person, link.status_code)
        return None
    for attempt in range(_FINISH_TRIES):
        fin = await http_client().post(f"{base}/api/v1/auth/plex/finish", json={"id": pin_id},
                                       headers={"Cookie": _cookie_header(jar)}, timeout=20)
        if fin.status_code in (202, 429) and attempt < _FINISH_TRIES - 1:
            await asyncio.sleep(1.1)
            continue
        got = _session_from(fin)
        if got is None:
            log.info("HolyArrs Plex finish for %s: %s %s", person, fin.status_code, fin.text[:200])
        return got
    return None  # pragma: no cover


async def plex_session(plex_id, plex_token: str, force: bool = False) -> Optional[tuple[dict, str]]:
    person = f"plex:{plex_id}"
    row = await _get(person)
    if row and row.get("cookies") and not force:
        return json.loads(row["cookies"]), row["csrf"]
    if row and row.get("failed_until", 0) > time.time() and not force:
        return None
    try:
        got = await _link_plex(person, plex_token)
    except Exception as e:
        log.info("HolyArrs Plex sign-in for %s failed: %s", person, e)
        got = None
    if got is None:
        await _put(person, None, None, failed_until=time.time() + _RETRY_AFTER)
        return None
    await _put(person, got[0], got[1])
    log.info("HolyArrs: %s signed in through Plex, asks are credited to them", person)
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
    identity = await resolve_caller_identity(token)
    if not identity or identity.get("plex_id") is None:
        return None
    got = await plex_session(identity["plex_id"], token)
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
            if attempt == 0 and person.startswith("plex:") and token:
                got = await plex_session(person.split(":", 1)[1], token, force=True)
                if got:
                    cookies, csrf = got
                    continue
            log.info("HolyArrs session for %s ended (%s); asks use the owner key", person, r.status_code)
            return None
        log.info("HolyArrs ask as %s: %s %s; retrying with the owner key", person, r.status_code, r.text[:200])
        return None
    return None  # pragma: no cover
