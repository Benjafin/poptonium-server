"""HolyArrs asks made as the actual person, not the owner's key.

HolyArrs records who asked from the session that makes the ask, and has no "on
behalf of" field for API keys. So for each person we keep a HolyArrs session of
their own and make their asks with it:

* Silo users: ``POST /silo/auth/login`` has their password once, so it also signs
  them in to HolyArrs (``POST /api/v1/auth/media-server/silo``). Without the password
  that cannot be repeated later; when the session ends we fall back to the owner key
  until their next app sign-in.
* Plex users ask with the owner key: HolyArrs has no sign-in we can make for them.

Every failure falls back to the owner key, so asking always works. Sessions live in
SQLite (``holyarrs_people``), keyed by person (``silo:<user id>``).
"""

import json
import time
from typing import Optional

from .config import log, settings
from .db import get_db
from .http_client import http_client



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


async def _put(person: str, cookies: Optional[dict], csrf: Optional[str]) -> None:
    db = await get_db()
    try:
        await _ensure(db)
        await db.execute(
            "INSERT OR REPLACE INTO holyarrs_people (person, cookies, csrf, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (person, json.dumps(cookies) if cookies else None, csrf, time.time()))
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

async def sign_in_silo(user_id: str, username: str, password: str, email: Optional[str] = None) -> bool:
    """Sign a Silo user in to HolyArrs with the password they just gave the gateway.
    ``email`` is their Silo address, for HolyArrs' alerts (see ``offer_email``)."""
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
    try:
        await offer_email(person, email)
    except Exception as e:
        log.info("HolyArrs alert address for %s not set: %s", person, e)
    return True


async def _email_offered(person: str, mark: bool = False) -> bool:
    db = await get_db()
    try:
        await db.execute("CREATE TABLE IF NOT EXISTS holyarrs_email_offered "
                         "(person TEXT PRIMARY KEY, offered_at REAL NOT NULL)")
        if mark:
            await db.execute("INSERT OR IGNORE INTO holyarrs_email_offered VALUES (?, ?)", (person, time.time()))
            await db.commit()
            return True
        cur = await db.execute("SELECT 1 FROM holyarrs_email_offered WHERE person = ?", (person,))
        return await cur.fetchone() is not None
    finally:
        await db.close()


async def _as_person(person: str, method: str, path: str, body: Optional[dict] = None):
    """A HolyArrs call with the person's own session; keeps a rotated session cookie."""
    row = await _get(person)
    cookies = json.loads(row["cookies"])
    r = await http_client().request(method, f"{_base()}/api/v1/{path}", json=body, timeout=15,
                                    headers={"Cookie": _cookie_header(cookies), "X-CSRF-Token": row["csrf"]})
    rotated = {k: v for k, v in r.cookies.items() if k.startswith("holyarrs_session")}
    if rotated:
        await _put(person, {**cookies, **rotated}, row["csrf"])
    if r.status_code != 200:
        raise RuntimeError(f"{method} {path} -> {r.status_code}")
    return r.json()


async def offer_email(person: str, email: Optional[str]) -> None:
    """Give HolyArrs the person's Silo address for its alerts ("your request is ready")
    when they have none there. Once per person: whoever clears it later keeps it empty."""
    email = (email or "").strip()
    if not email or await _email_offered(person):
        return
    targets = await _as_person(person, "GET", "my/alerts")
    if not (targets.get("email") or "").strip():
        await _as_person(person, "PUT", "my/alerts", {**targets, "email": email})
        log.info("HolyArrs: %s gets alerts at their Silo address", person)
    await _email_offered(person, mark=True)


# ---------- asking ----------

async def person_for(token: Optional[str]) -> Optional[tuple[str, Optional[dict], Optional[str]]]:
    """(person key, cookies, csrf) for the caller; cookies None when we have no session."""
    from . import silo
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
    return None  # Plex callers ask with the owner key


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
    try:
        r = await http_client().post(f"{_base()}/api/v1/asks", json=body, timeout=30,
                                     headers={"Cookie": _cookie_header(cookies), "X-CSRF-Token": csrf})
    except Exception as e:
        log.info("HolyArrs ask as %s failed: %s", person, e)
        return None
    rotated = {k: v for k, v in r.cookies.items() if k.startswith("holyarrs_session")}
    if rotated:
        await _put(person, {**cookies, **rotated}, csrf)
    if r.status_code in (200, 201):
        return r.json()
    if r.status_code in (401, 403):
        await _put(person, None, None)
        log.info("HolyArrs session for %s ended (%s); asks use the owner key", person, r.status_code)
        return None
    log.info("HolyArrs ask as %s: %s %s; retrying with the owner key", person, r.status_code, r.text[:200])
    return None
