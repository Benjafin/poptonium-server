"""The Silo gateway: the Plex Media Server subset the apps use, answered from Silo.

Mounted at ``/silo``. The apps point their Plex server URL here and send their
gateway token (see ``silo``) as ``X-Plex-Token``; responses are Plex-shaped
JSON built by ``silo_map``. Playback lives in ``silo_playback``.

Plex endpoints with no Silo equivalent (poster upload, online subtitle search,
collection edits) answer 501 so the apps can tell "not here" from a failure.
"""

import asyncio
import json
import random
import re
import time
from typing import Optional
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from . import auth_provider, silo
from . import silo_map as sm
from .config import log
from .db import get_db
from .http_client import http_client
from .plex_proxy import LIST_FIELDS, _enrich_media_container, _trim_listing

router = APIRouter(prefix="/silo")

_PAGE = 200
# Ask Silo for artwork large enough for the clients' biggest card and hero sizes.
IMG = {"poster_width": 500, "backdrop_width": 1280, "logo_width": 500, "still_width": 640}
_LIST_TTL = 30
_list_cache: dict[tuple, tuple[float, list]] = {}

# Stream choices made through PUT /library/parts/{id}, per profile and file, kept in
# SQLite (silo_picks) so they survive a restart: applied to the next playback start
# and reflected as `selected` in metadata. Unused ones expire after PICK_TTL.
PICK_TTL = 180 * 86400


async def save_folds() -> None:
    """Persist stream ids folded while mapping (see silo_map.stream_id)."""
    if not sm.pending_folds:
        return
    rows = [(n, f, k, o) for n, (f, k, o) in sm.pending_folds.items()]
    sm.pending_folds.clear()
    db = await get_db()
    try:
        await _ensure_folds(db)
        await db.executemany("INSERT OR IGNORE INTO silo_stream_ids (id, file_id, kind, ordinal) "
                             "VALUES (?, ?, ?, ?)", rows)
        await db.commit()
    finally:
        await db.close()


async def _ensure_folds(db) -> None:
    await db.execute("CREATE TABLE IF NOT EXISTS silo_stream_ids (id INTEGER PRIMARY KEY, "
                     "file_id TEXT NOT NULL, kind TEXT NOT NULL, ordinal INTEGER NOT NULL)")


async def decode_stream(sid) -> Optional[tuple[str, str, int]]:
    """silo_map.decode_stream_id, falling back to persisted folded ids."""
    got = sm.decode_stream_id(sid)
    if got is not None:
        return got
    try:
        n = int(sid)
    except (TypeError, ValueError):
        return None
    if n < sm._FOLD_BASE:
        return None
    db = await get_db()
    try:
        await _ensure_folds(db)
        cur = await db.execute("SELECT file_id, kind, ordinal FROM silo_stream_ids WHERE id = ?", (n,))
        row = await cur.fetchone()
    finally:
        await db.close()
    if not row:
        return None
    sm.folded[n] = (row["file_id"], row["kind"], row["ordinal"])
    return sm.folded[n]


# File id -> rating key, learned whenever metadata names a file, so a direct-play
# or subtitle request (which names only the file) can find its item.
file_items: dict[str, str] = {}


def remember_files(metas: list) -> None:
    if len(file_items) > 50000:
        file_items.clear()
    for m in metas:
        for media in m.get("Media") or []:
            if media.get("id") is not None:
                file_items[str(media["id"])] = m.get("ratingKey")


async def ensure_state(db) -> None:
    """Small tables for gateway state that must survive a restart."""
    await db.execute("CREATE TABLE IF NOT EXISTS silo_picks (identity TEXT NOT NULL, file_id TEXT NOT NULL, "
                     "audio INTEGER, subtitle INTEGER, updated_at REAL NOT NULL, PRIMARY KEY (identity, file_id))")
    await db.execute("CREATE TABLE IF NOT EXISTS silo_play_queues (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                     "identity TEXT NOT NULL, uri TEXT, items TEXT NOT NULL, created_at REAL NOT NULL)")


def _pick_row(row) -> dict:
    out = {}
    if row["audio"] is not None:
        out["audio"] = row["audio"]
    if row["subtitle"] is not None:
        out["subtitle"] = row["subtitle"]
    return out


async def picks_for(s: silo.SiloSession) -> dict:
    """{file_id: (audio ordinal|None, subtitle ordinal|-1 off|-2 no choice)} for a profile."""
    db = await get_db()
    try:
        await ensure_state(db)
        cur = await db.execute("SELECT * FROM silo_picks WHERE identity = ?", (s.identity,))
        rows = await cur.fetchall()
    finally:
        await db.close()
    return {r["file_id"]: (r["audio"], r["subtitle"] if r["subtitle"] is not None else -2) for r in rows}


async def pick(s: silo.SiloSession, file_id) -> dict:
    db = await get_db()
    try:
        await ensure_state(db)
        cur = await db.execute("SELECT * FROM silo_picks WHERE identity = ? AND file_id = ?",
                               (s.identity, str(file_id)))
        row = await cur.fetchone()
    finally:
        await db.close()
    return _pick_row(row) if row else {}


async def set_pick(s: silo.SiloSession, file_id, p: dict) -> None:
    now = time.time()
    db = await get_db()
    try:
        await ensure_state(db)
        await db.execute("INSERT OR REPLACE INTO silo_picks (identity, file_id, audio, subtitle, updated_at) "
                         "VALUES (?, ?, ?, ?, ?)", (s.identity, str(file_id), p.get("audio"), p.get("subtitle"), now))
        await db.execute("DELETE FROM silo_picks WHERE updated_at < ?", (now - PICK_TTL,))
        await db.commit()
    finally:
        await db.close()


def json_out(data, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status)


def _not_here(what: str):
    raise HTTPException(501, f"{what} is not available on Silo")


async def _paged(s: silo.SiloSession, path: str, params: dict, cap: int = 5000) -> list:
    """Every item of a cursor-paged Silo listing (up to `cap`)."""
    items: list = []
    params = {**IMG, **params}
    p = dict(params, limit=_PAGE)
    while True:
        data = await silo.get_json(s, path, p)
        items.extend(data.get("items") or [])
        nxt = (data.get("page") or {}).get("next_cursor")
        if not nxt or not (data.get("page") or {}).get("has_more", True) or len(items) >= cap:
            return items[:cap]
        p = dict(params, limit=_PAGE, cursor=nxt)


