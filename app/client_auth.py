"""Client authentication for abuse-sensitive endpoints.

The iOS app has no account with this service, but every user already holds a Plex
token that the server authorizes. For endpoints that mutate state or spend a
shared quota (Overseerr requests, OpenSubtitles downloads, the plugin proxy) we
require the caller to present that Plex token (``X-Plex-Token`` header or query
param) and validate it against the configured Plex server. This stops anonymous
internet callers from abusing those endpoints when the service is exposed
alongside Plex, without the app needing a separate login.

Silo users present a gateway token (``psg_...``, see ``silo``) instead; it passes
the same gates, and per-user stores key them as ``silo:<user>:<profile>``.

The service always runs alongside Plex, so if Plex isn't configured we can't
validate and the gate fails CLOSED (returns 503).
"""

import hashlib
import re
import time
from typing import Optional

from fastapi import HTTPException, Request

from . import auth_provider, silo
from .config import PLEX_TV_USER_URL, log, settings
from .http_client import http_client
from .plex import plex_configured

# Positive validations are cached briefly so a burst of client calls (a library
# refresh fires many) costs at most one Plex round-trip per token per window.
_VALID_TTL = 300  # seconds
_token_cache: dict[str, float] = {}            # sha256(token) -> expiry
_account_cache: dict[str, tuple[float, str]] = {}  # sha256(token) -> (expiry, account_id)
_identity_cache: dict[str, tuple[float, dict]] = {}  # sha256(token) -> (expiry, identity)
_CACHE_MAX = 4096

# The iOS client authenticates each user with their *server-scoped* Plex access
# token. That token authorizes against the PMS (so validate_plex_token passes) but
# plex.tv rejects it (401), so plex_user_identity() below can't identify the caller
# for Overseerr attribution. The owner's shared-users list DOES expose, per user,
# that same access token alongside their numeric Plex account id (which equals the
# Overseerr ``plexId``) and email — so we build a local token-digest -> identity map
# from it and resolve callers against it first, falling back to plex.tv only for
# tokens not present (e.g. a genuine account token). Sharing changes rarely, so the
# map is cached for a long window.
_SHARED_MAP_TTL = 600  # seconds
_shared_map_cache: dict = {"expiry": 0.0, "by_digest": {}}


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def validate_plex_token(token: str) -> bool:
    """True if `token` is accepted by the Plex server (i.e. a real authorized
    user of this server). Cached on success for a short window."""
    if not token:
        return False
    key = _digest(token)
    hit = _token_cache.get(key)
    if hit and hit > time.time():
        return True
    try:
        # /library/sections returns 200 only for a token with library access,
        # 401 otherwise. Cheap and works for owner + shared users alike.
        resp = await http_client().get(
            f"{settings.PLEX_URL}/library/sections",
            headers={"X-Plex-Token": token, "Accept": "application/json"},
            timeout=8,
        )
    except Exception as e:
        log.warning("Plex token validation failed: %s", e)
        return False
    if resp.status_code == 200:
        if len(_token_cache) > _CACHE_MAX:
            _token_cache.clear()
        _token_cache[key] = time.time() + _VALID_TTL
        return True
    return False


async def plex_account_id(token: str) -> Optional[str]:
    """Resolve the Plex account id (uuid) that owns `token`, via plex.tv. Only a
    real account token resolves, so this both authenticates and identifies the
    caller. Mirrors the app's own account-id derivation (uuid, falling back to the
    numeric id). Cached briefly per token."""
    if not token:
        return None
    key = _digest(token)
    hit = _account_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        resp = await http_client().get(
            PLEX_TV_USER_URL,
            headers={"X-Plex-Token": token, "Accept": "application/json"},
            timeout=8,
        )
    except Exception as e:
        log.warning("Plex account resolution failed: %s", e)
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except Exception:
        return None
    account_id = data.get("uuid") or (str(data["id"]) if data.get("id") is not None else None)
    if account_id:
        if len(_account_cache) > _CACHE_MAX:
            _account_cache.clear()
        _account_cache[key] = (time.time() + _VALID_TTL, account_id)
    return account_id


