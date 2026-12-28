"""Silo media server: connection, signed-in sessions, and the sign-in endpoints.

Silo is an opt-in second media server (``SILO_URL``; empty means no Silo and
nothing here is reachable). The apps talk to it through the gateway under
``/silo`` in Plex shapes (``silo_gateway``), carrying a gateway token where they
would carry a Plex token.

Why the gateway keeps the Silo login itself: Silo only lets admins create API
keys, and no user scope covers playback, so a per-user key cannot play anything.
Instead ``POST /silo/auth/login`` signs in to Silo, keeps that login session
(access + refresh token, the chosen profile and its PIN proof) in our database,
and hands the app an opaque token (``psg_...``). Only its SHA-256 is stored.
Every gateway call maps the token to the session and calls Silo as that profile,
refreshing the access token when it runs out. Logout ends the Silo session.
"""

import asyncio
import contextvars
import hashlib
import json
import secrets
import time
import uuid
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .config import log, settings
from .db import get_db
from .http_client import http_client

router = APIRouter()

TOKEN_PREFIX = "psg_"
# Refresh this long before Silo says the access token expires.
_REFRESH_MARGIN = 120
# Validated tokens are trusted this long before the session row is read again.
_VALID_TTL = 300
_session_cache: dict[str, tuple[float, "SiloSession"]] = {}
_refresh_locks: dict[str, asyncio.Lock] = {}
_server_cache: dict = {"expiry": 0.0, "info": None}

# The Silo session a backend feature (section resolution) runs for; None = Plex.
CALLER: contextvars.ContextVar = contextvars.ContextVar("silo_caller", default=None)


def configured() -> bool:
    return bool(settings.SILO_URL.strip())


def is_gateway_token(token: Optional[str]) -> bool:
    return bool(token) and token.startswith(TOKEN_PREFIX)


def api_url(path: str) -> str:
    """Absolute Silo URL for an /api/v2 path (``catalog`` or ``/api/v2/catalog``)."""
    base = settings.SILO_URL.strip().rstrip("/")
    if path.startswith("/api/v2/"):
        return f"{base}{path}"
    return f"{base}/api/v2/{path.lstrip('/')}"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def ensure_schema(db) -> None:
    await db.execute("""
        CREATE TABLE IF NOT EXISTS silo_sessions (
            token_hash TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            username TEXT,
            email TEXT,
            profile_id TEXT NOT NULL,
            profile_name TEXT,
            profile_avatar TEXT,
            profile_token TEXT,
            access_token TEXT NOT NULL,
            access_expiry REAL NOT NULL,
            refresh_token TEXT NOT NULL,
            device_id TEXT,
            created_at REAL NOT NULL
        )
    """)


class SiloSession:
    """One signed-in Silo profile, as the gateway token names it."""

    __slots__ = ("token_hash", "user_id", "username", "email", "profile_id", "profile_name",
                 "profile_avatar", "profile_token", "access_token", "access_expiry",
                 "refresh_token", "device_id")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))

    @property
    def identity(self) -> str:
        """Key for per-user stores (subtitle prefs and so on)."""
        return f"silo:{self.user_id}:{self.profile_id}"

    def headers(self) -> dict:
        h = {"Authorization": f"Bearer {self.access_token}", "X-Profile-Id": self.profile_id,
             "Accept": "application/json"}
        if self.profile_token:
            h["X-Profile-Token"] = self.profile_token
        if self.device_id:
            h["X-Silo-Device-Id"] = self.device_id
        return h


async def _load(token_hash: str) -> Optional[SiloSession]:
    db = await get_db()
    try:
        await ensure_schema(db)
        cur = await db.execute("SELECT * FROM silo_sessions WHERE token_hash = ?", (token_hash,))
        row = await cur.fetchone()
        return SiloSession(**dict(row)) if row else None
    finally:
        await db.close()


async def _save(s: SiloSession) -> None:
    db = await get_db()
    try:
        await ensure_schema(db)
        cols = list(SiloSession.__slots__)
        await db.execute(
            f"INSERT OR REPLACE INTO silo_sessions ({', '.join(cols)}, created_at) "
            f"VALUES ({', '.join('?' for _ in cols)}, ?)",
            [getattr(s, c) for c in cols] + [time.time()],
        )
        await db.commit()
    finally:
        await db.close()