async def libraries(s: silo.SiloSession) -> list[dict]:
    data = await silo.get_json(s, "user/libraries")
    return [lib for lib in data.get("items") or [] if lib.get("type") in ("movies", "series")]


def _container_window(request: Request) -> tuple[int, Optional[int]]:
    def num(name):
        v = request.headers.get(name) or request.query_params.get(name)
        try:
            return int(v) if v is not None else None
        except ValueError:
            return None
    return num("X-Plex-Container-Start") or 0, num("X-Plex-Container-Size")


async def _listing(request: Request, metas: list, enrich: bool = True, trim: bool = True,
                   **extra) -> Response:
    start, size = _container_window(request)
    total = len(metas)
    window = metas[start:start + size] if size is not None else metas[start:]
    data = sm.container(window, totalSize=total, offset=start, **extra)
    if enrich:
        try:
            await _enrich_media_container(data)
        except Exception as e:
            log.warning("Silo listing enrichment failed: %s", e)
    if trim:
        _trim_listing(data)
    return json_out(data)


# ---------- Identity and sections ----------

@router.get("/identity")
async def identity():
    if not silo.configured():
        raise HTTPException(404, "Silo is not configured")
    info = await silo.server_info()
    return {"MediaContainer": {"size": 0, "claimed": True, "machineIdentifier": info.get("server_id"),
                               "version": "silo"}}


@router.get("/")
async def root(request: Request):
    await silo.require_session(request)
    info = await silo.server_info()
    return {"MediaContainer": {"size": 0, "machineIdentifier": info.get("server_id"),
                               "friendlyName": info.get("server_name"), "version": "silo",
                               "transcoderVideo": True, "transcoderAudio": True}}


@router.get("/library/sections")
async def sections(request: Request):
    s = await silo.require_session(request)
    dirs = [{
        "key": str(lib["id"]), "title": lib.get("name") or "",
        "type": "movie" if lib["type"] == "movies" else "show",
        "agent": "silo", "scanner": "silo", "language": "en",
        "uuid": f"silo-{lib['id']}",
    } for lib in await libraries(s)]
    return {"MediaContainer": {"size": len(dirs), "Directory": dirs}}


# Plex sort field -> key on the mapped Metadata.
_SORT_KEYS = {
    "addedAt": "addedAt", "titleSort": "title", "title": "title", "year": "year",
    "originallyAvailableAt": "originallyAvailableAt", "rating": "audienceRating",
    "audienceRating": "audienceRating", "lastViewedAt": "lastViewedAt",
    "duration": "duration", "viewCount": "viewCount", "mdblistRating": "mdblistRating",
}

_FILTER_RE = re.compile(r"^([A-Za-z.]+?)([<>!=]*)$")


def _sort(metas: list, sort: Optional[str]) -> list:
    if not sort:
        return metas
    field, _, direction = sort.partition(":")
    if field == "random":
        out = list(metas)
        random.shuffle(out)
        return out
    key = _SORT_KEYS.get(field, field)
    desc = direction == "desc"
    present = [m for m in metas if m.get(key) is not None]
    missing = [m for m in metas if m.get(key) is None]
    if key == "title":
        present.sort(key=lambda m: re.sub(r"^(the|a|an)\s+", "", str(m["title"]).lower()), reverse=desc)
    else:
        present.sort(key=lambda m: m[key], reverse=desc)
    return present + missing


def _relative_time(v: str) -> Optional[float]:
    """Plex relative dates ("-30d", "-2w") as an epoch; plain numbers pass through."""
    m = re.fullmatch(r"-?(\d+)([smhdwy])", v)
    if m:
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}[m.group(2)]
        return time.time() - int(m.group(1)) * mult
    try:
        return float(v)
    except ValueError:
        return None


def _apply_filters(metas: list, query: list[tuple[str, str]]) -> list:
    """Plex-style field filters (``year>=2000``, ``addedAt>>=-30d``, ``unwatched=1``),
    applied to mapped Metadata. Unknown keys are ignored."""
    fields = {"year": "year", "addedAt": "addedAt", "originallyAvailableAt": "originallyAvailableAt",
              "rating": "audienceRating", "audienceRating": "audienceRating",
              "contentRating": "contentRating", "duration": "duration", "viewCount": "viewCount",
              "lastViewedAt": "lastViewedAt"}
    out = metas
    for raw_key, val in query:
        if raw_key == "unwatched" and val in ("1", "true"):
            out = [m for m in out if not m.get("viewCount") and
                   (m.get("type") != "show" or (m.get("viewedLeafCount") or 0) < (m.get("leafCount") or 1))]
            continue
        mt = _FILTER_RE.match(raw_key)
        if not mt:
            continue
        name, op = mt.group(1), mt.group(2)
        if op and val.startswith("="):
            # "year>=2000" in a query string parses as key "year>", value "=2000".
            op, val = op + "=", val[1:]
        key = fields.get(name)
        if not key:
            continue
        if op in ("", "="):
            wanted = set(val.split(","))
            out = [m for m in out if str(m.get(key)) in wanted]
            continue
        num = _relative_time(val) if key in ("addedAt", "lastViewedAt") else _num(val)
        if num is None:
            continue
        cmp = {">>=": lambda a: a >= num, ">=": lambda a: a >= num, ">>": lambda a: a > num,
               ">": lambda a: a > num, "<<=": lambda a: a <= num, "<=": lambda a: a <= num,
               "<<": lambda a: a < num, "<": lambda a: a < num,
               "!=": lambda a: a != num}.get(op)
        if cmp:
            out = [m for m in out if _num(m.get(key)) is not None and cmp(_num(m.get(key)))]
    return out


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        if isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            return float(v.replace("-", ""))
        return None