async def plex_user_identity(token: str) -> Optional[dict]:
    """Resolve the caller's plex.tv identity — the numeric Plex account id and
    email — used to map them to their Overseerr account (Overseerr keys users on
    ``plexId``/email). Only a real account token resolves. Cached briefly per
    token. Returns ``{"plex_id": int|None, "email": str|None}`` or None."""
    if not token:
        return None
    key = _digest(token)
    hit = _identity_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        resp = await http_client().get(
            PLEX_TV_USER_URL,
            headers={"X-Plex-Token": token, "Accept": "application/json"},
            timeout=8,
        )
    except Exception as e:
        log.warning("Plex identity resolution failed: %s", e)
        return None
    if resp.status_code != 200:
        # A token can have Plex SERVER access yet be rejected by plex.tv (e.g. a
        # server-scoped or managed token), which blocks per-user attribution.
        log.info("Plex identity: plex.tv /api/v2/user -> %s for token %s… (no attribution)",
                 resp.status_code, _digest(token)[:8])
        return None
    try:
        data = resp.json()
    except Exception:
        return None
    identity = {
        "plex_id": data.get("id"),
        "email": (data.get("email") or "").strip().lower() or None,
    }
    if len(_identity_cache) > _CACHE_MAX:
        _identity_cache.clear()
    _identity_cache[key] = (time.time() + _VALID_TTL, identity)
    return identity


def _shared_attr(tag: str, name: str) -> Optional[str]:
    m = re.search(name + r'="([^"]*)"', tag)
    return m.group(1) if m else None


async def _plex_shared_identity_map() -> dict[str, dict]:
    """Map ``sha256(token) -> {"plex_id": int, "email": str|None}`` for every user
    shared to this server (plus the owner), built from the owner's plex.tv
    shared-servers list. Cached; on any failure the previous map (possibly empty)
    is returned so a transient blip just falls back to per-token resolution."""
    now = time.time()
    if _shared_map_cache["expiry"] > now and _shared_map_cache["by_digest"]:
        return _shared_map_cache["by_digest"]

    by_digest: dict[str, dict] = {}
    try:
        idr = await http_client().get(
            f"{settings.PLEX_URL}/identity",
            headers={"X-Plex-Token": settings.PLEX_TOKEN, "Accept": "application/json"},
            timeout=8,
        )
        machine_id = idr.json().get("MediaContainer", {}).get("machineIdentifier")

        # The owner's own token is a real account token — resolve it directly so
        # the owner's own requests attribute correctly too.
        owner = await plex_user_identity(settings.PLEX_TOKEN)
        if owner and owner.get("plex_id") is not None:
            by_digest[_digest(settings.PLEX_TOKEN)] = owner

        if machine_id:
            resp = await http_client().get(
                f"https://plex.tv/api/servers/{machine_id}/shared_servers",
                headers={"X-Plex-Token": settings.PLEX_TOKEN},
                timeout=15,
            )
            if resp.status_code == 200:
                for m in re.finditer(r"<SharedServer\b[^>]*>", resp.text):
                    tag = m.group(0)
                    access = _shared_attr(tag, "accessToken")
                    user_id = _shared_attr(tag, "userID")
                    if not access or not user_id:
                        continue
                    try:
                        plex_id = int(user_id)
                    except (TypeError, ValueError):
                        continue
                    email = (_shared_attr(tag, "email") or "").strip().lower() or None
                    by_digest[_digest(access)] = {"plex_id": plex_id, "email": email}
            else:
                log.error("Plex shared_servers list failed: %s", resp.status_code)
    except Exception as e:
        log.warning("Plex shared-identity map build failed: %s", e)

    if by_digest:
        _shared_map_cache.update(expiry=now + _SHARED_MAP_TTL, by_digest=by_digest)
        return by_digest
    return _shared_map_cache["by_digest"]


