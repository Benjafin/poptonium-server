"""Server-wide Recently Watched for Silo, without acting as anyone.

Plex's Recently Watched lists everyone's plays. Silo's own history is per person,
and reading it for others would mean impersonating them, which shows in their
session list and moves their "last active". Instead:

* Plays made in Plex (where the imported Silo history came from) are read from
  Plex's server-wide history, as the Plex shelf does, and each title is mapped to its
  Silo movie or series by TMDB, TVDB or IMDb id. Titles Silo doesn't have are left
  out.
* Plays made in Silo come from Silo's admin playback history (all accounts), read
  with an admin API key (``SILO_ADMIN_API_KEY``), keeping plays where at least half
  the runtime played.

A background job (every ``REFRESH_MINUTES``) merges both, newest first, and saves
the list, so a restart keeps the shelf. When Plex can't be read (down, emptied, or no
longer configured) its saved rows stay and age out as Silo plays arrive; with no Plex at all
the shelf runs on Silo plays only. Home-screen requests only read the saved list.
Silo watch data is only read, never changed. The one side effect in Silo is that the
account owning the API key looks recently active.
"""

import asyncio
import json
import time
from typing import Optional
from urllib.parse import quote

from . import silo
from . import silo_map as sm
from .config import log, settings
from .db import get_db, meta_get, meta_set
from .http_client import http_client

META_KEY = "silo_shared_history"
SERIES_KEY = "silo_series_of_plex"  # Plex show ratingKey -> Silo series id
REFRESH_MINUTES = 12
MAX_ROWS = 400        # saved plays; the oldest drop out as new ones arrive
PLEX_PLAYS = 400      # Plex history rows read per refresh
SILO_PLAYS = 200      # Silo playback rows read per refresh

# Plex ratingKey -> its external ids (mapped to Silo against the current index, so a
# title Silo matches later is picked up).
_plex_guids: dict[str, list] = {}
# Silo episode id -> its series id.
_series_of: dict[str, str] = {}


def configured() -> bool:
    return silo.configured() and bool(settings.SILO_ADMIN_API_KEY.strip())


def watched_enough(play: dict) -> bool:
    """A Silo play counts only when at least half the runtime actually played; a
    play that seeked to the end is "completed" with seconds played."""
    played, duration = play.get("played_seconds"), play.get("duration_seconds")
    if played is None or not duration:
        return True
    return float(played) >= 0.5 * float(duration)