async def section_items(s: silo.SiloSession, library_id: str, plex_type: Optional[str] = None,
                        genre: Optional[str] = None, person: Optional[str] = None) -> list:
    """Every item of a library (or of every library for id "0") as Plex Metadata, cached briefly."""
    key = (s.identity, library_id, plex_type, genre, person)
    hit = _list_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    libs = await libraries(s)
    targets = libs if library_id in ("0", "all") else [lib for lib in libs if str(lib["id"]) == library_id]
    if not targets:
        raise HTTPException(404, "No such library")
    metas: list = []
    for lib in targets:
        stype = {"1": "movie", "2": "series", "3": "season", "4": "episode"}.get(plex_type or "")
        if not stype:
            stype = "movie" if lib["type"] == "movies" else "series"
        if stype == "movie" and lib["type"] != "movies":
            continue
        if stype in ("series", "episode", "season") and lib["type"] != "series":
            continue
        params: dict = {"library_id": lib["id"], "type": stype, "skip_total": "true"}
        if genre:
            params["genre"] = genre
        if person:
            params = {"source": "person", "person_id": person, "library_id": lib["id"]}
        items = await _paged(s, "catalog", params)
        metas.extend(sm.metadata(i, library_id=str(lib["id"])) for i in items)
    if len(_list_cache) > 256:
        _list_cache.clear()
    _list_cache[key] = (time.time() + _LIST_TTL, metas)
    return metas


_ALL_SKIP = {"type", "sort", "genre", "actor", "director", "includeGuids"}


def _filtered(metas: list, query: list[tuple[str, str]]) -> list:
    metas = _apply_filters(metas, [(k, v) for k, v in query
                                   if k not in _ALL_SKIP and not k.startswith("X-Plex")])
    return _sort(metas, dict(query).get("sort"))


# Plex sort -> Silo catalog sort.
_SILO_SORT = {"addedAt:desc": "-added_at", "addedAt": "added_at", "addedAt:asc": "added_at",
              "titleSort": "title", "titleSort:asc": "title", "titleSort:desc": "-title",
              "year:desc": "-year", "year": "year", "year:asc": "year",
              "originallyAvailableAt:desc": "-release_date", "originallyAvailableAt": "release_date",
              # Silo has no single "rating" sort; TMDB's is the one every title carries.
              "audienceRating:desc": "-rating_tmdb", "rating:desc": "-rating_tmdb",
              "rating": "-rating_tmdb"}

# Section filters from section_resolve name tags by title, joined with TAG_SEP.
TAG_SEP = "|"
# Silo's TV genres are TMDB's combined ones; a picked genre also matches those.
_GENRE_ALIASES = {"science fiction": ["Sci-Fi & Fantasy"], "fantasy": ["Sci-Fi & Fantasy"],
                  "action": ["Action & Adventure"], "adventure": ["Action & Adventure"],
                  "war": ["War & Politics"], "politics": ["War & Politics"],
                  "children": ["Kids"], "kids": ["Children"]}
# Plex country names -> the ISO codes Silo stores.
COUNTRY_CODES = {
    "netherlands": "NL", "belgium": "BE", "germany": "DE", "france": "FR", "united kingdom": "GB",
    "uk": "GB", "united states": "US", "united states of america": "US", "usa": "US", "canada": "CA",
    "ireland": "IE", "italy": "IT", "spain": "ES", "portugal": "PT", "denmark": "DK", "sweden": "SE",
    "norway": "NO", "finland": "FI", "iceland": "IS", "poland": "PL", "austria": "AT",
    "switzerland": "CH", "czech republic": "CZ", "czechia": "CZ", "hungary": "HU", "greece": "GR",
    "turkey": "TR", "russia": "RU", "ukraine": "UA", "japan": "JP", "south korea": "KR",
    "korea": "KR", "china": "CN", "hong kong": "HK", "taiwan": "TW", "india": "IN",
    "australia": "AU", "new zealand": "NZ", "mexico": "MX", "brazil": "BR", "argentina": "AR",
    "chile": "CL", "colombia": "CO", "south africa": "ZA", "israel": "IL", "iran": "IR",
    "egypt": "EG", "thailand": "TH", "indonesia": "ID", "philippines": "PH", "luxembourg": "LU",
    "romania": "RO", "bulgaria": "BG", "croatia": "HR", "serbia": "RS", "slovenia": "SI",
    "slovakia": "SK", "estonia": "EE", "latvia": "LV", "lithuania": "LT",
}


def rule_groups(keys: dict) -> list:
    """Silo catalog rule groups for section filters: OR within a dimension, AND
    across dimensions (genre, director, actor, country), by name."""
    groups = []
    for field in ("genre", "director", "actor", "country"):
        raw = keys.get(field)
        if not raw:
            continue
        values: list[str] = []
        for name in (v.strip() for v in raw.split(TAG_SEP)):
            if not name:
                continue
            if field == "country":
                name = COUNTRY_CODES.get(name.lower(), name if len(name) == 2 else name)
            values.append(name)
            if field == "genre":
                values.extend(_GENRE_ALIASES.get(name.lower(), []))
        uniq = list(dict.fromkeys(values))
        if uniq:
            groups.append({"match": "any", "rules": [{"field": field, "op": "is", "value": v} for v in uniq]})
    # A show "released in the last N days" means a recent episode aired (Plex clause
    # episode.originallyAvailableAt>=date): Silo's last_air_date says the same.
    since = keys.get("episode.originallyAvailableAt>") or keys.get("episode.originallyAvailableAt>=")
    if since:
        day = since.lstrip("=")
        groups.append({"match": "all", "rules": [{"field": "last_air_date", "op": "gt", "value": day}]})
    return groups


async def section_query(s: silo.SiloSession, library_id: str, plex_type: Optional[str],
                        groups: list, silo_sort: Optional[str], n: int) -> list:
    """Up to `n` items of a library matching rule `groups`, in Silo's sort order."""
    libs = {str(lib["id"]): lib for lib in await libraries(s)}
    lib = libs.get(library_id)
    if lib is None:
        return []
    stype = {"1": "movie", "2": "series", "4": "episode"}.get(plex_type or "") or (
        "movie" if lib["type"] == "movies" else "series")
    if (stype == "movie") != (lib["type"] == "movies"):
        return []
    key = (s.identity, library_id, plex_type, json.dumps(groups, sort_keys=True), silo_sort, n)
    hit = _list_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    params = {"library_id": library_id, "type": stype, "skip_total": "true"}
    if groups:
        params["groups"] = json.dumps(groups)
    if silo_sort:
        params["sort"] = silo_sort
    items = await _paged(s, "catalog", params, cap=n)
    metas = [sm.metadata(i, library_id=library_id) for i in items]
    _list_cache[key] = (time.time() + _LIST_TTL, metas)
    return metas