async def resolve_caller_identity(token: str) -> Optional[dict]:
    """Resolve the requesting caller's Plex identity (``{"plex_id", "email"}``) for
    Overseerr attribution. Tries the local shared-users map first — this is what
    handles the server-scoped access tokens the client actually sends — then falls
    back to the plex.tv account lookup for a full account token not in that map."""
    if not token or silo.is_gateway_token(token):
        return None  # Silo callers have no Plex identity: owner attribution
    mapped = (await _plex_shared_identity_map()).get(_digest(token))
    if mapped is not None:
        return mapped
    return await plex_user_identity(token)


async def plex_user_can_access(token: str, rating_key: str) -> bool:
    """True if `token` (the caller's own Plex token) can read the given library
    item — i.e. the user actually has access to it. Used to gate server-side
    actions performed with the admin token against a client-supplied ratingKey."""
    if not token or not rating_key or silo.is_gateway_token(token):
        return False
    # Accept either a bare key or a /library/metadata/<k> path.
    rk = str(rating_key).strip().strip("/").split("/")[-1]
    if not rk:
        return False
    try:
        resp = await http_client().get(
            f"{settings.PLEX_URL}/library/metadata/{rk}",
            headers={"X-Plex-Token": token, "Accept": "application/json"},
            timeout=8,
        )
    except Exception as e:
        log.warning("Plex item access check failed: %s", e)
        return False
    return resp.status_code == 200


def _extract_plex_token(request: Request) -> Optional[str]:
    return (
        request.headers.get("X-Plex-Token")
        or request.query_params.get("X-Plex-Token")
        or request.query_params.get("x-plex-token")
    )


async def require_plex_user(request: Request) -> None:
    """Dependency: allow only callers presenting a Plex token this server accepts,
    or a live Silo gateway token."""
    token = _extract_plex_token(request)
    if silo.is_gateway_token(token):
        auth_provider.require_silo_allowed()
        if await silo.session_for(token) is None:
            raise HTTPException(401, "Sign in to Silo again")
        return
    if token:
        auth_provider.require_plex_allowed()
    if not plex_configured():
        raise HTTPException(503, "Client authentication unavailable: Plex not configured")
    if not token or not await validate_plex_token(token):
        raise HTTPException(401, "A valid Plex token is required")


async def require_plex_user_token(request: Request) -> str:
    """Like `require_plex_user`, but returns the validated token for handlers that
    must then act on the caller's behalf (e.g. verify item access)."""
    await require_plex_user(request)
    return _extract_plex_token(request)  # guaranteed present once the gate passes


# ---------- Silo accounts that are also Plex people ----------
# A person signed in with Silo shares the per-user stores (subtitle prefs) of their
# Plex account: the Silo account's primary profile is linked to the one Plex person
# whose email, else username, matches it exactly. Other profiles of the household keep
# their own store (silo:<user>:<profile>).
_LINK_TTL = 600
_plex_people_cache: dict = {"expiry": 0.0, "people": []}
_link_cache: dict[str, tuple[float, str]] = {}


