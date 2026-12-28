"""One refresh of copied audio/subtitle preferences, at a person's first Silo sign-in.

People's Plex preferences were copied into their Silo profiles once, by hand. Until
someone starts using Silo their Plex settings may still change, so their first sign-in
through the app takes them over again, one time, and only while the Silo values are
still exactly the copied ones: whatever a person set in Silo themselves stays.

What was copied comes from a file next to the database (``silo-prefs-copied.json`` in
/data), imported at startup into ``silo_prefs_copied``:

    {"people": [{"user_id": "2", "profile_id": "...", "copied":
        {"language": "en", "subtitle_language": "en", "subtitle_mode": "auto"}}]}

Importing it again changes nothing for people who are already known. People without a
record are left alone.
"""

import asyncio
import json
import os
import time
from typing import Optional

from . import silo
from . import silo_map as sm
from .config import DB_PATH, log
from .db import get_db

FIELDS = ("language", "subtitle_language", "subtitle_mode")
_MODES = {0: "off", 1: "auto", 2: "always"}  # Plex: manually, with foreign audio, always
_lock = asyncio.Lock()
_running: set = set()


def import_path() -> str:
    return os.path.join(os.path.dirname(DB_PATH) or ".", "silo-prefs-copied.json")


async def _ensure(db) -> None:
    await db.execute("CREATE TABLE IF NOT EXISTS silo_prefs_copied (user_id TEXT NOT NULL, profile_id TEXT NOT NULL, "
                     "language TEXT NOT NULL, subtitle_language TEXT NOT NULL, subtitle_mode TEXT NOT NULL, "
                     "done_at REAL, outcome TEXT, PRIMARY KEY (user_id, profile_id))")


async def import_copied() -> int:
    """Take over the file of copied values, when there is one. Returns how many people
    were new. Never raises."""
    path = import_path()
    if not os.path.exists(path):
        return 0
    try:
        with open(path, encoding="utf-8") as f:
            people = json.load(f)["people"]
        rows = [(str(p["user_id"]), str(p["profile_id"]), *(str(p["copied"][k] or "") for k in FIELDS)) for p in people]
    except Exception as e:
        log.warning("Copied Silo preferences: %s can't be read: %r", path, e)
        return 0
    db = await get_db()
    try:
        await _ensure(db)
        cur = await db.executemany("INSERT OR IGNORE INTO silo_prefs_copied "
                                   "(user_id, profile_id, language, subtitle_language, subtitle_mode) "
                                   "VALUES (?, ?, ?, ?, ?)", rows)
        await db.commit()
        added = max(cur.rowcount, 0)
    finally:
        await db.close()
    if added:
        log.info("Copied Silo preferences: %d people imported", added)
    return added


async def _copied(s: silo.SiloSession) -> Optional[dict]:
    """The values copied for this profile, or None (no record, or already handled)."""
    db = await get_db()
    try:
        await _ensure(db)
        cur = await db.execute("SELECT * FROM silo_prefs_copied WHERE user_id = ? AND profile_id = ? "
                               "AND done_at IS NULL", (s.user_id, s.profile_id))
        row = await cur.fetchone()
        return {k: row[k] for k in FIELDS} if row else None
    finally:
        await db.close()


async def _done(s: silo.SiloSession, outcome: str) -> None:
    db = await get_db()
    try:
        await db.execute("UPDATE silo_prefs_copied SET done_at = ?, outcome = ? WHERE user_id = ? AND profile_id = ?",
                         (time.time(), outcome, s.user_id, s.profile_id))
        await db.commit()
    finally:
        await db.close()
    log.info("Copied Silo preferences of %s: %s", s.identity, outcome)


async def _plex_values(s: silo.SiloSession) -> Optional[dict]:
    """The person's current Plex preferences in Silo's terms, from the Plex server's
    account list; None when Plex can't be read or nobody there matches."""
    from .client_auth import plex_person_of
    from .plex import plex_get
    person = await plex_person_of(s)
    if not person:
        return None
    data = await plex_get("/accounts")
    for a in ((data or {}).get("MediaContainer") or {}).get("Account") or []:
        if str(a.get("id")) == person["server_id"] and a.get("subtitleMode") in _MODES:
            return {"language": (sm.to_iso1(a.get("defaultAudioLanguage")) or "") if a.get("autoSelectAudio") else "",
                    "subtitle_language": sm.to_iso1(a.get("defaultSubtitleLanguage")) or "",
                    "subtitle_mode": _MODES[a["subtitleMode"]]}
    return None


async def refresh(s: silo.SiloSession) -> None:
    from . import silo_gateway as gw
    async with _lock:
        copied = await _copied(s)
        if copied is None:
            return
        values = await _plex_values(s)
        # Read last, right before writing.
        profile = await gw._profile(s)
        if {k: profile.get(k) or "" for k in FIELDS} != copied:
            await _done(s, "left alone, changed in Silo")
            return
        if values is None:
            log.info("Copied Silo preferences of %s: no Plex values now, next sign-in again", s.identity)
            return
        if values != copied:
            await silo.call(s, "PATCH", f"profiles/{s.profile_id}", json_body={
                k: v if k == "subtitle_mode" else v or None for k, v in values.items()})
            gw._prefs_cache.pop(s.identity, None)
        await _done(s, "refreshed from Plex" if values != copied else "still the same on Plex")


async def _quietly(s: silo.SiloSession) -> None:
    try:
        await refresh(s)
    except Exception as e:
        log.info("Copied Silo preferences of %s: %r, next sign-in again", s.identity, e)


def after_sign_in(s: silo.SiloSession) -> None:
    """Refresh in the background: signing in neither waits for it nor fails with it."""
    task = asyncio.create_task(_quietly(s))
    _running.add(task)
    task.add_done_callback(_running.discard)
