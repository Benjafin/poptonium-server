"""Backend features for Silo callers: sections, the Cast screen and share links,
resolved through the gateway translation."""

import json
import time

import httpx
import pytest
import respx

from app import cast_screen, section_resolve, sections, share, silo
from app import silo_gateway as gw
from app.config import settings
from app.db import get_db
from tests.silo_helpers import SILO, TOKEN, auth, client_for, make_session, silo_on  # noqa: F401
from tests.test_silo_gateway import EPISODE, MOVIE, SERIES

pytestmark = pytest.mark.usefixtures("silo_on")


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    await make_session()
    db = await get_db()
    try:
        await db.execute("DELETE FROM sections")
        await db.execute("DELETE FROM shares")
        await db.commit()
    finally:
        await db.close()
    cast_screen._clear_caches()
    section_resolve._library_map_cache.update(ts=0.0, map={}, types={})
    monkeypatch.setitem(settings._values, "PLEX_URL", "")

    async def no_ratings(pairs):
        return {}
    monkeypatch.setattr(section_resolve, "ratings_for_tmdb", no_ratings)
    monkeypatch.setattr(section_resolve, "fetch_and_store_ratings", lambda *a, **k: _noop())


async def _noop():
    return None


async def _add_section(title, typ, cfg):
    db = await get_db()
    try:
        now = time.time()
        await db.execute("INSERT INTO sections (title, type, style, position, sort_order, enabled, config, "
                         "created_at, updated_at) VALUES (?, ?, 'row', 'top', 0, 1, ?, ?, ?)",
                         (title, typ, json.dumps(cfg), now, now))
        await db.commit()
    finally:
        await db.close()


def _libs():
    return respx.get(f"{SILO}/user/libraries").mock(return_value=httpx.Response(200, json={"items": [
        {"id": "10", "name": "Films", "type": "movies"}, {"id": "20", "name": "Shows", "type": "series"}]}))


@respx.mock
async def test_map_library_by_plex_type(monkeypatch):
    _libs()
    s = await silo.session_for(TOKEN)
    assert await gw.map_library(s, "10") == "10"
    assert await gw.map_library(s, "99") is None
    monkeypatch.setitem(settings._values, "PLEX_URL", "http://plex.test")
    respx.get("http://plex.test/library/sections").mock(return_value=httpx.Response(200, json={
        "MediaContainer": {"Directory": [{"key": "1", "type": "movie"}, {"key": "10", "type": "show"}]}}))
    assert await gw.map_library(s, "1") == "10"     # Plex movies -> Silo's movie library
    assert await gw.map_library(s, "10") == "20"    # same id, other type -> by type


@respx.mock
async def test_plex_get_as_dispatch():
    _libs()
    cat = respx.get(f"{SILO}/catalog").mock(return_value=httpx.Response(200, json={"items": [
        MOVIE, dict(MOVIE, content_id="movie-tmdb-2", year=1990)]}))
    respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(return_value=httpx.Response(200, json=MOVIE))
    respx.get(f"{SILO}/catalog/items/series-tvdb-9").mock(return_value=httpx.Response(200, json=SERIES))
    respx.get(f"{SILO}/catalog/series/series-tvdb-9/seasons").mock(return_value=httpx.Response(200, json={"items": [
        {"content_id": "s1", "season_number": 1}]}))
    respx.get(f"{SILO}/catalog/items/missing").mock(return_value=httpx.Response(404))
    s = await silo.session_for(TOKEN)
    libs = await gw.plex_get_as(s, "/library/sections")
    assert [d["type"] for d in libs["MediaContainer"]["Directory"]] == ["movie", "show"]
    top = await gw.plex_get_as(s, "/library/sections/10/all?type=1&sort=addedAt:desc&X-Plex-Container-Start=0"
                                  "&X-Plex-Container-Size=5")
    assert top["MediaContainer"]["size"] == 2
    assert cat.calls.last.request.url.params["sort"] == "-added_at"
    assert cat.calls.last.request.url.params["limit"] == "5"
    filtered = await gw.plex_get_as(s, "/library/sections/10/all?year>=2000&X-Plex-Container-Size=5",
                                    {"sort": "year:desc"})
    assert [m["year"] for m in filtered["MediaContainer"]["Metadata"]] == [2021]
    assert (await gw.plex_get_as(s, "/library/sections/10/all?director=5"))["MediaContainer"]["size"] == 0
    assert (await gw.plex_get_as(s, "/library/sections/77/all"))["MediaContainer"]["size"] == 0
    assert (await gw.plex_get_as(s, "/library/metadata/movie-tmdb-1"))["MediaContainer"]["Metadata"][0]["title"] == "Dune"
    kids = await gw.plex_get_as(s, "/library/metadata/series-tvdb-9/children")
    assert kids["MediaContainer"]["Metadata"][0]["type"] == "season"
    assert (await gw.plex_get_as(s, "/status/sessions"))["MediaContainer"]["size"] == 0
    assert await gw.plex_get_as(s, "/library/metadata/missing") is None


@respx.mock
async def test_section_top_edges():
    _libs()
    s = await silo.session_for(TOKEN)
    assert await gw.section_top(s, "99", None, "-added_at", 5) == []
    assert await gw.section_top(s, "10", "2", "-added_at", 5) == []


