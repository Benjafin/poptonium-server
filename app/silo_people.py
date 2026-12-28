"""Photos of cast and crew from Silo, as addresses the apps can load as they are.

Plex names people photos by full public URLs, so the apps fetch them with a plain GET:
no server prefix, no token. Silo gives a signed path that expires. The mapping
(``silo_map.person_ref``) therefore writes ``/people/{person}/{rev}``, which can be
stored, and every answer turns that into

    {address the caller used}/silo/people/{person}/{rev}/{viewer}.{signature}

The signature (a per-install secret) makes the address unguessable and lets it fetch that
one person's photo and nothing else; ``viewer`` is a keyed digest of the Silo profile it
was made for. When Silo's own link has run out, the person is read again with a session
of that same profile, so the address keeps working while the profile is signed in.
"""

import hashlib
import hmac
import re
import secrets
import time
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Response

from . import auth_provider, silo
from . import silo_map as sm
from .config import log
from .db import get_db
from .http_client import http_client

router = APIRouter(prefix="/silo")

_META_KEY = "silo_people_secret"
_secret: dict[str, bytes] = {}
_HOST = re.compile(r"[A-Za-z0-9.\-_]+(:\d{1,5})?|\[[0-9A-Fa-f:.]+\](:\d{1,5})?")
_TAGS = ("Role", "Director", "Writer", "Directory")
# A gateway people address, with or without the server in front (for the image transcoder).
PHOTO_URL = re.compile(r"(?:https?://[^/?#]+)?(?:/[^/?#]+)?/silo/people/([^/?#]+)/([^/?#]+)/([^/?#]+)$")


async def _key() -> bytes:
    if "key" not in _secret:
        db = await get_db()
        try:
            await db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                             (_META_KEY, secrets.token_hex(32)))
            await db.commit()
            row = await (await db.execute("SELECT value FROM meta WHERE key = ?", (_META_KEY,))).fetchone()
        finally:
            await db.close()
        _secret["key"] = bytes.fromhex(row["value"])
    return _secret["key"]


def _mac(key: bytes, text: str, size: int) -> str:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()[:size]


def _viewer(key: bytes, identity: str) -> str:
    return _mac(key, f"viewer:{identity}", 16)


def _sig(key: bytes, person: str, rev: str, viewer: str) -> str:
    return _mac(key, f"photo:{person}/{rev}/{viewer}", 32)


def base_url(request: Request) -> str:
    """The address the caller used for this service, up to where /silo starts: the
    proxy's forwarded host and scheme when there is one, and the /poptonium prefix."""
    def first(name: str) -> str:
        return (request.headers.get(name) or "").split(",")[0].strip()
    host = first("x-forwarded-host")
    if not _HOST.fullmatch(host):
        host = request.url.netloc
    proto = first("x-forwarded-proto").lower()
    if proto not in ("http", "https"):
        proto = request.url.scheme
    prefix = "/poptonium" if request.url.path.startswith("/poptonium/") else ""
    return f"{proto}://{host}{prefix}"


async def with_photos(data, s: silo.SiloSession, root: str):
    """A copy of Plex-shaped ``data`` with every people photo as a full address under
    ``root`` (``.../silo/people``)."""
    key = await _key()
    viewer = _viewer(key, s.identity)

    def tag(t):
        thumb = t.get("thumb") if isinstance(t, dict) else None
        if not isinstance(thumb, str) or not thumb.startswith("/people/"):
            return t
        _, _, person, rev = thumb.split("/")
        return dict(t, thumb=f"{root}/{person}/{rev}/{viewer}.{_sig(key, person, rev, viewer)}")

    def walk(node):
        if isinstance(node, list):
            return [walk(x) for x in node]
        if not isinstance(node, dict):
            return node
        out = dict(node)
        for k in _TAGS:
            if isinstance(node.get(k), list):
                out[k] = [tag(t) for t in node[k]]
        for k in ("MediaContainer", "Metadata", "Hub", "OnDeck"):
            if k in node:
                out[k] = walk(node[k])
        return out
    return walk(data)


async def for_request(data, s: silo.SiloSession, request: Request):
    return await with_photos(data, s, f"{base_url(request)}/silo/people")


async def _sessions_of(key: bytes, viewer: str):
    """The live sessions of the profile an address was made for, newest first."""
    db = await get_db()
    try:
        await silo.ensure_schema(db)
        rows = await (await db.execute("SELECT token_hash, user_id, profile_id FROM silo_sessions "
                                       "ORDER BY created_at DESC")).fetchall()
    finally:
        await db.close()
    for row in rows:
        if hmac.compare_digest(_viewer(key, f"silo:{row['user_id']}:{row['profile_id']}"), viewer):
            s = await silo.session_by_hash(row["token_hash"])
            if s:
                yield s


async def _renewed(key: bytes, person: str, viewer: str) -> Optional[str]:
    """A fresh signed Silo path for a person's photo, or None when there is none."""
    async for s in _sessions_of(key, viewer):
        try:
            data = await silo.get_json(s, f"catalog/people/{quote(person, safe='')}")
        except HTTPException as e:
            log.info("Silo person %s: %s", person, e.status_code)
            if e.status_code == 401:
                continue  # this session ended; the profile may have another
            if e.status_code >= 500:
                raise HTTPException(502, "Photo unavailable")
            return None
        url = data.get("photo_url") or ""
        sm.person_ref(url, person)  # remember it for the next request
        return url if url.startswith(sm.ART_PREFIX) else None
    return None


async def _fetch(url: str):
    try:
        r = await http_client().get(silo.api_url(url), timeout=20)
    except Exception as e:
        log.warning("Silo people photo failed: %s", e)
        raise HTTPException(502, "Photo unavailable")
    if r.status_code >= 500:
        raise HTTPException(502, "Photo unavailable")
    ok = r.status_code == 200 and r.headers.get("content-type", "").startswith("image/")
    return r if ok else None


async def serve(person: str, rev: str, ref: str) -> Response:
    """One person's photo for a signed address. No token: the signature decides."""
    if not silo.configured():
        raise HTTPException(404, "Not found")
    key = await _key()
    viewer, _, sig = ref.partition(".")
    if not hmac.compare_digest(sig.encode("utf-8"), _sig(key, person, rev, viewer).encode("utf-8")):
        raise HTTPException(404, "Not found")
    seen = [u for u, exp in sm.art_seen.get((f"person:{person}", "photo_url"), {}).values()
            if exp > time.time() + 60]
    r = await _fetch(seen[0]) if seen else None
    if r is None:
        url = await _renewed(key, person, viewer)
        r = await _fetch(url) if url else None
    if r is None:
        raise HTTPException(404, "Photo unavailable")
    return Response(content=r.content, headers={"Content-Type": r.headers["content-type"],
                                                "Cache-Control": "public, max-age=2592000, immutable"})


@router.get("/people/{person}/{rev}/{ref}")
async def photo(person: str, rev: str, ref: str):
    auth_provider.require_silo_allowed()
    return await serve(person, rev, ref)
