"""Per-series subtitle preferences (per user).

Plex has no per-series subtitle setting, so we keep one here, keyed by the Plex
account id + the show's ratingKey. The client applies the remembered language to
each episode of the show, falling back to Plex's own default selection when
there's no preference (or no matching track on the episode).

The owning account id is ALWAYS resolved server-side from the caller's Plex token
(`require_plex_account`), never trusted from the request body/query — otherwise
any caller could read or overwrite another user's prefs by changing the id.
"""

import time
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from . import silo, silo_history
from . import silo_map as sm
from .client_auth import require_plex_account
from .db import get_db

router = APIRouter()


class SubtitlePrefPayload(BaseModel):
    # Identity is taken from the authenticated token, not this field; it is kept
    # for backward compatibility with existing clients and ignored.
    user_id: Optional[str] = None
    series_key: str
    language: Optional[str] = None  # ISO-639 code; null = subtitles off


def _for_silo(rows, series: dict[str, str]) -> dict:
    """The preferences for a caller on Silo, whose Plex person's ones are stored under
    Plex's show ids: those are given under the Silo series id (the newest wins), with
    language codes as the streams carry them."""
    prefs: dict = {}
    for r in sorted(rows, key=lambda r: r["updated_at"] or 0):
        prefs[series.get(r["series_key"], r["series_key"])] = sm.plex_lang(r["language"])
    return prefs


@router.get("/subtitle-prefs")
async def get_subtitle_prefs(request: Request, user_id: str = Depends(require_plex_account)):
    """All of a user's per-series subtitle preferences, as {series_key: language|null}."""
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT series_key, language, updated_at FROM subtitle_prefs WHERE user_id = ?",
            (user_id,),
        )
        rows = await cursor.fetchall()
        if silo.is_gateway_token(silo.token_from(request)):
            return {"prefs": _for_silo(rows, await silo_history.series_of_plex())}
        # null language = subtitles explicitly off; an absent key = no preference.
        return {"prefs": {r["series_key"]: r["language"] for r in rows}}
    finally:
        await db.close()


@router.put("/subtitle-prefs")
async def set_subtitle_pref(p: SubtitlePrefPayload, user_id: str = Depends(require_plex_account)):
    db = await get_db()
    try:
        await db.execute(
            "INSERT OR REPLACE INTO subtitle_prefs (user_id, series_key, language, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, p.series_key, p.language, time.time()),
        )
        await db.commit()
        return {"ok": True}
    finally:
        await db.close()


@router.delete("/subtitle-prefs")
async def delete_subtitle_pref(request: Request, series_key: str = Query(...),
                               user_id: str = Depends(require_plex_account)):
    keys = [series_key]
    if silo.is_gateway_token(silo.token_from(request)):
        # Also the Plex one behind it, or it would come back.
        keys += [k for k, v in (await silo_history.series_of_plex()).items() if v == series_key]
    db = await get_db()
    try:
        await db.executemany(
            "DELETE FROM subtitle_prefs WHERE user_id = ? AND series_key = ?",
            [(user_id, k) for k in keys],
        )
        await db.commit()
        return {"ok": True}
    finally:
        await db.close()