@respx.mock
async def test_sections_resolved_for_a_silo_caller():
    _libs()
    respx.get(f"{SILO}/catalog").mock(side_effect=lambda req: httpx.Response(200, json={"items": (
        [dict(EPISODE, added_at="2026-12-20T00:00:00Z")] if req.url.params.get("type") == "episode" else [MOVIE])}))
    await _add_section("New", "filter", {"library_sections": ["10"], "media_type": "movie",
                                         "sort": "addedAt:desc", "limit": 5})
    await _add_section("{library} episodes", "filter", {"library_sections": ["20"], "episode_items": True, "limit": 5})
    await _add_section("Watching", "sessions", {})
    async with client_for(sections.router) as ac:
        r = await ac.get("/sections/resolved", headers=dict(auth(), **{"X-Poptonium-Client-Schema": "1.1.0"}))
        dead = await ac.get("/sections/resolved", headers=auth("psg_dead"))
    by_title = {s["title"]: s for s in r.json()["sections"]}
    assert by_title["New"]["items"][0]["rating_key"] == "movie-tmdb-1"
    ep = by_title["Shows episodes"]["items"][0]
    assert ep["type"] == "episode" and ep["episode_label"] == "S1·E2 · Two"
    assert by_title["Watching"]["items"] == []
    assert dead.status_code == 401
    # The Plex library cache was not polluted with Silo's libraries.
    assert section_resolve._library_map_cache["map"] == {}


@respx.mock
async def test_cast_screen_for_silo():
    _libs()
    respx.get(f"{SILO}/catalog").mock(return_value=httpx.Response(200, json={"items": [MOVIE]}))
    await _add_section("New", "filter", {"library_sections": ["10"], "media_type": "movie", "limit": 5})
    async with client_for(cast_screen.router) as ac:
        r = await ac.get("/cast/screen", params={"server": "silo", "X-Plex-Token": TOKEN})
        again = await ac.get("/cast/screen", params={"server": "silo", "X-Plex-Token": TOKEN})
        anon = await ac.get("/cast/screen", params={"server": "silo"})
    rows = r.json()["rows"]
    assert rows[0]["title"] == "New" and rows[0]["items"][0]["rating_key"] == "movie-tmdb-1"
    assert rows[0]["items"][0]["thumb"] == "/library/metadata/movie-tmdb-1/poster_url/0"
    assert again.json() == r.json()
    assert anon.status_code == 401


@respx.mock
async def test_share_link_for_a_silo_item(monkeypatch):
    monkeypatch.setitem(settings._values, "PUBLIC_URL", "https://pop.example/poptonium")
    assert share.sharing_enabled()
    respx.get(f"{SILO}/catalog/items/episode-tvdb-9-1-2").mock(return_value=httpx.Response(200, json=dict(
        EPISODE, still_url="/api/v2/artwork/st.webp", overview="Two happens.")))
    respx.get(f"{SILO}/catalog/series/series-tvdb-9/seasons").mock(return_value=httpx.Response(200, json={"items": []}))
    respx.get(f"{SILO}/catalog/items/series-tvdb-9").mock(return_value=httpx.Response(200, json=dict(
        SERIES, cast=[{"name": "Ann", "character": "Lead"}])))
    art = respx.get("http://silo.test/api/v2/artwork/st.webp").mock(return_value=httpx.Response(
        200, content=b"webp", headers={"content-type": "image/webp"}))
    async with client_for(share.router) as ac:
        made = await ac.post("/share", json={"rating_key": "episode-tvdb-9-1-2"}, headers=auth())
        again = await ac.post("/share", json={"rating_key": "episode-tvdb-9-1-2"}, headers=auth())
        bad = await ac.post("/share", json={"rating_key": "../etc"}, headers=auth())
        slug = made.json()["slug"]
        page = await ac.get(f"/s/{slug}")
        img = await ac.get(f"/s/{slug}/image.jpg")
    assert made.status_code == 200 and slug == "show-s01e02" and again.json()["slug"] == slug
    assert made.json()["url"] == "https://pop.example/poptonium/s/show-s01e02"
    assert bad.status_code == 400
    assert "Show · S1 E2 · Two" in page.text and "Open in Plex" not in page.text and "Ann" in page.text
    assert img.content == b"webp" and art.called
    # Once the sharer signs out, the page is gone.
    await silo._delete(silo._digest(TOKEN))
    async with client_for(share.router) as ac:
        gone = await ac.get(f"/s/{slug}")
    assert gone.status_code == 404


@respx.mock
async def test_share_silo_artwork_errors():
    with pytest.raises(Exception):
        await share._silo_artwork("https://elsewhere/x.jpg")
    respx.get("http://silo.test/api/v2/artwork/x").mock(return_value=httpx.Response(500))
    with pytest.raises(Exception):
        await share._silo_artwork("/art/x")
    respx.get("http://silo.test/api/v2/artwork/y").mock(side_effect=httpx.ConnectError("x"))
    with pytest.raises(Exception):
        await share._silo_artwork("/art/y")
    assert await share._item_metadata("x", "no-such-hash") is None
    assert await silo.session_by_hash("") is None