async def _delete(token_hash: str) -> None:
    _session_cache.pop(token_hash, None)
    db = await get_db()
    try:
        await ensure_schema(db)
        await db.execute("DELETE FROM silo_sessions WHERE token_hash = ?", (token_hash,))
        await db.commit()
    finally:
        await db.close()


async def _refresh(s: SiloSession) -> bool:
    """Swap the refresh token for a new pair. False when Silo ended the session."""
    lock = _refresh_locks.setdefault(s.token_hash, asyncio.Lock())
    async with lock:
        fresh = await _load(s.token_hash)
        if fresh is None:
            return False
        if fresh.access_token != s.access_token and fresh.access_expiry > time.time() + _REFRESH_MARGIN:
            # Another request refreshed while we waited.
            s.access_token, s.access_expiry, s.refresh_token = (
                fresh.access_token, fresh.access_expiry, fresh.refresh_token)
            return True
        try:
            r = await http_client().post(api_url("auth/refresh"),
                                         json={"refresh_token": fresh.refresh_token}, timeout=15)
        except Exception as e:
            log.warning("Silo token refresh failed: %s", e)
            raise HTTPException(502, "Silo unreachable")
        if r.status_code != 200:
            log.info("Silo refresh for %s -> %s; session ended", s.identity, r.status_code)
            if r.status_code in (400, 401, 403):
                await _delete(s.token_hash)
                return False
            raise HTTPException(502, f"Silo refresh failed ({r.status_code})")
        data = r.json()
        s.access_token = data["access_token"]
        s.refresh_token = data.get("refresh_token") or fresh.refresh_token
        s.access_expiry = time.time() + float(data.get("expires_in") or 900)
        await _save(s)
        _session_cache[s.token_hash] = (time.time() + _VALID_TTL, s)
        return True


async def session_for(token: Optional[str]) -> Optional[SiloSession]:
    """The live session a gateway token names, with a usable access token, or None."""
    if not configured() or not is_gateway_token(token):
        return None
    key = _digest(token)
    hit = _session_cache.get(key)
    s = hit[1] if hit and hit[0] > time.time() else await _load(key)
    if s is None:
        _session_cache.pop(key, None)
        return None
    if s.access_expiry <= time.time() + _REFRESH_MARGIN and not await _refresh(s):
        return None
    if not hit or hit[0] <= time.time():
        if len(_session_cache) > 4096:
            _session_cache.clear()
        _session_cache[key] = (time.time() + _VALID_TTL, s)
    return s


async def session_by_hash(token_hash: str) -> Optional[SiloSession]:
    """A live session by its stored token hash (for links made by a signed-in user)."""
    if not configured() or not token_hash:
        return None
    s = await _load(token_hash)
    if s is None:
        return None
    if s.access_expiry <= time.time() + _REFRESH_MARGIN and not await _refresh(s):
        return None
    return s


def token_from(request: Request) -> Optional[str]:
    return (request.headers.get("X-Plex-Token")
            or request.query_params.get("X-Plex-Token")
            or request.query_params.get("x-plex-token"))


async def require_session(request: Request) -> SiloSession:
    """Dependency for the gateway: the caller's Silo session, or 401 (403 when the
    admin allows Plex sign-in only)."""
    if not configured():
        raise HTTPException(404, "Silo is not configured")
    from . import auth_provider
    auth_provider.require_silo_allowed()
    s = await session_for(token_from(request))
    if s is None:
        raise HTTPException(401, "Sign in to Silo again")
    return s