def _title_key(t: str) -> str:
    return re.sub(r"\s+", " ", (t or "").replace("\u2019", "'").replace("\u2018", "'")).strip().lower()


async def collection_by_title(s: silo.SiloSession, title: str) -> list:
    """Items of the Silo server collection named like a Plex collection (Silo can
    import Plex collections; ids differ, titles match)."""
    data = await silo.get_json(s, "collections/server")
    want = _title_key(title)
    for lib in data.get("libraries") or []:
        for c in lib.get("collections") or []:
            if _title_key(c.get("title")) == want:
                items = await _paged(s, "catalog", {"source": "library_collection", "collection_id": c["id"]})
                return [sm.metadata(i) for i in items]
    return []


async def live_sessions(s: silo.SiloSession) -> list:
    """Silo's live playback sessions the profile may see (every account for an admin,
    the household for its manager) as Plex /status/sessions Metadata."""
    rows: list = []
    for path in ("admin/sessions", "profiles/household/sessions"):
        try:
            rows = (await silo.get_json(s, path, {"limit": 50} if path.startswith("admin") else None)).get("items") or []
            break
        except HTTPException as e:
            if e.status_code not in (403, 404, 422):
                raise
    out = []
    for r in rows:
        try:
            m = await item_metadata(s, str(r.get("media_item_id")))
        except HTTPException:
            continue
        m["viewOffset"] = int(float(r.get("position_seconds") or 0) * 1000)
        if r.get("file_duration"):
            m["duration"] = int(float(r["file_duration"]) * 1000)
        m["User"] = {"title": r.get("profile_name") or r.get("username")}
        m["Player"] = {"title": r.get("client_label") or r.get("client_name") or r.get("device_platform"),
                       "state": "paused" if r.get("is_paused") else "playing"}
        out.append(m)
    return out


async def watch_history(s: silo.SiloSession, n: int, plex_type: Optional[str]) -> list:
    """Recently watched as Plex history Metadata (newest first): real plays only. An
    admin sees the plays finished on Silo by everyone; the profile's own history
    (imported plays included, manual watched marks left out) is merged in.
    ``accountID`` is the Silo profile id (see ``accounts``)."""
    entries: list[tuple[str, str, str]] = []  # (watched_at, media_item_id, profile_id)
    admin = False
    try:
        data = await silo.get_json(s, "admin/playback-history", {"completed": "true", "limit": min(n, 200)})
        admin = True
        entries += [(r.get("ended_at") or "", str(r.get("media_item_id")), str(r.get("profile_id")))
                    for r in data.get("items") or [] if watched_enough(r)]
        _profile_names.update({str(r.get("profile_id")): r.get("profile_name") or r.get("username")
                               for r in data.get("items") or []})
    except HTTPException as e:
        if e.status_code not in (403, 404, 422):
            raise
    # The profile's own history, imported plays included. Silo pages it in short
    # windows, so read on until there are enough. Like Plex's history, only real
    # plays count: "mark as watched" entries (source "manual") are not views.
    _profile_names[s.profile_id] = s.profile_name
    params: dict = {"limit": 60}
    kept = 0
    for _ in range(HISTORY_PAGES):
        own = await silo.get_json(s, "history", params)
        for card in own.get("items") or []:
            w = card.get("watch") or {}
            if w.get("source") == "manual" or not w.get("completed", True):
                continue
            if admin and w.get("source") == "playback" and not await _own_play_counts(
                    s, str(w.get("media_item_id") or card.get("content_id")), w.get("watched_at")):
                continue
            entries.append((w.get("watched_at") or "", str(w.get("media_item_id") or card.get("content_id")),
                            s.profile_id))
            kept += 1
        cursor = (own.get("page") or {}).get("next_cursor")
        if kept >= n or not cursor or not (own.get("page") or {}).get("has_more", True):
            break
        params = {"limit": 60, "cursor": cursor}
    entries.sort(key=lambda e: e[0], reverse=True)
    seen, out = set(), []
    for watched_at, rk, profile in entries:
        if (rk, profile) in seen:
            continue
        seen.add((rk, profile))
        try:
            m = await item_metadata(s, rk)
        except HTTPException:
            continue
        if plex_type == "1" and m.get("type") != "movie" or plex_type == "4" and m.get("type") != "episode":
            continue
        m["accountID"] = profile
        m["viewedAt"] = sm.epoch(watched_at)
        out.append(m)
        if len(out) >= n:
            break
    return out


_profile_names: dict[str, str] = {}
HISTORY_PAGES = 12


def watched_enough(play: dict) -> bool:
    """A Silo play counts as watched only when at least half the runtime actually
    played. A play that seeked to the end (a quick test) reaches "completed" with a
    few seconds played; Plex would not list that as a view either."""
    played, duration = play.get("played_seconds"), play.get("duration_seconds")
    if played is None or not duration:
        return True
    return float(played) >= 0.5 * float(duration)


async def _own_play_counts(s: silo.SiloSession, media_item_id: str, watched_at: Optional[str]) -> bool:
    """For a Silo play in the profile's own history (which carries no played time),
    the admin record of that play decides (watched_enough). Unknown counts."""
    try:
        data = await silo.get_json(s, "admin/playback-history", {
            "completed": "true", "media_item_id": media_item_id, "profile_id": s.profile_id, "limit": 20})
    except HTTPException:
        return True
    when = sm.epoch(watched_at)
    best = None
    for r in data.get("items") or []:
        ended = sm.epoch(r.get("ended_at"))
        if when and ended and abs(ended - when) <= 300 and (best is None or abs(ended - when) < best[0]):
            best = (abs(ended - when), r)
    return watched_enough(best[1]) if best else True


async def accounts(s: silo.SiloSession) -> list:
    """Silo profiles seen in history, as Plex /accounts entries."""
    return [{"id": pid, "name": name} for pid, name in _profile_names.items() if name]


@router.get("/library/sections/{key}/all")
async def section_all(key: str, request: Request):
    s = await silo.require_session(request)
    q = request.query_params
    metas = await section_items(s, key, q.get("type"), genre=q.get("genre") or None,
                                person=q.get("actor") or q.get("director") or None)
    metas = _filtered(metas, list(q.multi_items()))
    resp = await _listing(request, metas, librarySectionID=key)
    if q.get("sort", "").startswith("mdblistRating"):
        # The rating is injected during enrichment, so sort again afterwards.
        import json as _json
        data = _json.loads(resp.body)
        data["MediaContainer"]["Metadata"] = _sort(data["MediaContainer"]["Metadata"], q.get("sort"))
        return json_out(data)
    return resp


