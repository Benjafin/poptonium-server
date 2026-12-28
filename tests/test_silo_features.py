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
    assert top["MediaContainer"]["totalSize"] == 2
    filtered = await gw.plex_get_as(s, "/library/sections/10/all?year>=2000&X-Plex-Container-Size=5",
                                    {"sort": "year:desc"})
    assert [m["year"] for m in filtered["MediaContainer"]["Metadata"]] == [2021]
    assert (await gw.plex_get_as(s, "/library/sections/10/all?director=Wes+Anderson"))["MediaContainer"]["size"] == 2
    assert json.loads(cat.calls.last.request.url.params["groups"])[0]["rules"][0]["value"] == "Wes Anderson"
    assert (await gw.plex_get_as(s, "/library/sections/77/all"))["MediaContainer"]["size"] == 0
    assert (await gw.plex_get_as(s, "/library/metadata/movie-tmdb-1"))["MediaContainer"]["Metadata"][0]["title"] == "Dune"
    kids = await gw.plex_get_as(s, "/library/metadata/series-tvdb-9/children")
    assert kids["MediaContainer"]["Metadata"][0]["type"] == "season"
    respx.get(f"{SILO}/admin/sessions").mock(return_value=httpx.Response(200, json={"items": []}))
    assert (await gw.plex_get_as(s, "/status/sessions"))["MediaContainer"]["size"] == 0
    assert (await gw.plex_get_as(s, "/somewhere/else"))["MediaContainer"]["size"] == 0
    assert (await gw.plex_get_as(s, "/accounts"))["MediaContainer"]["Account"] == []
    assert await gw.plex_get_as(s, "/library/metadata/missing") is None


@respx.mock
async def test_section_top_edges():
    _libs()
    s = await silo.session_for(TOKEN)
    assert await gw.section_query(s, "99", None, [], "-added_at", 5) == []
    assert await gw.section_query(s, "10", "2", [], "-added_at", 5) == []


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


# ---------- every section type resolves from Silo ----------

def test_rule_groups_by_name():
    g = gw.rule_groups({"genre": "Science Fiction|Horror", "director": "Wes Anderson",
                        "country": "Netherlands|BE", "actor": "",
                        "episode.originallyAvailableAt>": "=2025-12-01"})
    assert g[0] == {"match": "any", "rules": [
        {"field": "genre", "op": "is", "value": "Science Fiction"},
        {"field": "genre", "op": "is", "value": "Sci-Fi & Fantasy"},
        {"field": "genre", "op": "is", "value": "Horror"}]}
    assert g[1]["rules"] == [{"field": "director", "op": "is", "value": "Wes Anderson"}]
    assert [r["value"] for r in g[2]["rules"]] == ["NL", "BE"]
    assert g[3] == {"match": "all", "rules": [{"field": "last_air_date", "op": "gt", "value": "2025-12-01"}]}


def test_genre_post_filter_understands_combined_names():
    assert section_resolve._genre_keys("Sci-Fi & Fantasy") == {"science fiction", "fantasy"}
    assert section_resolve._genre_keys("Horror") == {"horror"}


@respx.mock
async def test_filter_sections_send_tag_names_to_silo():
    _libs()
    cat = respx.get(f"{SILO}/catalog").mock(return_value=httpx.Response(200, json={"items": [
        dict(MOVIE, genres=["Science Fiction", "Drama"]), dict(SERIES, genres=["Sci-Fi & Fantasy"])]}))
    await _add_section("{genre}", "filter", {"library_sections": ["10", "20"], "sort": "rating:desc", "limit": 5,
                                             "genres": [{"id": "113", "title": "Science Fiction"}]})
    await _add_section("Bale", "filter", {"library_sections": ["10"], "limit": 5,
                                          "actors": [{"id": "1", "title": "Christian Bale"}],
                                          "countries": [{"id": "6425", "title": "Netherlands"}]})
    async with client_for(sections.router) as ac:
        r = await ac.get("/sections/resolved", headers=auth())
    by_title = {s["title"]: s for s in r.json()["sections"]}
    assert {i["rating_key"] for i in by_title["Science Fiction"]["items"]} == {"movie-tmdb-1", "series-tvdb-9"}
    sent = [json.loads(c.request.url.params["groups"]) for c in cat.calls]
    assert sent[0][0]["rules"][0] == {"field": "genre", "op": "is", "value": "Science Fiction"}
    assert cat.calls[0].request.url.params["sort"] == "-rating_tmdb"
    bale = next(g for g in sent if any(r["field"] == "actor" for grp in g for r in grp["rules"]))
    assert {"field": "country", "op": "is", "value": "NL"} in [r for grp in bale for r in grp["rules"]]
    assert len(by_title["Bale"]["items"]) == 2  # no Plex-style primary-country post-filter