async def call(s: SiloSession, method: str, path: str, *, params=None, json_body=None,
               timeout: float = 20, ok=(200, 201, 204)):
    """Call Silo as the session's profile. Retries once after a refresh on 401.
    Returns the httpx response for statuses in `ok`, else raises HTTPException."""
    for attempt in (0, 1):
        try:
            r = await http_client().request(method, api_url(path), params=params, json=json_body,
                                            headers=s.headers(), timeout=timeout)
        except Exception as e:
            log.warning("Silo %s %s failed: %s", method, path, e)
            raise HTTPException(502, "Silo unreachable")
        if r.status_code == 401 and attempt == 0:
            if not await _refresh(s):
                raise HTTPException(401, "Sign in to Silo again")
            continue
        if r.status_code in ok:
            return r
        log.info("Silo %s %s -> %s %s", method, path, r.status_code, r.text[:200])
        raise HTTPException(r.status_code if r.status_code < 500 else 502,
                            _problem_detail(r) or f"Silo error {r.status_code}")
    raise HTTPException(401, "Sign in to Silo again")  # pragma: no cover


async def get_json(s: SiloSession, path: str, params=None, timeout: float = 20):
    return (await call(s, "GET", path, params=params, timeout=timeout)).json()


def _problem_detail(r) -> Optional[str]:
    try:
        body = r.json()
    except Exception:
        return None
    if isinstance(body, dict):
        return body.get("detail") or body.get("title")
    return None


async def server_info(force: bool = False) -> dict:
    """{server_id, server_name, installation_id} for this Silo, cached."""
    now = time.time()
    if not force and _server_cache["info"] and _server_cache["expiry"] > now:
        return _server_cache["info"]
    info = {"server_id": None, "server_name": None}
    try:
        r = await http_client().get(api_url("system/identity"), timeout=6)
        if r.status_code == 200:
            info["server_id"] = r.json().get("server_id")
        b = await http_client().get(api_url("theme/branding"), timeout=6)
        if b.status_code == 200:
            bj = b.json()
            info["server_name"] = bj.get("server_name") or bj.get("name") or bj.get("app_name")
    except Exception as e:
        log.warning("Silo identity failed: %s", e)
    if not info["server_name"]:
        info["server_name"] = "Silo"
    if info["server_id"]:
        _server_cache.update(expiry=now + 600, info=info)
    return info


async def installation_id(s: SiloSession) -> str:
    """The playback installation id start/progress/stop must carry, cached."""
    info = await server_info()
    if info.get("installation_id"):
        return info["installation_id"]
    data = await get_json(s, "playback/capabilities")
    info["installation_id"] = data.get("installation_id")
    return info["installation_id"]


async def probe(url: str) -> tuple[bool, str]:
    """Admin config test: is a Silo server answering at `url`?"""
    try:
        r = await http_client().get(f"{url.rstrip('/')}/api/v2/system/identity", timeout=6)
    except Exception as e:
        return False, f"Unreachable: {e}"
    if r.status_code == 200 and (r.json() or {}).get("server_id"):
        return True, "Connected to Silo"
    return False, f"No Silo server there (HTTP {r.status_code})"


# ---------- Sign-in endpoints ----------

class LoginBody(BaseModel):
    username: str
    password: str
    profile_id: Optional[str] = None
    pin: Optional[str] = None
    device_name: Optional[str] = None
    device_id: Optional[str] = None


def _profile_out(p: dict) -> dict:
    avatar = p.get("avatar_url")
    return {"id": p.get("id"), "name": p.get("name"), "has_pin": bool(p.get("has_pin")),
            "avatar_url": f"/silo/avatar?u={avatar}" if avatar and avatar.startswith("/") else avatar}