async def map_library(s: silo.SiloSession, key: str) -> Optional[str]:
    """A library key from a section config (written against Plex) as a Silo
    library id: kept when Silo has that id with the same media type, otherwise
    the first Silo library of the Plex library's type."""
    from .plex import plex_configured, plex_get
    libs = await libraries(s)
    ids = {str(lib["id"]): lib for lib in libs}
    want = None
    if plex_configured():
        data = await plex_get("/library/sections", cache_ttl=300)
        for d in (data or {}).get("MediaContainer", {}).get("Directory", []):
            if str(d.get("key")) == key:
                want = {"movie": "movies", "show": "series"}.get(d.get("type"))
    if key in ids and (want is None or ids[key]["type"] == want):
        return key
    for lib in libs:
        if want and lib["type"] == want:
            return str(lib["id"])
    return None


_EMPTY = {"MediaContainer": {"size": 0, "Metadata": []}}


async def plex_get_as(s: silo.SiloSession, path: str, params: Optional[dict] = None) -> dict:
    """What ``plex.plex_get`` would answer for `path`, answered from Silo for this
    session, so Plex-written backend features (section resolution) work for Silo
    callers. Plex-only data (sessions, history, accounts) comes back empty."""
    parts = urlsplit(path)
    query = parse_qsl(parts.query, keep_blank_values=True) + [(k, str(v)) for k, v in (params or {}).items()]
    p = parts.path.rstrip("/")
    try:
        if p == "/library/sections":
            dirs = [{"key": str(lib["id"]), "title": lib.get("name") or "",
                     "type": "movie" if lib["type"] == "movies" else "show"} for lib in await libraries(s)]
            return {"MediaContainer": {"size": len(dirs), "Directory": dirs}}
        m = re.fullmatch(r"/library/sections/([^/]+)/all", p)
        if m:
            keys = dict(query)
            lib = await map_library(s, m.group(1))
            if lib is None:
                return _EMPTY
            start = int(keys.get("X-Plex-Container-Start") or 0)
            size = keys.get("X-Plex-Container-Size")
            filters = [k for k, _ in query if k not in _ALL_SKIP and k != "country"
                       and not k.startswith(("X-Plex", "episode."))]
            silo_sort = _SILO_SORT.get(keys.get("sort") or "")
            groups = rule_groups(keys)
            if groups or (size and not filters and silo_sort):
                # Let Silo filter by tag and sort, and cut to what is wanted.
                want = start + int(size) if size and not filters else 2000
                metas = await section_query(s, lib, keys.get("type"), groups, silo_sort, want)
                if filters:
                    metas = _filtered(metas, query)
                window = metas[start:start + int(size)] if size else metas[start:]
                return sm.container(window, totalSize=len(metas))
            metas = _filtered(await section_items(s, lib, keys.get("type")), query)
            window = metas[start:start + int(size)] if size else metas[start:]
            return sm.container(window, totalSize=len(metas))
        m = re.fullmatch(r"/library/collections/by-title/([^/]+)/children", p)
        if m:
            return sm.container(await collection_by_title(s, unquote(m.group(1))))
        if p == "/status/sessions":
            return sm.container(await live_sessions(s))
        if p == "/status/sessions/history/all":
            keys = dict(query)
            return sm.container(await watch_history(s, int(keys.get("X-Plex-Container-Size") or 80),
                                                    keys.get("type")))
        if p == "/accounts":
            return {"MediaContainer": {"Account": await accounts(s)}}
        m = re.fullmatch(r"/library/metadata/([^/]+)/children", p)
        if m:
            metas, extra = await children_data(s, unquote(m.group(1)))
            return sm.container(metas, **extra)
        m = re.fullmatch(r"/library/metadata/([^/]+)", p)
        if m:
            return sm.container([await item_metadata(s, unquote(m.group(1)))])
    except HTTPException as e:
        log.info("Silo plex_get_as %s -> %s", path, e.status_code)
        return None
    return _EMPTY


@router.get("/library/sections/{key}/genre")
async def section_genres(key: str, request: Request):
    s = await silo.require_session(request)
    params = {"skip_technical": "true"}
    if key not in ("0", "all"):
        params["library_id"] = key
    data = await silo.get_json(s, "catalog/filters", params)
    dirs = [{"key": g, "title": g, "fastKey": f"/library/sections/{key}/all?genre={quote(g)}"}
            for g in data.get("genres") or []]
    return {"MediaContainer": {"size": len(dirs), "Directory": dirs}}


@router.get("/library/sections/{key}/collections")
async def section_collections(key: str, request: Request):
    s = await silo.require_session(request)
    data = await silo.get_json(s, f"library/{key}/collections")
    metas = [{"ratingKey": f"collection-{c.get('id')}", "key": f"/library/collections/collection-{c.get('id')}/children",
              "type": "collection", "title": c.get("name") or c.get("title") or "",
              "thumb": sm.art_path(c.get("poster_url")), "childCount": c.get("item_count"),
              "librarySectionID": key}
             for c in data.get("items") or []]
    return sm.container([{k: v for k, v in m.items() if v is not None} for m in metas])


async def collection_items(s: silo.SiloSession, rating_key: str) -> list:
    cid = rating_key.removeprefix("collection-")
    for lib in await libraries(s):
        try:
            items = await _paged(s, f"library/{lib['id']}/collections/{cid}/items", {})
        except HTTPException as e:
            if e.status_code == 404:
                continue
            raise
        return [sm.metadata(i, library_id=str(lib["id"])) for i in items]
    raise HTTPException(404, "No such collection")


@router.get("/library/collections/{rating_key}/children")
@router.get("/library/collections/{rating_key}/items")
async def collection_children(rating_key: str, request: Request):
    s = await silo.require_session(request)
    return await _listing(request, await collection_items(s, rating_key))


# ---------- Metadata ----------

async def season_key_for(s: silo.SiloSession, series_id: str, number) -> Optional[str]:
    try:
        data = await silo.get_json(s, f"catalog/series/{series_id}/seasons")
    except HTTPException:
        return None
    for season in data.get("items") or []:
        if season.get("season_number") == number:
            return str(season.get("content_id"))
    return None