@respx.mock
async def test_collection_section_matches_silo_collection_by_title():
    respx.get(f"{SILO}/collections/server").mock(return_value=httpx.Response(200, json={"libraries": [
        {"library_id": "1", "collections": [{"id": "77", "title": "Ben’s Recommendations"}]}]}))
    items = respx.get(f"{SILO}/catalog", params={"source": "library_collection"}).mock(
        return_value=httpx.Response(200, json={"items": [MOVIE, SERIES]}))
    await _add_section("Recommendations", "plex_collection",
                       {"collection_keys": [{"key": "71", "title": "Ben's Recommendations"}], "limit": 10})
    await _add_section("Missing", "plex_collection", {"collection_keys": [{"key": "9", "title": "Nope"}]})
    async with client_for(sections.router) as ac:
        r = await ac.get("/sections/resolved", headers=auth())
    by_title = {s["title"]: s for s in r.json()["sections"]}
    assert len(by_title["Recommendations"]["items"]) == 2 and by_title["Missing"]["items"] == []
    assert items.calls[0].request.url.params["collection_id"] == "77"


@respx.mock
async def test_sessions_and_history_sections_from_silo():
    respx.get(f"{SILO}/admin/sessions").mock(return_value=httpx.Response(200, json={"items": [
        {"media_item_id": "episode-tvdb-9-1-2", "profile_name": "Kid", "client_label": "iPhone",
         "is_paused": True, "position_seconds": 61, "file_duration": 2640}]}))
    respx.get(f"{SILO}/catalog/items/episode-tvdb-9-1-2").mock(return_value=httpx.Response(200, json=EPISODE))
    respx.get(f"{SILO}/catalog/series/series-tvdb-9/seasons").mock(return_value=httpx.Response(200, json={"items": []}))
    respx.get(f"{SILO}/catalog/items/series-tvdb-9").mock(return_value=httpx.Response(200, json=SERIES))
    respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(return_value=httpx.Response(200, json=MOVIE))
    respx.get(f"{SILO}/admin/playback-history").mock(return_value=httpx.Response(200, json={"items": [
        {"media_item_id": "movie-tmdb-1", "profile_id": "p2", "profile_name": "Kid",
         "ended_at": "2026-12-27T10:00:00Z", "completed": True}]}))
    respx.get(f"{SILO}/history").mock(return_value=httpx.Response(200, json={"items": [
        {"content_id": "series-tvdb-9", "watch": {"media_item_id": "episode-tvdb-9-1-2",
                                                  "watched_at": "2026-12-28T10:00:00Z", "completed": True}},
        {"content_id": "movie-tmdb-1", "watch": {"media_item_id": "movie-tmdb-1", "completed": False}}]}))
    await _add_section("Who's watching", "sessions", {})
    await _add_section("Recently watched", "history", {"limit": 10})
    async with client_for(sections.router) as ac:
        r = await ac.get("/sections/resolved", headers=auth())
    by_title = {s["title"]: s for s in r.json()["sections"]}
    live = by_title["Who's watching"]["items"][0]
    assert live["user_title"] == "Kid" and live["player"] == "iPhone" and live["player_state"] == "paused"
    assert live["view_offset"] == 61000 and live["title"] == "Show" and live["episode_label"] == "S1·E2 · Two"
    hist = by_title["Recently watched"]["items"]
    assert [h["rating_key"] for h in hist] == ["series-tvdb-9", "movie-tmdb-1"]  # newest first, episodes as shows
    assert hist[0]["user_title"] == "Ann" and hist[1]["user_title"] == "Kid"


@respx.mock
async def test_sessions_fall_back_to_household_then_nothing():
    respx.get(f"{SILO}/admin/sessions").mock(return_value=httpx.Response(403))
    respx.get(f"{SILO}/profiles/household/sessions").mock(return_value=httpx.Response(403))
    respx.get(f"{SILO}/admin/playback-history").mock(return_value=httpx.Response(403))
    respx.get(f"{SILO}/history").mock(return_value=httpx.Response(200, json={"items": []}))
    s = await silo.session_for(TOKEN)
    assert await gw.live_sessions(s) == []
    assert await gw.watch_history(s, 10, None) == []