@router.post("/silo/auth/login")
async def silo_login(body: LoginBody):
    """Sign in to Silo. With several profiles and none chosen, answers
    ``{needs_profile, profiles}`` and keeps nothing; the app asks again with
    ``profile_id`` (and ``pin`` for a locked profile)."""
    if not configured():
        raise HTTPException(404, "Silo is not configured")
    from . import auth_provider
    auth_provider.require_silo_allowed()
    device_id = body.device_id or str(uuid.uuid4())
    dev_headers = {"X-Silo-Device-Id": device_id[:128],
                   "X-Silo-Device-Name": (body.device_name or "Poptonium")[:120],
                   "X-Silo-Device-Platform": "Poptonium"}
    try:
        r = await http_client().post(api_url("auth/login"),
                                     json={"username": body.username, "password": body.password},
                                     headers=dev_headers, timeout=20)
    except Exception as e:
        raise HTTPException(502, f"Silo unreachable: {e}")
    if r.status_code != 200:
        status = 401 if r.status_code in (400, 401, 403, 422) else (429 if r.status_code == 429 else 502)
        return JSONResponse({"detail": _problem_detail(r) or "Sign-in failed"}, status_code=status)
    pair = r.json()
    access, refresh = pair["access_token"], pair["refresh_token"]
    user = pair.get("user") or {}

    async def end_login():
        try:
            await http_client().post(api_url("auth/logout"), json={"refresh_token": refresh},
                                     headers={"Authorization": f"Bearer {access}"}, timeout=10)
        except Exception:
            pass

    auth_h = {"Authorization": f"Bearer {access}", "Accept": "application/json"}
    pr = await http_client().get(api_url("profiles"), headers=auth_h, timeout=15)
    profiles = (pr.json() or {}).get("items") or [] if pr.status_code == 200 else []
    if not profiles:
        await end_login()
        raise HTTPException(502, "Silo returned no profiles for this account")

    chosen = None
    if body.profile_id:
        chosen = next((p for p in profiles if str(p.get("id")) == body.profile_id), None)
        if chosen is None:
            await end_login()
            raise HTTPException(404, "No such profile")
    elif len(profiles) == 1:
        chosen = profiles[0]
    if chosen is None or (chosen.get("has_pin") and not body.pin):
        await end_login()
        return {"needs_profile": True, "profiles": [_profile_out(p) for p in profiles]}

    profile_token = None
    if chosen.get("has_pin"):
        vr = await http_client().post(api_url(f"profiles/{chosen['id']}/verify-pin"),
                                      json={"pin": body.pin}, headers=auth_h, timeout=15)
        if vr.status_code == 429:
            await end_login()
            return JSONResponse({"detail": "Too many incorrect PINs. Try again later."}, status_code=429)
        vj = vr.json() if vr.status_code == 200 else {}
        if not vj.get("valid"):
            await end_login()
            return JSONResponse({"detail": "Incorrect PIN", "needs_profile": True,
                                 "profiles": [_profile_out(p) for p in profiles]}, status_code=401)
        profile_token = vj.get("profile_token")

    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    s = SiloSession(
        token_hash=_digest(token), user_id=str(user.get("id")), username=user.get("username"),
        email=user.get("email"), profile_id=str(chosen["id"]), profile_name=chosen.get("name"),
        profile_avatar=chosen.get("avatar_url"), profile_token=profile_token,
        access_token=access, access_expiry=time.time() + float(pair.get("expires_in") or 900),
        refresh_token=refresh, device_id=device_id[:128],
    )
    await _save(s)
    # Credit this person's HolyArrs asks to them (needs the password, so only now).
    from . import holyarrs_people
    if holyarrs_people.enabled():
        asyncio.create_task(holyarrs_people.sign_in_silo(s.user_id, body.username, body.password, s.email))
    from . import silo_prefs_copy
    silo_prefs_copy.after_sign_in(s)
    info = await server_info()
    return {
        "token": token,
        "user": _user_out(s),
        "profile": {"id": s.profile_id, "name": s.profile_name},
        "server": {"id": info.get("server_id"), "name": info.get("server_name")},
    }


def _user_out(s: SiloSession) -> dict:
    avatar = s.profile_avatar
    return {"id": s.user_id, "name": s.profile_name or s.username, "username": s.username,
            "email": s.email,
            "avatar_url": f"/silo/avatar?u={avatar}" if avatar and avatar.startswith("/") else avatar}


@router.post("/silo/auth/logout")
async def silo_logout(request: Request):
    token = token_from(request)
    s = await session_for(token) if is_gateway_token(token) else None
    if s is None:
        return {"ok": True}
    try:
        await http_client().post(api_url("auth/logout"), json={"refresh_token": s.refresh_token},
                                 headers=s.headers(), timeout=10)
    except Exception as e:
        log.info("Silo logout call failed (session dropped anyway): %s", e)
    await _delete(s.token_hash)
    return {"ok": True}


@router.get("/silo/account")
async def silo_account(request: Request):
    s = await require_session(request)
    out = _user_out(s)
    out.pop("username", None)
    out["profile"] = {"id": s.profile_id, "name": s.profile_name}
    return out