async def item_metadata(s: silo.SiloSession, rating_key: str, on_deck: bool = False) -> dict:
    """One item as full Plex Metadata (Media/Part/Stream included)."""
    item = await silo.get_json(s, f"catalog/items/{quote(rating_key, safe='')}")
    season_key = None
    if item.get("type") == "episode" and item.get("series_id"):
        season_key = await season_key_for(s, item["series_id"], item.get("season_number"))
    m = sm.metadata(item, detail=True, season_key=season_key, picks=await picks_for(s))
    remember_files([m])
    if item.get("type") == "series":
        try:
            seasons = (await silo.get_json(s, f"catalog/series/{quote(rating_key, safe='')}/seasons")).get("items") or []
            m["childCount"] = len([x for x in seasons if x.get("season_number")])
        except HTTPException:
            pass
        if on_deck and item.get("play_content_id"):
            try:
                nxt = await item_metadata(s, str(item["play_content_id"]))
                m["OnDeck"] = {"Metadata": nxt}
            except HTTPException:
                pass
    return m


@router.get("/library/metadata/{rating_key}")
async def metadata(rating_key: str, request: Request):
    s = await silo.require_session(request)
    if rating_key.startswith("collection-"):
        return sm.container([{"ratingKey": rating_key, "type": "collection", "title": ""}])
    m = await item_metadata(s, unquote(rating_key), on_deck=request.query_params.get("includeOnDeck") == "1")
    data = sm.container([m])
    await _enrich_media_container(data)
    await save_folds()
    return json_out(data)


async def children_data(s: silo.SiloSession, rk: str) -> tuple[list, dict]:
    """(Metadata list, extra MediaContainer fields) for /children of a show,
    season or collection."""
    if rk.startswith("collection-"):
        return await collection_items(s, rk), {}
    item = await silo.get_json(s, f"catalog/items/{quote(rk, safe='')}")
    if item.get("type") == "series":
        data = await silo.get_json(s, f"catalog/series/{quote(rk, safe='')}/seasons", IMG)
        metas = [sm.metadata(dict(x, type="season", series_id=rk, series_title=item.get("title")),
                             series=item) for x in data.get("items") or []]
        return metas, {"key": rk, "parentTitle": item.get("title"), "viewGroup": "season"}
    if item.get("type") == "season":
        series = {"content_id": item.get("series_id"), "title": item.get("series_title")}
        try:
            series = await silo.get_json(s, f"catalog/items/{quote(str(item['series_id']), safe='')}")
        except (HTTPException, KeyError):
            pass
        data = await silo.get_json(s, f"catalog/items/{quote(rk, safe='')}/episodes", IMG)
        metas = [sm.metadata(dict(x, type="episode"), season_key=rk, series=series)
                 for x in data.get("items") or []]
        for m in metas:
            m["parentThumb"] = m.get("parentThumb") or sm.art_ref(item.get("poster_url"), rk, "poster_url")
        metas.sort(key=lambda m: m.get("index") or 0)
        remember_files(metas)
        return metas, {"key": rk, "parentIndex": item.get("season_number"), "viewGroup": "episode"}
    return [], {}


@router.get("/library/metadata/{rating_key}/children")
async def children(rating_key: str, request: Request):
    s = await silo.require_session(request)
    rk = unquote(rating_key)
    metas, extra = await children_data(s, rk)
    plain = not rk.startswith("collection-")
    return await _listing(request, metas, enrich=not plain, trim=not plain, **extra)


@router.get("/library/onDeck")
async def on_deck(request: Request):
    s = await silo.require_session(request)
    data = await silo.get_json(s, "home/sections", {"item_limit": 40, **IMG})
    metas = []
    for sec in data.get("sections") or []:
        if sec.get("section_type") == "continue_watching":
            metas = [sm.metadata(i) for i in sec.get("items") or []]
            break
    return await _listing(request, metas, trim=False)


@router.get("/hubs/search")
async def hubs_search(request: Request):
    s = await silo.require_session(request)
    q = (request.query_params.get("query") or "").strip()
    limit = min(int(request.query_params.get("limit") or 50), 100)
    if not q:
        return {"MediaContainer": {"size": 0, "Hub": []}}
    found, people = await asyncio.gather(
        silo.get_json(s, "catalog", {"q": q, "type": "video", "limit": limit, **IMG}),
        silo.get_json(s, "catalog/people", {"q": q, "limit": 10, "media_scope": "video"}),
    )
    metas = [sm.metadata(i) for i in found.get("items") or []]
    hubs = []
    for t, title in (("movie", "Movies"), ("show", "Shows")):
        group = [m for m in metas if m["type"] == t]
        if group:
            hubs.append({"type": t, "hubIdentifier": t, "title": title, "size": len(group),
                         "Metadata": group})
    actors = [{"id": sm._small_id(p.get("id")), "tag": p.get("name"), "thumb": p.get("photo_url"),
               "key": f"/library/sections/0/all?actor={p.get('id')}", "type": "tag", "tagType": 6}
              for p in people.get("items") or []]
    if actors:
        hubs.append({"type": "actor", "hubIdentifier": "actor", "title": "Actors",
                     "size": len(actors), "Directory": actors})
    data = {"MediaContainer": {"size": len(hubs), "Hub": hubs}}
    await _enrich_media_container(data)
    return json_out(data)


@router.get("/status/sessions")
async def status_sessions(request: Request):
    await silo.require_session(request)
    return {"MediaContainer": {"size": 0, "Metadata": []}}


# ---------- Watched state and stream choices ----------

def _key_param(request: Request) -> str:
    rk = request.query_params.get("key") or request.query_params.get("ratingKey") or ""
    rk = rk.rsplit("/", 1)[-1] if rk.startswith("/library/metadata/") else rk
    if not rk:
        raise HTTPException(400, "key required")
    return unquote(rk)


@router.api_route("/:/scrobble", methods=["GET", "PUT"])
async def scrobble(request: Request):
    s = await silo.require_session(request)
    await silo.call(s, "POST", f"watched/{quote(_key_param(request), safe='')}")
    _list_cache.clear()
    return Response(status_code=200)


