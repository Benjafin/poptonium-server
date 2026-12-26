"""HolyArrs as the request backend (opt-in alternative to Overseerr).

When ``REQUESTS_BACKEND`` is ``holyarrs`` the ``/overseerr/*`` endpoints the apps
call are answered from HolyArrs instead, in the same response shapes, so the apps
need no change. HolyArrs calls a request an "ask".

Status codes follow Overseerr's media status, which the apps understand:
1 not requested, 2 pending, 3 processing, 4 partially available, 5 available.
"""

import asyncio
import time
from typing import Optional

from fastapi import HTTPException

from .config import log, settings
from .http_client import http_client

# HolyArrs "owned marks" state -> Overseerr media status.
_OWNED_STATE = {"owned": 5, "partial": 4, "downloading": 3, "wanted": 3, "requested": 2}

# Ask state -> Overseerr media status (turned down reads as requestable again).
_ASK_STATE = {"asked": 2, "approved": 3, "available": 5, "turned_down": 1}

_OWNED_TTL = 60  # seconds
_owned_cache: dict = {"expiry": 0.0, "marks": {}}


def active() -> bool:
    """HolyArrs serves in-app requests (an explicit opt-in; Overseerr otherwise)."""
    return settings.REQUESTS_BACKEND.strip().lower() == "holyarrs"


def configured() -> bool:
    return bool(settings.HOLYARRS_URL and settings.HOLYARRS_API_KEY)


def _url(path: str) -> str:
    return f"{settings.HOLYARRS_URL.rstrip('/')}/api/v1/{path}"


def _headers() -> dict:
    return {"X-Api-Key": settings.HOLYARRS_API_KEY}


async def _get(path: str, params: Optional[dict] = None, timeout: float = 15):
    if not configured():
        raise HTTPException(503, "HolyArrs not configured")
    resp = await http_client().get(_url(path), params=params, headers=_headers(), timeout=timeout)
    if resp.status_code != 200:
        log.error("HolyArrs GET %s failed: %s %s", path, resp.status_code, resp.text[:200])
        raise HTTPException(resp.status_code, f"HolyArrs error on {path}")
    return resp.json()


def _kind(media_type: str) -> str:
    """Our media_type (movie|show, or Overseerr's tv) -> HolyArrs kind."""
    return "movie" if media_type == "movie" else "show"


async def owned_marks() -> dict[tuple[str, str], int]:
    """(kind, tmdb id) -> media status for everything the Library holds or was
    asked for. One light call, cached briefly; a failure keeps the last answer."""
    now = time.time()
    if _owned_cache["expiry"] > now:
        return _owned_cache["marks"]
    try:
        data = await _get("titles/owned")
    except Exception as e:
        log.error("HolyArrs owned marks failed: %s", e)
        return _owned_cache["marks"]
    marks: dict[tuple[str, str], int] = {}
    for item in data.get("items") or []:
        kind, tmdb = item.get("kind"), item.get("tmdb")
        status = _OWNED_STATE.get(item.get("state"))
        if kind in ("movie", "show") and tmdb and status:
            marks[(kind, str(tmdb))] = status
    _owned_cache.update(expiry=now + _OWNED_TTL, marks=marks)
    return marks


async def requested() -> dict:
    """TMDB ids that are asked for or in the Library, as /overseerr/requested."""
    marks = await owned_marks()
    out: dict[str, list[int]] = {"movie": [], "tv": []}
    for (kind, tmdb), status in marks.items():
        if status >= 2 and tmdb.isdigit():
            out["movie" if kind == "movie" else "tv"].append(int(tmdb))
    return out


async def search(query: str) -> dict:
    """Movie and show lookup (TMDB via HolyArrs) in DiscoverItem form."""
    movies, shows, marks = await asyncio.gather(
        _get("titles/lookup", {"term": query}),
        _get("shows/lookup", {"term": query}),
        owned_marks(),
    )
    items = []
    # Interleave so the best movie and show matches both land near the top,
    # roughly like Overseerr's mixed multi-search.
    m_list = [("movie", m) for m in movies.get("movies") or []]
    s_list = [("show", s) for s in shows.get("shows") or []]
    merged = []
    for i in range(max(len(m_list), len(s_list))):
        merged.extend(x[i] for x in (m_list, s_list) if i < len(x))
    for kind, r in merged:
        tmdb = (r.get("ids") or {}).get("tmdb")
        if not tmdb or not str(tmdb).isdigit():
            continue  # a show found only on TVDB/TVmaze can't be matched by the apps
        status = marks.get((kind, str(tmdb)))
        if status is None:
            status = 5 if r.get("title_id") else 0
        items.append({
            "tmdb_id": int(tmdb),
            "title": r.get("name") or "",
            "year": r.get("year"),
            "media_type": kind,
            "poster_url": r.get("poster"),
            "description": r.get("overview"),
            "media_status": status,
        })
    return {"items": items, "count": len(items)}