@respx.mock
async def test_history_pages_on_and_leaves_out_manual_marks():
    """Silo pages history in short windows; marks made with "mark as watched" are not
    plays (Plex's history leaves them out too), so the shelf skips them and reads on."""
    respx.get(f"{SILO}/admin/playback-history").mock(return_value=httpx.Response(403))
    respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(return_value=httpx.Response(200, json=MOVIE))
    respx.get(f"{SILO}/catalog/items/movie-tmdb-2").mock(return_value=httpx.Response(200, json=dict(MOVIE, content_id="movie-tmdb-2", title="Old")))
    route = respx.get(f"{SILO}/history").mock(side_effect=[
        httpx.Response(200, json={"items": [
            {"content_id": "movie-tmdb-9", "watch": {"media_item_id": "movie-tmdb-9", "source": "manual",
                                                     "watched_at": "2026-12-28T12:48:00Z", "completed": True}}],
            "page": {"next_cursor": "c2", "has_more": True}}),
        httpx.Response(200, json={"items": [
            {"content_id": "movie-tmdb-1", "watch": {"media_item_id": "movie-tmdb-1", "source": "import",
                                                     "watched_at": "2026-12-25T19:27:00Z", "completed": True}},
            {"content_id": "movie-tmdb-2", "watch": {"media_item_id": "movie-tmdb-2", "source": "playback",
                                                     "watched_at": "2026-12-20T10:00:00Z", "completed": True}}],
            "page": {"has_more": False}}),
    ])
    s = await silo.session_for(TOKEN)
    out = await gw.watch_history(s, 10, None)
    assert [m["ratingKey"] for m in out] == ["movie-tmdb-1", "movie-tmdb-2"]
    assert route.calls[1].request.url.params["cursor"] == "c2"


@respx.mock
async def test_history_leaves_out_plays_that_skipped_to_the_end():
    """A Silo play counts only when at least half the runtime played: a quick test that
    seeked to the end is "completed" with seconds played."""
    respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(return_value=httpx.Response(200, json=MOVIE))
    respx.get(f"{SILO}/catalog/items/movie-tmdb-2").mock(return_value=httpx.Response(200, json=dict(MOVIE, content_id="movie-tmdb-2")))
    respx.get(f"{SILO}/catalog/items/movie-tmdb-3").mock(return_value=httpx.Response(200, json=dict(MOVIE, content_id="movie-tmdb-3")))
    respx.get(f"{SILO}/catalog/items/movie-tmdb-4").mock(return_value=httpx.Response(200, json=dict(MOVIE, content_id="movie-tmdb-4")))

    def admin_history(request):
        item = request.url.params.get("media_item_id")
        if item == "movie-tmdb-3":  # the own-history play below: 65 s of 2498 s
            return httpx.Response(200, json={"items": [{"media_item_id": item, "ended_at": "2026-12-26T12:25:21Z",
                                                        "played_seconds": 64.7, "duration_seconds": 2498}]})
        if item == "movie-tmdb-4":
            return httpx.Response(200, json={"items": []})  # no admin record: counts
        return httpx.Response(200, json={"items": [
            {"media_item_id": "movie-tmdb-1", "profile_id": "p2", "profile_name": "Kid",
             "ended_at": "2026-12-27T10:00:00Z", "played_seconds": 11.8, "duration_seconds": 2660},
            {"media_item_id": "movie-tmdb-2", "profile_id": "p2", "profile_name": "Kid",
             "ended_at": "2026-12-26T10:00:00Z", "played_seconds": 2500, "duration_seconds": 2660}]})
    respx.get(f"{SILO}/admin/playback-history").mock(side_effect=admin_history)
    respx.get(f"{SILO}/history").mock(return_value=httpx.Response(200, json={"items": [
        {"content_id": "movie-tmdb-3", "watch": {"media_item_id": "movie-tmdb-3", "source": "playback",
                                                 "watched_at": "2026-12-26T12:25:20Z", "completed": True}},
        {"content_id": "movie-tmdb-4", "watch": {"media_item_id": "movie-tmdb-4", "source": "playback",
                                                 "watched_at": "2026-12-25T12:00:00Z", "completed": True}}]}))
    s = await silo.session_for(TOKEN)
    out = await gw.watch_history(s, 10, None)
    assert [m["ratingKey"] for m in out] == ["movie-tmdb-2", "movie-tmdb-4"]
    assert gw.watched_enough({"played_seconds": None, "duration_seconds": 100})
    assert gw.watched_enough({"played_seconds": 50, "duration_seconds": 100})
    assert not gw.watched_enough({"played_seconds": 49, "duration_seconds": 100})