@router.api_route("/:/unscrobble", methods=["GET", "PUT"])
async def unscrobble(request: Request):
    s = await silo.require_session(request)
    await silo.call(s, "DELETE", f"watched/{quote(_key_param(request), safe='')}")
    _list_cache.clear()
    return Response(status_code=200)


@router.put("/actions/removeFromContinueWatching")
async def remove_from_continue_watching(request: Request):
    s = await silo.require_session(request)
    await silo.call(s, "DELETE", f"progress/{quote(_key_param(request), safe='')}/position",
                    ok=(200, 204, 404))
    return Response(status_code=200)


@router.put("/library/parts/{part_id}")
async def select_streams(part_id: str, request: Request):
    """Remember the viewer's audio/subtitle choice for a file (Plex keeps it per
    part on the server; we keep it per profile and apply it on the next start)."""
    s = await silo.require_session(request)
    q = request.query_params
    p = dict(await pick(s, part_id))
    if "audioStreamID" in q:
        d = await decode_stream(q["audioStreamID"])
        if d and d[1] == "audio":
            p["audio"] = d[2]
    if "subtitleStreamID" in q:
        d = await decode_stream(q["subtitleStreamID"])
        p["subtitle"] = d[2] if d and d[1] == "subtitle" else -1
    await set_pick(s, part_id, p)
    return Response(status_code=200)


# ---------- Images ----------

_ART_PASS = {"content-type", "cache-control", "etag", "last-modified", "expires"}


async def _proxy_image(url: str, headers: Optional[dict] = None) -> Response:
    try:
        r = await http_client().get(url, headers=headers or {}, timeout=20)
    except Exception as e:
        raise HTTPException(502, f"Image fetch failed: {e}")
    out = {k: v for k, v in r.headers.items() if k.lower() in _ART_PASS}
    out.setdefault("Cache-Control", "public, max-age=86400")
    return Response(content=r.content, status_code=r.status_code, headers=out)


@router.get("/art/{path:path}")
async def art(path: str, request: Request):
    if not silo.configured():
        raise HTTPException(404, "Silo is not configured")
    qs = request.url.query
    return await _proxy_image(silo.api_url(f"artwork/{path}") + (f"?{qs}" if qs else ""))


@router.get("/avatar")
async def avatar(u: str, request: Request):
    if not silo.configured() or not u.startswith("/api/v2/"):
        raise HTTPException(404, "Not found")
    if silo.is_gateway_token(silo.token_from(request)):
        auth_provider.require_silo_allowed()
    s = await silo.session_for(silo.token_from(request))
    return await _proxy_image(silo.api_url(u), s.headers() if s else None)


_IMAGE_HOSTS = ("image.tmdb.org", "artworks.thetvdb.com", "assets.fanart.tv")


# Artwork field -> Silo image slot (and its width parameter).
_ART_SLOT = {"poster_url": "poster", "season_poster_url": "poster", "series_poster_url": "poster",
             "backdrop_url": "backdrop", "series_backdrop_url": "backdrop", "logo_url": "logo",
             "still_url": "still"}
# Detail fields to try when the asked one is missing (an episode's still is its poster there).
_ART_ALT = {"still_url": ("poster_url",)}
_DEFAULT_LADDER = {"poster": [300, 500, 1000], "backdrop": [300, 1920, 2560], "logo": [500, 1280],
                   "still": [300, 640, 1280]}
_ladder_cache: dict = {"expiry": 0.0, "widths": None}
_ART_PATH = re.compile(r"^/library/metadata/([^/?]+)/([a-z_]+)/[^/?]*")


async def art_ladder(s: Optional[silo.SiloSession]) -> dict:
    """Silo's artwork widths per slot (from /images/capabilities), cached."""
    if _ladder_cache["widths"] and _ladder_cache["expiry"] > time.time():
        return _ladder_cache["widths"]
    widths = dict(_DEFAULT_LADDER)
    if s is not None:
        try:
            data = await silo.get_json(s, "images/capabilities")
            for slot, rungs in (data.get("widths") or {}).items():
                vals = sorted({int(v) for v in rungs.values() if isinstance(v, (int, float))})
                if vals:
                    widths[slot] = vals
            _ladder_cache.update(expiry=time.time() + 3600, widths=widths)
        except HTTPException:
            pass
    return widths


async def resolve_art(s: Optional[silo.SiloSession], rk: str, field: str,
                      width: Optional[int] = None) -> Optional[str]:
    """A signed Silo URL for an artwork slot at the ladder width closest to
    `width` (at least it, when Silo has one that big). Reuses URLs seen while
    mapping; asks Silo for the item again for a bigger size or a fresh signature."""
    slot = _ART_SLOT.get(field, "poster")
    rungs = (await art_ladder(s)).get(slot) or _DEFAULT_LADDER["poster"]
    target = None
    if width:
        target = min([r for r in rungs if r >= width] or [max(rungs)])
    now = time.time()
    fresh = {w: u for w, (u, exp) in sm.art_seen.get((rk, field), {}).items() if exp > now + 300}
    if fresh:
        if target is None:
            return fresh[max(fresh)]
        big_enough = [w for w in fresh if w >= target]
        if big_enough and min(big_enough) <= target * 2:
            return fresh[min(big_enough)]
    if s is not None:
        want = target or (rungs[1] if len(rungs) > 1 else rungs[0])
        try:
            item = await silo.get_json(s, f"catalog/items/{quote(rk, safe='')}",
                                       {f"{slot}_width": want, "poster_width": want} if slot == "still"
                                       else {f"{slot}_width": want})
            url = item.get(field) or next((item.get(f) for f in _ART_ALT.get(field, ()) if item.get(f)), None)
            if url:
                sm.art_ref(url, rk, field)
                return url
        except HTTPException as e:
            log.info("Silo artwork %s/%s: %s", rk, field, e.status_code)
    return fresh[max(fresh)] if fresh else None


async def _serve_art(request: Request, rk: str, field: str) -> Response:
    try:
        width = int(float(request.query_params.get("width") or 0)) or None
    except ValueError:
        width = None
    token = silo.token_from(request)
    if silo.is_gateway_token(token):
        auth_provider.require_silo_allowed()
    s = await silo.session_for(token)
    url = await resolve_art(s, unquote(rk), field, width)
    if not url:
        raise HTTPException(404 if s else 401, "Artwork unavailable")
    return await _proxy_image(silo.api_url(url))