async def _admin_get(path: str, params: Optional[dict] = None, profile: Optional[str] = None):
    headers = {"Authorization": f"Bearer {settings.SILO_ADMIN_API_KEY.strip()}", "Accept": "application/json"}
    if profile:
        headers["X-Profile-Id"] = profile
    r = await http_client().get(silo.api_url(path), params=params, headers=headers, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Silo {path} -> {r.status_code}")
    return r.json()


async def _key_profile() -> str:
    """The API key's own primary profile, for catalog reads."""
    data = await _admin_get("profiles")
    items = data.get("items") or []
    prof = next((p for p in items if p.get("is_primary")), items[0] if items else None)
    if not prof:
        raise RuntimeError("Silo API key has no profile")
    return str(prof["id"])


async def silo_index(profile: str) -> dict[str, str]:
    """External id ("movie:tmdb:62", "show:tvdb:79488", ...) -> Silo content id, for
    every movie and series in the libraries."""
    out: dict[str, str] = {}
    libs = (await _admin_get("user/libraries", profile=profile)).get("items") or []
    for lib in libs:
        kind, stype = {"movies": ("movie", "movie"), "series": ("show", "series")}.get(lib.get("type"), (None, None))
        if not kind:
            continue
        params: dict = {"library_id": lib["id"], "type": stype, "limit": 200, "skip_total": "true"}
        while True:
            data = await _admin_get("catalog", params, profile=profile)
            for item in data.get("items") or []:
                for field, scheme in (("tmdb_id", "tmdb"), ("tvdb_id", "tvdb"), ("imdb_id", "imdb")):
                    if item.get(field):
                        out.setdefault(f"{kind}:{scheme}:{item[field]}", str(item["content_id"]))
            page = data.get("page") or {}
            if not page.get("next_cursor") or not page.get("has_more"):
                break
            params = dict(params, cursor=page["next_cursor"])
    return out


def _silo_title(kind: str, guids: list, index: dict[str, str]) -> Optional[str]:
    """The Silo content id for a Plex title's external ids (``tmdb://62``)."""
    for guid in guids:
        rk = index.get(f"{kind}:{guid.replace('://', ':', 1)}")
        if rk:
            return rk
    return None


async def _guids_of(plex_rk: str) -> Optional[list]:
    """A Plex title's external ids; None when Plex doesn't tell (down, or deleted)."""
    from .plex import plex_get
    if plex_rk in _plex_guids:
        return _plex_guids[plex_rk]
    meta = await plex_get(f"/library/metadata/{plex_rk}", {"includeGuids": 1})
    if meta is None:
        return None
    items = meta.get("MediaContainer", {}).get("Metadata") or []
    guids = [g.get("id", "") for g in (items[0].get("Guid") or [])] if items else []
    # TMDB first: Plex can carry a stale duplicate TVDB id (Cruijff).
    guids.sort(key=lambda g: (not g.startswith("tmdb://"), g))
    if guids:  # a title without ids may still be matched in Plex; ask again next time
        _plex_guids[plex_rk] = guids
    return guids


async def _plex_rows(index: dict[str, str], previous: list) -> Optional[list]:
    """Plex's server-wide plays mapped to Silo titles; None when Plex can't be read.
    A title Plex can't describe right now keeps the Silo title it had in ``previous``."""
    from .plex import plex_configured, plex_get
    if not plex_configured():
        return None
    data = await plex_get("/status/sessions/history/all",
                          {"sort": "viewedAt:desc", "X-Plex-Container-Start": 0,
                           "X-Plex-Container-Size": PLEX_PLAYS})
    metas = ((data or {}).get("MediaContainer") or {}).get("Metadata") or []
    if not metas:
        return None
    accounts = await plex_get("/accounts") or {}
    old = [r for r in previous if r.get("src") == "plex"]
    names = {r["who"]: r.get("name") for r in old}
    names.update({str(a.get("id")): a.get("name")
                  for a in (accounts.get("MediaContainer") or {}).get("Account") or []})
    known = {r.get("ref"): r["rk"] for r in old}
    rows = []
    for m in metas:
        if m.get("type") == "episode":
            plex_rk = (m.get("grandparentKey") or "").rsplit("/", 1)[-1] or str(m.get("grandparentRatingKey") or "")
            kind = "show"
        elif m.get("type") == "movie":
            plex_rk, kind = str(m.get("ratingKey") or ""), "movie"
        else:
            continue
        if not plex_rk:
            continue
        guids = await _guids_of(plex_rk)
        silo_rk = known.get(plex_rk) if guids is None else _silo_title(kind, guids, index)
        if not silo_rk:
            continue  # not in Silo
        acct = str(m.get("accountID"))
        rows.append({"at": int(m.get("viewedAt") or 0), "rk": silo_rk, "kind": kind, "src": "plex", "ref": plex_rk,
                     "who": acct, "name": names.get(acct)})  # the Plex account, as Plex labels it
    return rows


async def _silo_rows(profile: str) -> Optional[list]:
    """Silo's own plays (every account) where at least half the runtime played."""
    try:
        data = await _admin_get("admin/playback-history", {"completed": "true", "limit": SILO_PLAYS})
    except Exception as e:
        log.info("Silo playback history unavailable: %s", e)
        return None
    rows = []
    for r in data.get("items") or []:
        if not watched_enough(r):
            continue
        rk = str(r.get("media_item_id") or "")
        kind = "movie"
        if r.get("media_type") == "episode":
            kind = "show"
            if rk not in _series_of:
                try:
                    item = await _admin_get(f"catalog/items/{quote(rk, safe='')}", profile=profile)
                except Exception as e:
                    log.info("Silo shared history: no series for %s: %s", rk, e)
                    continue
                _series_of[rk] = str(item.get("series_id") or "")
            rk = _series_of[rk]
        if not rk:
            continue
        rows.append({"at": sm.epoch(r.get("ended_at")) or 0, "rk": rk, "kind": kind, "src": "silo",
                     "who": f"silo:{r.get('profile_id')}", "name": r.get("profile_name") or r.get("username")})
    return rows


async def saved() -> list:
    raw = await meta_get(META_KEY)
    try:
        return (json.loads(raw) or {}).get("rows") or [] if raw else []
    except ValueError:
        return []


def merge(previous: list, plex: Optional[list], silo_rows: Optional[list]) -> list:
    """New rows replace their source's previous rows; a source that couldn't be read
    keeps its saved rows. Newest first, one row per play, capped at MAX_ROWS."""
    rows = []
    rows += plex if plex is not None else [r for r in previous if r.get("src") == "plex"]
    rows += silo_rows if silo_rows is not None else [r for r in previous if r.get("src") == "silo"]
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: r.get("at") or 0, reverse=True):
        key = (r.get("rk"), r.get("who"), r.get("at"))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out[:MAX_ROWS]


async def series_of_plex() -> dict[str, str]:
    """Plex show ratingKey -> Silo series id, for shows with a subtitle preference."""
    raw = await meta_get(SERIES_KEY)
    return json.loads(raw) if raw else {}


async def _map_preferred_series(index: dict[str, str]) -> None:
    """Find the Silo series of every Plex show someone set a subtitle preference for, so
    the preference counts on Silo too. Known ones stay when Plex can't be read."""
    from .plex import plex_configured
    db = await get_db()
    try:
        rows = await (await db.execute("SELECT DISTINCT series_key FROM subtitle_prefs")).fetchall()
    finally:
        await db.close()
    known = await series_of_plex()
    out = dict(known)
    for plex_rk in [r["series_key"] for r in rows if str(r["series_key"]).isdigit()]:
        guids = await _guids_of(plex_rk) if plex_configured() else None
        if guids is not None:
            found = _silo_title("show", guids, index)
            if found:
                out[plex_rk] = found
    if out != known:
        await meta_set(SERIES_KEY, json.dumps(out))


_lock = asyncio.Lock()


async def refresh() -> int:
    """Collect and save; returns the number of saved rows. Never raises."""
    if not configured():
        return 0
    async with _lock:
        previous = await saved()
        try:
            profile = await _key_profile()
            index = await silo_index(profile)
            if not index:
                raise RuntimeError("no titles")
        except Exception as e:
            log.warning("Silo shared history: catalog unavailable (%s); keeping saved rows", e)
            return len(previous)
        try:
            await _map_preferred_series(index)
        except Exception as e:
            log.warning("Silo: mapping per-series subtitle preferences failed: %s", e)
        try:
            plex = await _plex_rows(index, previous)
        except Exception as e:
            log.warning("Silo shared history: Plex history failed (%s); keeping its saved rows", e)
            plex = None
        silo_rows = await _silo_rows(profile)
        rows = merge(previous, plex, silo_rows)
        await meta_set(META_KEY, json.dumps({"updated": time.time(), "rows": rows}))
        log.info("Silo shared history: %d plays saved (Plex %s, Silo %s)", len(rows),
                 "kept" if plex is None else len(plex), "kept" if silo_rows is None else len(silo_rows))
        return len(rows)
