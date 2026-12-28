"""Audio and subtitle defaults on Silo: the same preferences give the same choice as Plex."""

import json

import httpx
import pytest
import respx

from app import silo, silo_history, subtitle_prefs
from app import silo_gateway as gw
from app import silo_map as sm
from app import silo_playback as pb
from app.config import settings
from app.db import get_db, meta_get, meta_set
from tests.silo_helpers import PROFILE, SILO, TOKEN, auth, client_for, make_session, silo_on  # noqa: F401
from tests.test_silo_gateway import MOVIE, VERSION
from tests.test_silo_playback import plan

pytestmark = pytest.mark.usefixtures("silo_on")


def sub(lang, index, **kw):
    return {"index": index, "language": lang, "codec": "subrip", "forced": False, "external": False, **kw}


def version(audio="en", subs=()):
    return dict(VERSION, effective_audio_track_index=0, audio_tracks=[{"language": audio, "codec": "aac"}],
                subtitle_tracks=list(subs))


def chosen(v, lang="en", mode="always", pick=-2):
    s = [x for x in sm.streams_for(v, None, pick, {"language": lang, "mode": mode}) if x["streamType"] == 3 and x["selected"]]
    assert len(s) <= 1
    return (s[0].get("languageCode"), s[0]["forced"], s[0]["hearingImpaired"], bool(s[0].get("key"))) if s else None


EN, NL = ("eng", False, False, False), ("nld", False, False, False)
MIXED = [sub("en", 9, external=True), sub("en", 2, forced=True, default=True), sub("en-US", 3, hearing_impaired=True),
         sub("nl", 4), sub("en", 5)]


@pytest.mark.parametrize("audio,lang,mode,want", [
    ("en", "en", "always", EN),              # an ordinary track in the file before forced, SDH and sidecar
    ("ko", "en", "always", EN),
    ("en", "nl", "always", NL),
    ("en", "nld", "always", NL),             # any form of the language code
    ("en", "de", "always", None),            # not there
    ("en", "", "always", None),              # no language set
    ("ko", "en", "auto", EN),                # foreign audio
    ("en", "nl", "auto", NL),
    ("en-GB", "en", "auto", ("eng", True, False, False)),   # own language: only what is forced
    ("nl", "nl", "auto", None),
    ("ko", "en", "off", None),
    ("ko", "en", "forced_only", ("eng", True, False, False)),
    ("en", "en", "default", ("eng", True, False, False)),
    ("ko", "en", "", EN),                    # Silo's unset mode is auto
])
def test_default_subtitle_follows_the_plex_rules(audio, lang, mode, want):
    assert chosen(version(audio, MIXED), lang, mode) == want


def test_fallback_order_and_explicit_choices():
    sdh, forced, side = sub("en", 1, hearing_impaired=True), sub("en", 2, forced=True), sub("en", 3, external=True)
    assert chosen(version(subs=[forced, sdh])) == ("eng", False, True, False)
    assert chosen(version(subs=[forced])) == ("eng", True, False, False)
    assert chosen(version(subs=[sdh, side])) == ("eng", False, False, True)
    v = version(subs=[sub("en", 1), sub("nl", 2)])
    assert chosen(v, pick=1) == NL and chosen(v, pick=-1) is None  # the viewer's own choice wins
    assert chosen(version(subs=[])) is None
    assert sm.default_subtitle({"subtitle_tracks": [sub("en", 1)]}, 0, {"language": "en"}) == 0  # unknown audio is foreign


def _mock(v, language="en", mode="always"):
    respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(return_value=httpx.Response(200, json=dict(MOVIE, versions=[v])))
    return respx.get(f"{SILO}/profiles").mock(return_value=httpx.Response(200, json={"items": [
        {"id": PROFILE, "subtitle_language": language, "subtitle_mode": mode}]}))


def _selected(meta):
    return [s["id"] for s in meta["Media"][0]["Part"][0]["Stream"] if s["streamType"] == 3 and s["selected"]]


@respx.mock
async def test_metadata_queue_and_decision_name_the_same_subtitle():
    await make_session()
    v = version(subs=[sub("nl", 1), sub("en", 2)])
    profiles = _mock(v)
    respx.get(f"{SILO}/playback/capabilities").mock(return_value=httpx.Response(200, json={"installation_id": "inst-1"}))
    start = respx.post(f"{SILO}/playback/start").mock(return_value=httpx.Response(201, json=plan()))
    async with client_for(gw.router, pb.router) as ac:
        meta = (await ac.get("/silo/library/metadata/movie-tmdb-1", headers=auth())).json()
        queue = (await ac.post("/silo/playQueues", params={"uri": "x/library/metadata/movie-tmdb-1"}, headers=auth())).json()
        decided = (await ac.get("/silo/video/:/transcode/universal/decision", headers=auth(), params={
            "path": "/library/metadata/movie-tmdb-1", "session": "a", "subtitles": "auto"})).json()
        await ac.get("/silo/video/:/transcode/universal/decision", headers=auth(), params={
            "path": "/library/metadata/movie-tmdb-1", "session": "b", "subtitles": "burn"})
        await ac.get("/silo/video/:/transcode/universal/decision", headers=auth(), params={
            "path": "/library/metadata/movie-tmdb-1", "session": "c", "subtitles": "burn", "subtitleStreamID": 0})
        got = [_selected(x["MediaContainer"]["Metadata"][0]) for x in (meta, queue, decided)]
        assert got == [[42201]] * 3 and profiles.call_count == 1
        bodies = [json.loads(c.request.content) for c in start.calls]
        # Silo gets it only to burn it in; text is drawn by the client.
        assert [b.get("subtitle_track_index") for b in bodies] == [None, 1, None]
        # A changed setting counts at once.
        respx.patch(f"{SILO}/profiles/{PROFILE}").mock(return_value=httpx.Response(200, json={}))
        profiles.mock(return_value=httpx.Response(200, json={"items": [
            {"id": PROFILE, "subtitle_language": "nl", "subtitle_mode": "always"}]}))
        await ac.put("/silo/account/profile", json={"defaultSubtitleLanguage": "nl"}, headers=auth())
        meta = (await ac.get("/silo/library/metadata/movie-tmdb-1", headers=auth())).json()
        assert _selected(meta["MediaContainer"]["Metadata"][0]) == [42200]