async def _plex_people() -> list[dict]:
    """The owner and everyone the owner shares with: {account_id, email, username, title}.
    account_id is what plex_account_id() returns for that person's own token (uuid)."""
    now = time.time()
    if _plex_people_cache["expiry"] > now:
        return _plex_people_cache["people"]
    people: list[dict] = []
    if not settings.PLEX_TOKEN:
        return people
    hdr = {"X-Plex-Token": settings.PLEX_TOKEN, "Accept": "application/json"}
    try:
        me = await http_client().get(PLEX_TV_USER_URL, headers=hdr, timeout=10)
        if me.status_code == 200:
            d = me.json()
            # The owner is always account 1 on their own server.
            people.append({"account_id": d.get("uuid") or str(d.get("id")), "server_id": "1", "email": d.get("email"),
                           "username": d.get("username"), "title": d.get("title")})
        users = await http_client().get("https://plex.tv/api/users",
                                        headers={"X-Plex-Token": settings.PLEX_TOKEN}, timeout=15)
        if users.status_code == 200:
            for tag in re.findall(r"<User\b[^>]*>", users.text):
                thumb = _shared_attr(tag, "thumb") or ""
                m = re.search(r"/users/([0-9a-f]+)/avatar", thumb)
                uid = _shared_attr(tag, "id")
                people.append({"account_id": m.group(1) if m else uid, "server_id": uid, "email": _shared_attr(tag, "email"),
                               "username": _shared_attr(tag, "username"), "title": _shared_attr(tag, "title")})
    except Exception as e:
        log.warning("Plex people list failed: %s", e)
        return _plex_people_cache["people"]
    _plex_people_cache.update(expiry=now + _LINK_TTL, people=people)
    return people


async def linked_plex_account(session) -> Optional[str]:
    """The Plex account id a Silo session shares its per-user stores with, or None."""
    hit = _link_cache.get(session.identity)
    if hit and hit[0] > time.time():
        return hit[1] or None
    person = await plex_person_of(session)
    linked = str(person["account_id"]) if person and person.get("account_id") else ""
    if linked:
        log.info("Silo %s shares per-user settings with Plex account %s", session.identity, linked)
    if len(_link_cache) > 4096:
        _link_cache.clear()
    _link_cache[session.identity] = (time.time() + _LINK_TTL, linked)
    return linked or None


async def plex_person_of(session) -> Optional[dict]:
    """The one Plex person (see _plex_people) a Silo account's primary profile belongs
    to, by email, else username; None for other profiles and without a single match."""
    try:
        profiles = (await silo.get_json(session, "profiles")).get("items") or []
        primary = any(str(p.get("id")) == session.profile_id and p.get("is_primary") for p in profiles)
    except Exception:
        primary = False
    if not primary:
        return None
    people = await _plex_people()
    email = (session.email or "").strip().lower()
    by_email = [p for p in people if email and (p.get("email") or "").strip().lower() == email]
    name = (session.username or "").strip().lower()
    by_name = [p for p in people if name and name in {(p.get("username") or "").lower(),
                                                      (p.get("title") or "").lower()}]
    match = by_email if len(by_email) == 1 else (by_name if len(by_name) == 1 else [])
    return match[0] if match else None


async def require_plex_account(request: Request) -> str:
    """Dependency: resolve the caller's Plex account id from their token. The
    returned id is authoritative — endpoints MUST key per-user data on it and
    never on a client-supplied id (this is what closes the IDOR)."""
    token = _extract_plex_token(request)
    if silo.is_gateway_token(token):
        auth_provider.require_silo_allowed()
        session = await silo.session_for(token)
        if session is None:
            raise HTTPException(401, "Sign in to Silo again")
        return await linked_plex_account(session) or session.identity
    if token:
        auth_provider.require_plex_allowed()
    account_id = await plex_account_id(token) if token else None
    if not account_id:
        raise HTTPException(401, "A valid Plex account token is required")
    return account_id


async def require_admin_or_plex_user(request: Request) -> None:
    """Dependency: allow either an authenticated admin session or a Plex user.

    The plugin proxy is reached two ways: the iOS app calls functional endpoints
    carrying a Plex token, while the admin web UI reads/writes plugin config
    (e.g. ``plugin/settings``) carrying only its admin session cookie. The admin
    is strictly more privileged, so accept it without demanding a Plex token —
    otherwise admin config calls 401 and the UI mistakes it for an expired login.
    """
    # Imported lazily to keep auth.py free of a client_auth dependency.
    from .auth import check_admin_csrf, has_admin_session
    if await has_admin_session(request):
        check_admin_csrf(request)  # admin via cookie → CSRF-protect unsafe methods
        return
    await require_plex_user(request)