def _season_status(s: dict) -> int:
    """One HolyArrs season summary -> Overseerr season status."""
    aired, have = s.get("aired") or 0, s.get("in_library") or 0
    if aired and have >= aired:
        return 5
    if have:
        return 4
    if s.get("keep_up_to_date"):
        return 3 if aired else 2
    return 1


async def details(tmdb_id: int, media_type: str) -> dict:
    """Detail page data in the /overseerr/details shape."""
    kind = _kind(media_type)
    d = await _get(f"metadata/{kind}/{tmdb_id}")
    title_id = d.get("title_id") if d.get("in_library") else None
    library_seasons: dict[int, int] = {}
    if kind == "show" and title_id:
        try:
            sdata = await _get(f"titles/{title_id}/seasons")
            library_seasons = {s["number"]: _season_status(s)
                               for s in sdata.get("seasons") or [] if s.get("number") is not None}
        except Exception as e:
            log.error("HolyArrs seasons for title %s failed: %s", title_id, e)

    ask = d.get("ask") or {}
    ask_status = _ASK_STATE.get(ask.get("state"), 0) if ask else 0
    marks = await owned_marks()
    status = marks.get((kind, str(tmdb_id))) or (5 if d.get("in_library") else None) or ask_status or None

    seasons = None
    if kind == "show":
        asked_seasons = set(ask.get("seasons") or []) if ask else set()
        whole_show_ask = bool(ask) and not ask.get("seasons") and not ask.get("episodes")
        seasons = []
        for s in d.get("seasons") or []:
            n = s.get("number")
            if n is None or n < 1:  # skip specials (season 0)
                continue
            st = library_seasons.get(n, 1)
            if st == 1 and ask_status >= 2 and (whole_show_ask or n in asked_seasons):
                st = ask_status
            seasons.append({
                "season_number": n,
                "name": f"Season {n}",
                "episode_count": s.get("episode_count"),
                "status": st,
            })
        seasons.sort(key=lambda x: x["season_number"])

    cast = [{
        "name": p.get("name") or "",
        "character": p.get("character") or None,
        "profile_url": p.get("profile"),
    } for p in (d.get("people") or []) if p.get("role") == "actor"][:20]

    return {
        "tmdb_id": tmdb_id,
        "media_type": media_type,
        "title": d.get("name") or "",
        "year": d.get("year"),
        "overview": d.get("overview") or None,
        "tagline": d.get("tagline") or None,
        "runtime": d.get("runtime_minutes"),
        "backdrop_url": d.get("backdrop"),
        "poster_url": d.get("poster"),
        "genres": [g for g in (d.get("genres") or []) if g],
        "cast": cast,
        "number_of_seasons": len(seasons) if seasons is not None else None,
        "media_status": status,
        "seasons": seasons,
    }


async def request(tmdb_id: int, media_type: str, seasons: Optional[list[int]],
                  token: Optional[str] = None) -> dict:
    """Ask for a movie or show (whole, or the given seasons).

    Made as the caller when they have a HolyArrs session of their own (see
    holyarrs_people), otherwise with the owner's API key, which HolyArrs records as
    the owner asking."""
    if not configured():
        raise HTTPException(503, "HolyArrs not configured")
    kind = _kind(media_type)
    body: dict = {"id": f"tmdb:{tmdb_id}", "kind": kind}
    if kind == "show" and seasons:
        body["seasons"] = seasons
    from . import holyarrs_people
    mine = await holyarrs_people.ask(token, body)
    if mine is not None:
        _owned_cache["expiry"] = 0.0
        return {"status": "requested", "detail": mine}
    resp = await http_client().post(_url("asks"), json=body, headers=_headers(), timeout=30)
    if resp.status_code in (200, 201):
        _owned_cache["expiry"] = 0.0  # the next status read should see the ask
        return {"status": "requested", "detail": resp.json()}
    log.error("HolyArrs ask failed: %s %s", resp.status_code, resp.text[:500])
    raise HTTPException(resp.status_code, f"HolyArrs error: {resp.text[:200]}")


async def probe(url: str, key: str) -> tuple[bool, str]:
    """Check a URL + key pair: the owned list needs a signed-in caller, so a bad
    key is rejected rather than read as healthy."""
    try:
        r = await http_client().get(f"{url.rstrip('/')}/api/v1/titles/owned",
                                    headers={"X-Api-Key": key}, timeout=6)
    except Exception as e:
        return False, f"Unreachable: {e}"
    if r.status_code == 200:
        return True, "Connected to HolyArrs"
    if r.status_code in (401, 403):
        return False, "Invalid API key"
    return False, f"HTTP {r.status_code}"