@respx.mock
async def test_unreadable_preferences_select_nothing():
    s = await make_session()
    route = respx.get(f"{SILO}/profiles").mock(return_value=httpx.Response(500))
    assert await gw.prefs_for(s) == {}
    route.mock(return_value=httpx.Response(200, json={"items": [{"id": PROFILE, "subtitle_language": "en"}]}))
    assert (await gw.prefs_for(s))["language"] == "en"
    gw._prefs_cache[s.identity] = (0, {"language": "en"})
    route.mock(return_value=httpx.Response(500))
    assert await gw.prefs_for(s) == {"language": "en"}  # the last known ones
    route.mock(return_value=httpx.Response(401))
    respx.post(f"{SILO}/auth/refresh").mock(return_value=httpx.Response(401))
    with pytest.raises(gw.HTTPException):
        await gw.prefs_for(s)


async def test_automatic_offs_are_dropped_once():
    s = await make_session()
    await gw.set_pick(s, "42", {"audio": 0, "subtitle": -1})
    await gw.set_pick(s, "43", {"subtitle": 1})
    await gw.forget_automatic_offs()
    assert await gw.pick(s, "42") == {"audio": 0} and await gw.pick(s, "43") == {"subtitle": 1}
    await gw.set_pick(s, "42", {"subtitle": -1})  # from now on "off" is a choice
    await gw.forget_automatic_offs()
    assert await gw.pick(s, "42") == {"subtitle": -1}


async def _pref(user, key, language, at):
    db = await get_db()
    try:
        await db.execute("INSERT OR REPLACE INTO subtitle_prefs (user_id, series_key, language, updated_at) "
                         "VALUES (?, ?, ?, ?)", (user, key, language, at))
        await db.commit()
    finally:
        await db.close()


@respx.mock
async def test_series_preferences_made_on_plex_count_on_silo(monkeypatch):
    s = await make_session()
    db = await get_db()
    try:
        await db.execute("DELETE FROM subtitle_prefs")
        await db.commit()
    finally:
        await db.close()
    respx.get(f"{SILO}/profiles").mock(return_value=httpx.Response(200, json={"items": []}))  # no link: own store
    await _pref(s.identity, "11", "nld", 10)
    await _pref(s.identity, "12", None, 10)
    await _pref(s.identity, "13", "eng", 10)
    await _pref(s.identity, "series-b", "dut", 20)
    monkeypatch.setitem(settings._values, "PLEX_URL", "http://plex.test")
    monkeypatch.setitem(settings._values, "PLEX_TOKEN", "pt")
    for rk, ids in (("11", ["tvdb://1"]), ("12", ["tvdb://2"]), ("13", ["tvdb://404"])):
        respx.get(f"http://plex.test/library/metadata/{rk}").mock(return_value=httpx.Response(200, json={
            "MediaContainer": {"Metadata": [{"Guid": [{"id": i} for i in ids]}]}}))
    await silo_history._map_preferred_series({"show:tvdb:1": "series-a", "show:tvdb:2": "series-b"})
    assert await silo_history.series_of_plex() == {"11": "series-a", "12": "series-b"}
    async with client_for(subtitle_prefs.router) as ac:
        prefs = (await ac.get("/subtitle-prefs", headers=auth())).json()["prefs"]
        # Under the Silo ids, codes as the streams have them; the newest wins ("off" on Plex is older).
        assert prefs == {"series-a": "nld", "series-b": "nld", "13": "eng"}
        await ac.delete("/subtitle-prefs", params={"series_key": "series-b"}, headers=auth())
        prefs = (await ac.get("/subtitle-prefs", headers=auth())).json()["prefs"]
        assert "series-b" not in prefs and "series-a" in prefs
    # Plex gone: what is known stays.
    monkeypatch.setitem(settings._values, "PLEX_URL", "")
    silo_history._plex_guids.clear()
    await silo_history._map_preferred_series({})
    assert await silo_history.series_of_plex() == {"11": "series-a", "12": "series-b"}


def test_language_preference_forms():
    assert [sm.plex_lang(x) for x in ("dut", "nl", "nld", "eng", None, "English")] == ["nld", "nld", "nld", "eng", None, "English"]