@router.get("/library/metadata/{rating_key}/{field}/{rev}")
async def artwork(rating_key: str, field: str, rev: str, request: Request):
    if not silo.configured() or field not in _ART_SLOT:
        raise HTTPException(404, "Not found")
    return await _serve_art(request, rating_key, field)


@router.get("/photo/:/transcode")
async def photo_transcode(request: Request):
    """Plex's image transcoder. Picks the Silo ladder size closest to `width` for
    gateway artwork paths; other targets are proxied as is. No resizing, blur or
    format change."""
    if not silo.configured():
        raise HTTPException(404, "Silo is not configured")
    url = request.query_params.get("url") or ""
    m = _ART_PATH.match(url)
    if m and m.group(2) in _ART_SLOT:
        return await _serve_art(request, m.group(1), m.group(2))
    if url.startswith("/art/"):
        rest = url[len("/art/"):]
        return await _proxy_image(silo.api_url(f"artwork/{rest}"))
    if url.startswith("/api/v2/artwork/"):
        return await _proxy_image(silo.api_url(url))
    host = urlsplit(url).hostname or ""
    if url.startswith("https://") and host in _IMAGE_HOSTS:
        return await _proxy_image(url)
    raise HTTPException(404, "Unknown image")


# ---------- Plex-only features ----------

@router.api_route("/library/metadata/{rating_key}/posters", methods=["GET", "POST"])
@router.put("/library/metadata/{rating_key}/poster")
async def posters(rating_key: str):
    _not_here("Poster selection")


@router.api_route("/library/metadata/{rating_key}/subtitles", methods=["GET", "PUT"])
async def online_subtitles(rating_key: str):
    _not_here("Online subtitle search")


@router.api_route("/library/collections", methods=["POST"])
@router.api_route("/library/collections/{rating_key}/items", methods=["PUT"])
@router.api_route("/library/collections/{rating_key}/items/{item}", methods=["DELETE"])
async def collection_edits(rating_key: str = "", item: str = ""):
    _not_here("Editing collections")


# ---------- plex.tv equivalents ----------

@router.get("/watchlist")
async def watchlist(request: Request):
    s = await silo.require_session(request)
    items = await _paged(s, "catalog", {"source": "watchlist"})
    return await _listing(request, [sm.metadata(i) for i in items], trim=False)


@router.put("/watchlist/{rating_key}")
async def watchlist_add(rating_key: str, request: Request):
    s = await silo.require_session(request)
    await silo.call(s, "PUT", f"watchlist/{quote(unquote(rating_key), safe='')}")
    return {"ok": True}


@router.delete("/watchlist/{rating_key}")
async def watchlist_remove(rating_key: str, request: Request):
    s = await silo.require_session(request)
    await silo.call(s, "DELETE", f"watchlist/{quote(unquote(rating_key), safe='')}", ok=(200, 204, 404))
    return {"ok": True}


# plex.tv autoSelectSubtitle: 0 manually, 1 shown with foreign audio, 2 always.
_MODE_TO_AUTO = {"always": 2, "auto": 1, "forced": 1, "forced_only": 1, "default": 1, "off": 0}
_AUTO_TO_MODE = {0: "off", 1: "auto", 2: "always"}


async def _profile(s: silo.SiloSession) -> dict:
    data = await silo.get_json(s, "profiles")
    for p in data.get("items") or []:
        if str(p.get("id")) == s.profile_id:
            return p
    raise HTTPException(404, "Profile not found")


def _profile_out(p: dict) -> dict:
    lang = sm.lang_fields(p.get("subtitle_language"))
    return {
        "defaultSubtitleLanguage": lang.get("languageCode") or "",
        "autoSelectSubtitle": _MODE_TO_AUTO.get(p.get("subtitle_mode") or "", 1),
        "defaultAudioLanguage": sm.lang_fields(p.get("language")).get("languageCode") or "",
    }


@router.get("/account/profile")
async def account_profile(request: Request):
    s = await silo.require_session(request)
    return _profile_out(await _profile(s))


@router.put("/account/profile")
async def account_profile_put(request: Request):
    """Same inputs as plex.tv's /api/v2/user/profile (query or form or JSON)."""
    s = await silo.require_session(request)
    values = dict(request.query_params)
    body = await request.body()
    if body:
        ctype = request.headers.get("content-type", "")
        if "json" in ctype:
            try:
                values.update(await request.json())
            except ValueError:
                pass
        else:
            values.update(dict(parse_qsl(body.decode("utf-8", "replace"))))
    patch = {}
    if "defaultSubtitleLanguage" in values:
        patch["subtitle_language"] = sm.to_iso1(values["defaultSubtitleLanguage"]) or ""
    if "autoSelectSubtitle" in values:
        try:
            patch["subtitle_mode"] = _AUTO_TO_MODE.get(int(values["autoSelectSubtitle"]), "auto")
        except (TypeError, ValueError):
            pass
    if patch:
        await silo.call(s, "PATCH", f"profiles/{s.profile_id}", json_body=patch)
    return _profile_out(await _profile(s))


# ---------- CORS ----------

_CORS = [
    (b"access-control-allow-origin", b"*"),
    (b"access-control-allow-methods", b"GET, HEAD, POST, PUT, DELETE, OPTIONS"),
    (b"access-control-allow-headers", b"*"),
    (b"access-control-expose-headers",
     b"Content-Range, Content-Length, Accept-Ranges, Content-Type, ETag"),
    (b"access-control-max-age", b"86400"),
]


def _is_gateway_path(path: str) -> bool:
    return path.startswith("/silo/") or path == "/silo" or path.startswith("/poptonium/silo")


class GatewayCORS:
    """Any origin may read the gateway (the Cast receiver and web players fetch
    JSON, playlists, segments, subtitles and art cross-origin). No credentials:
    the token travels in the URL or a header, never a cookie."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _is_gateway_path(scope.get("path", "")):
            return await self.app(scope, receive, send)
        if scope["method"] == "OPTIONS":
            await send({"type": "http.response.start", "status": 204, "headers": list(_CORS)})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_cors(message):
            if message["type"] == "http.response.start":
                drop = {k for k, _ in _CORS}
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in drop]
                message = dict(message, headers=headers + list(_CORS))
            await send(message)

        await self.app(scope, receive, send_cors)
