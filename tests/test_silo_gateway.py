"""The Silo gateway's browse surface: Plex shapes built from Silo answers."""

import json

import httpx
import pytest
import respx

from app import silo
from app import silo_gateway as gw
from app import silo_map as sm
from app.config import settings
from tests.silo_helpers import PROFILE, SILO, TOKEN, auth, client_for, make_session, silo_on  # noqa: F401

pytestmark = pytest.mark.usefixtures("silo_on")

ART = "/api/v2/artwork/tmdb/movies/1/poster/w500.abc.webp?exp=1&sig=x"

MOVIE = {
    "content_id": "movie-tmdb-1", "type": "movie", "title": "Dune", "year": 2021,
    "runtime": 155, "genres": ["Science Fiction"], "studios": ["Legendary"],
    "content_rating": "PG-13", "imdb_id": "tt1160419", "tmdb_id": "438631",
    "overview": "Sand.", "release_date": "2021-10-22", "added_at": "2026-12-01T10:00:00Z",
    "poster_url": ART, "backdrop_url": "/api/v2/artwork/b.webp?sig=1",
    "logo_url": "/api/v2/artwork/l.webp?sig=1", "rating_tmdb": 7.79,
    "position_seconds": 600, "user_state": {"played": False},
}

VERSION = {
    "file_id": "42", "file_name": "Dune.mkv", "resolution": "2160p", "codec_video": "hevc",
    "codec_audio": "truehd", "hdr": True, "container": "mkv", "file_size": 10, "duration": 9300,
    "bitrate": 40000, "effective_audio_track_index": 1,
    "video_tracks": [{"codec": "hevc", "width": 3840, "height": 2160, "bit_depth": 10,
                      "profile": "Main 10", "level": 153, "frame_rate": "23.976",
                      "video_range_type": "DOVI", "dv_profile": 8, "pixel_format": "yuv420p10le",
                      "color_transfer": "smpte2084"}],
    "audio_tracks": [{"language": "en", "codec": "truehd", "channels": 8, "default": True},
                     {"language": "nl", "codec": "eac3", "channels": 6}],
    "subtitle_tracks": [
        {"index": 4, "language": "en", "codec": "subrip", "forced": False, "external": False},
        {"index": 3, "language": "en", "codec": "hdmv_pgs_subtitle", "forced": True, "external": False},
        {"index": 9, "language": "nl", "codec": "srt", "external": True, "hearing_impaired": True},
    ],
}

DETAIL = dict(MOVIE, versions=[VERSION], tagline="Fear", original_title="Dune",
              cast=[{"name": "Timothee", "character": "Paul", "person_id": "158065487622741428",
                     "photo_url": "https://image.tmdb.org/x.jpg"}],
              crew=[{"name": "Denis", "job": "Director"}, {"name": "Jon", "job": "Screenplay"}],
              countries=["US"])

SERIES = {"content_id": "series-tvdb-9", "type": "series", "title": "Show", "year": 2020,
          "tvdb_id": "9", "poster_url": ART, "backdrop_url": "/api/v2/artwork/sb.webp",
          "user_state": {"played": False, "watched_count": 1, "unplayed_count": 3},
          "play_content_id": "episode-tvdb-9-1-2"}

EPISODE = {"content_id": "episode-tvdb-9-1-2", "type": "episode", "title": "Two",
           "series_id": "series-tvdb-9", "series_title": "Show", "season_number": 1,
           "episode_number": 2, "runtime": 44, "still_url": "/api/v2/artwork/st.webp",
           "versions": [dict(VERSION, file_id="77")], "user_data": {"position_seconds": 30}}


def _libs():
    return respx.get(f"{SILO}/user/libraries").mock(return_value=httpx.Response(200, json={"items": [
        {"id": "1", "name": "Films", "type": "movies"}, {"id": "2", "name": "TV", "type": "series"},
        {"id": "3", "name": "Books", "type": "audiobooks"}]}))


@pytest.fixture(autouse=True)
async def _session():
    await make_session()


# ---------- pure mapping ----------

def test_stream_ids_round_trip_and_fold():
    assert sm.stream_id("42", "audio", 1) == 42011
    assert sm.decode_stream_id(42011) == ("42", "audio", 1)
    assert sm.decode_stream_id(42203) == ("42", "subtitle", 3)
    assert sm.decode_stream_id(42000) == ("42", "video", 0)
    assert sm.decode_stream_id("x") is None and sm.decode_stream_id(0) is None
    big = sm.stream_id("5000000", "subtitle", 2)
    assert 2**30 <= big < 2**31
    assert sm.decode_stream_id(big) == ("5000000", "subtitle", 2)
    assert sm.stream_id("5000000", "subtitle", 2) == big
    assert sm.decode_stream_id(2**30 + 12345) in (None, sm.folded.get(2**30 + 12345))


async def test_folded_ids_survive_a_restart():
    big = sm.stream_id("6000000", "audio", 1)
    await gw.save_folds()
    sm.folded.pop(big)
    assert await gw.decode_stream(big) == ("6000000", "audio", 1)
    assert await gw.decode_stream(2**30 + 7) is None
    assert await gw.decode_stream("nope") is None
    assert await gw.decode_stream(-5) is None


def test_movie_metadata_shape():
    m = sm.metadata(DETAIL, detail=True, library_id="1", picks={"42": (0, 2)})
    assert m["ratingKey"] == "movie-tmdb-1" and isinstance(m["ratingKey"], str)
    assert m["key"] == "/library/metadata/movie-tmdb-1"
    assert m["type"] == "movie" and m["librarySectionID"] == "1"
    assert m["thumb"] == "/library/metadata/movie-tmdb-1/poster_url/0"
    assert sm.art_seen[("movie-tmdb-1", "poster_url")][0][0] == ART
    assert m["Guid"] == [{"id": "imdb://tt1160419"}, {"id": "tmdb://438631"}]
    assert m["duration"] == 9300000 and m["viewOffset"] == 600000
    assert m["addedAt"] == 1796119200
    assert m["Director"] == [{"tag": "Denis"}] and m["Writer"] == [{"tag": "Jon"}]
    assert m["Role"][0]["id"] < 2**31 and m["Role"][0]["thumb"].startswith("https://")
    assert {"type": "clearLogo", "url": "/library/metadata/movie-tmdb-1/logo_url/0"} in m["Image"]
    media = m["Media"][0]
    assert media["id"] == 42 and media["videoResolution"] == "4k" and media["selected"] is True
    part = media["Part"][0]
    assert part["id"] == 42 and part["key"] == "/library/parts/42/file.mkv"
    by_id = {s["id"]: s for s in part["Stream"]}
    video = by_id[42000]
    assert video["streamType"] == 1 and video["DOVIPresent"] is True and video["chromaSubsampling"] == "4:2:0"
    assert by_id[42010]["selected"] is True and by_id[42011]["selected"] is False
    assert by_id[42010]["languageCode"] == "eng"
    # Combined subtitle ordinals: the external first, then embedded by stream index.
    ext, pgs, srt = by_id[42200], by_id[42201], by_id[42202]
    assert ext["key"] == "/library/streams/42200" and "index" not in ext
    assert pgs["codec"] == "pgs" and pgs["index"] == 3 and pgs["forced"] is True
    assert srt["codec"] == "srt" and srt["selected"] is True and "key" not in srt
    for s in part["Stream"]:
        for flag in ("selected", "default", "forced"):
            if flag in s:
                assert isinstance(s[flag], bool)
    # Picks applied: audio ordinal 0 selected.
    assert sm.metadata(DETAIL, picks={"42": (0, -1)})["Media"][0]["Part"][0]["Stream"][1]["selected"] is True


def test_effective_audio_when_no_pick():
    streams = sm.streams_for(VERSION)
    audio = [s for s in streams if s["streamType"] == 2]
    assert [a["selected"] for a in audio] == [False, True]
    assert not any(s.get("selected") for s in streams if s["streamType"] == 3)


def test_series_season_episode_shapes():
    show = sm.metadata(SERIES)
    assert show["type"] == "show" and show["key"].endswith("/children")
    assert show["leafCount"] == 4 and show["viewedLeafCount"] == 1 and "Media" not in show
    season = sm.metadata({"content_id": "s1", "type": "season", "season_number": 1, "episode_count": 3,
                          "user_data": {"played": True}}, series=SERIES)
    assert season["index"] == 1 and season["parentRatingKey"] == "series-tvdb-9"
    assert season["leafCount"] == 3 and season["viewedLeafCount"] == 3
    ep = sm.metadata(EPISODE, season_key="s1")
    assert ep["type"] == "episode" and ep["index"] == 2 and ep["parentIndex"] == 1
    assert ep["grandparentRatingKey"] == "series-tvdb-9" and ep["parentRatingKey"] == "s1"
    assert ep["thumb"] == "/library/metadata/episode-tvdb-9-1-2/still_url/0" and ep["viewOffset"] == 30000
    rewatch = sm.metadata(dict(MOVIE, user_state={"played": True}, position_seconds=1200))
    assert rewatch["viewCount"] == 1 and rewatch["viewOffset"] == 1200000  # both, like Plex
    card = sm.metadata({"content_id": "e", "episode_number": 1, "season_number": 1, "title": "E",
                        "files": [{"file_id": "5", "container": "mp4", "resolution": "720p"}],
                        "user_data": {"played": True}})
    assert card["type"] == "episode" and card["viewCount"] == 1
    assert card["Media"][0]["Part"][0]["key"] == "/library/parts/5/file.mp4"


def test_language_and_misc_helpers():
    assert sm.lang_fields("en-US") == {"language": "English", "languageCode": "eng", "languageTag": "en-US"}
    assert sm.lang_fields("dut")["languageCode"] == "nld"  # the form Plex uses
    assert sm.lang_fields("und") == {} and sm.lang_fields(None) == {}
    assert sm.lang_fields("xx")["languageCode"] == "xx"
    assert sm.to_iso1("eng") == "en" and sm.to_iso1("dut") == "nl" and sm.to_iso1(None) is None
    assert sm.art_ref(None, "x", "poster_url") is None
    assert sm.art_ref("https://image.tmdb.org/x.jpg", "x", "poster_url") == "https://image.tmdb.org/x.jpg"
    assert sm.art_width("/api/v2/artwork/a/original.abcdef01.webp") == 100000 and sm.art_width("x") == 0
    assert sm.art_path(None) is None and sm.art_path("https://x/y.jpg") == "https://x/y.jpg"
    assert sm.art_path("/api/v2/profile-avatars/a") == "/silo-api/profile-avatars/a"
    assert sm.epoch("bad") is None and sm.epoch(None) is None
    assert sm._resolution("480p") == "480" and sm._resolution("360p") == "sd" and sm._resolution(None) is None
    assert sm._float("x") is None and sm._chroma("rgb24") is None and sm._chroma(None) is None
    assert sm._aspect(None, 1) is None and sm._small_id("abc") > 0


# ---------- endpoints ----------

async def test_identity_is_public_and_root_needs_token():
    async with client_for(gw.router) as ac:
        ident = await ac.get("/silo/identity")
        root = await ac.get("/silo/", headers=auth())
        anon = await ac.get("/silo/")
    assert ident.json()["MediaContainer"]["machineIdentifier"] == "srv-1"
    assert root.json()["MediaContainer"]["friendlyName"] == "Test Silo"
    assert anon.status_code == 401


async def test_identity_when_off(monkeypatch):
    monkeypatch.setitem(settings._values, "SILO_URL", "")
    async with client_for(gw.router) as ac:
        assert (await ac.get("/silo/identity")).status_code == 404
        assert (await ac.get("/silo/art/x")).status_code == 404
        assert (await ac.get("/silo/photo/:/transcode?url=/art/x")).status_code == 404


@respx.mock
async def test_sections():
    _libs()
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/library/sections", headers=auth())
    dirs = r.json()["MediaContainer"]["Directory"]
    assert [(d["key"], d["type"], d["title"]) for d in dirs] == [("1", "movie", "Films"), ("2", "show", "TV")]


@respx.mock
async def test_section_all_pages_sorts_filters_and_windows():
    _libs()
    older = dict(MOVIE, content_id="movie-tmdb-2", title="The Arrival", year=2016,
                 added_at="2026-01-01T00:00:00Z", user_state={"played": True})
    newer = dict(MOVIE, content_id="movie-tmdb-3", title="Blade", year=2024, added_at="2026-12-20T00:00:00Z")
    cat = respx.get(f"{SILO}/catalog").mock(side_effect=[
        httpx.Response(200, json={"items": [MOVIE, older], "page": {"next_cursor": "c2", "has_more": True}}),
        httpx.Response(200, json={"items": [newer], "page": {"has_more": False}}),
    ])
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/library/sections/1/all", params={"sort": "addedAt:desc", "includeGuids": 1},
                         headers=auth())
        titles = await ac.get("/silo/library/sections/1/all", params={"sort": "titleSort"}, headers=auth())
        unwatched = await ac.get("/silo/library/sections/1/all", params={"unwatched": "1"}, headers=auth())
        years = await ac.get("/silo/library/sections/1/all?year>=2020", headers=auth())
        window = await ac.get("/silo/library/sections/1/all", params={"sort": "year:desc"},
                              headers=dict(auth(), **{"X-Plex-Container-Start": "1", "X-Plex-Container-Size": "1"}))
    mc = r.json()["MediaContainer"]
    assert [m["ratingKey"] for m in mc["Metadata"]] == ["movie-tmdb-3", "movie-tmdb-1", "movie-tmdb-2"]
    assert mc["totalSize"] == 3
    assert "summary" not in mc["Metadata"][0]  # listings are trimmed like /plex
    assert cat.call_count == 2  # the second listing came from the short cache
    assert cat.calls[0].request.url.params["type"] == "movie"
    assert cat.calls[1].request.url.params["cursor"] == "c2"
    assert [m["title"] for m in titles.json()["MediaContainer"]["Metadata"]] == ["The Arrival", "Blade", "Dune"]
    assert len(unwatched.json()["MediaContainer"]["Metadata"]) == 2
    assert {m["year"] for m in years.json()["MediaContainer"]["Metadata"]} == {2021, 2024}
    w = window.json()["MediaContainer"]
    assert [m["year"] for m in w["Metadata"]] == [2021] and w["offset"] == 1 and w["totalSize"] == 3


@respx.mock
async def test_section_all_genre_actor_episodes_and_unknown():
    _libs()
    cat = respx.get(f"{SILO}/catalog").mock(return_value=httpx.Response(200, json={"items": [EPISODE]}))
    async with client_for(gw.router) as ac:
        g = await ac.get("/silo/library/sections/2/all", params={"genre": "Drama", "type": "4"}, headers=auth())
        a = await ac.get("/silo/library/sections/0/all", params={"actor": "99"}, headers=auth())
        missing = await ac.get("/silo/library/sections/9/all", headers=auth())
        wrong_type = await ac.get("/silo/library/sections/1/all", params={"type": "2"}, headers=auth())
    assert cat.calls[0].request.url.params["genre"] == "Drama"
    assert cat.calls[0].request.url.params["type"] == "episode"
    assert g.json()["MediaContainer"]["Metadata"][0]["type"] == "episode"
    person_calls = [c for c in cat.calls if c.request.url.params.get("source") == "person"]
    assert {c.request.url.params["library_id"] for c in person_calls} == {"1", "2"}
    assert a.status_code == 200
    assert missing.status_code == 404
    assert wrong_type.json()["MediaContainer"]["size"] == 0


def test_filter_and_sort_helpers():
    metas = [{"title": "A", "addedAt": 100, "year": 2000, "viewCount": 1, "type": "movie"},
             {"title": "B", "year": 2010, "type": "show", "leafCount": 2, "viewedLeafCount": 2},
             {"title": "C", "addedAt": 10**10, "year": 2020, "type": "show", "leafCount": 2, "viewedLeafCount": 1}]
    assert [m["title"] for m in gw._apply_filters(metas, [("addedAt>>", "=-30d")])] == ["C"]
    assert [m["title"] for m in gw._apply_filters(metas, [("year<", "=2010")])] == ["A", "B"]
    assert [m["title"] for m in gw._apply_filters(metas, [("year!", "=2010")])] == ["A", "C"]
    assert [m["title"] for m in gw._apply_filters(metas, [("year", "2000,2020")])] == ["A", "C"]
    assert [m["title"] for m in gw._apply_filters(metas, [("unwatched", "1")])] == ["C"]
    assert gw._apply_filters(metas, [("bogus", "1"), ("year>", "=x"), ("%%", "1")]) == metas
    assert [m["title"] for m in gw._sort(metas, "addedAt:asc")] == ["A", "C", "B"]
    assert len(gw._sort(metas, "random")) == 3 and gw._sort(metas, None) == metas
    assert gw._relative_time("abc") is None and gw._relative_time("5") == 5.0
    assert gw._num("2020-01-02") == 20200102.0


@respx.mock
async def test_section_all_mdblist_sort(monkeypatch):
    _libs()
    respx.get(f"{SILO}/catalog").mock(return_value=httpx.Response(200, json={
        "items": [MOVIE, dict(MOVIE, content_id="movie-tmdb-2", tmdb_id="2")]}))

    async def fake_enrich(data):
        for m in data["MediaContainer"]["Metadata"]:
            m["mdblistRating"] = 90 if m["ratingKey"] == "movie-tmdb-2" else 50
    monkeypatch.setattr(gw, "_enrich_media_container", fake_enrich)
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/library/sections/1/all", params={"sort": "mdblistRating:desc"}, headers=auth())
    assert [m["ratingKey"] for m in r.json()["MediaContainer"]["Metadata"]] == ["movie-tmdb-2", "movie-tmdb-1"]


@respx.mock
async def test_listing_survives_enrichment_failure(monkeypatch):
    _libs()
    respx.get(f"{SILO}/catalog").mock(return_value=httpx.Response(200, json={"items": [MOVIE]}))

    async def boom(data):
        raise RuntimeError("x")
    monkeypatch.setattr(gw, "_enrich_media_container", boom)
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/library/sections/1/all", headers=auth())
    assert r.json()["MediaContainer"]["size"] == 1


@respx.mock
async def test_genres_and_collections():
    _libs()
    respx.get(f"{SILO}/catalog/filters").mock(return_value=httpx.Response(200, json={"genres": ["Drama", "Sci-Fi & Fantasy"]}))
    respx.get(f"{SILO}/library/1/collections").mock(return_value=httpx.Response(200, json={"items": [
        {"id": "5", "name": "Bond", "poster_url": ART, "item_count": 25}]}))
    respx.get(f"{SILO}/library/1/collections/5/items").mock(return_value=httpx.Response(200, json={"items": [MOVIE]}))
    respx.get(f"{SILO}/library/2/collections/6/items").mock(return_value=httpx.Response(404))
    respx.get(f"{SILO}/library/1/collections/6/items").mock(return_value=httpx.Response(404))
    async with client_for(gw.router) as ac:
        g = await ac.get("/silo/library/sections/1/genre", headers=auth())
        all_g = await ac.get("/silo/library/sections/0/genre", headers=auth())
        c = await ac.get("/silo/library/sections/1/collections", headers=auth())
        items = await ac.get("/silo/library/collections/collection-5/children", headers=auth())
        via_meta = await ac.get("/silo/library/metadata/collection-5/children", headers=auth())
        meta = await ac.get("/silo/library/metadata/collection-5", headers=auth())
        gone = await ac.get("/silo/library/collections/collection-6/children", headers=auth())
    d = g.json()["MediaContainer"]["Directory"]
    assert d[1] == {"key": "Sci-Fi & Fantasy", "title": "Sci-Fi & Fantasy",
                    "fastKey": "/library/sections/1/all?genre=Sci-Fi%20%26%20Fantasy"}
    assert "library_id" not in respx.calls[-1].request.url.params or all_g.status_code == 200
    coll = c.json()["MediaContainer"]["Metadata"][0]
    assert coll["ratingKey"] == "collection-5" and coll["childCount"] == 25
    assert items.json()["MediaContainer"]["Metadata"][0]["ratingKey"] == "movie-tmdb-1"
    assert via_meta.json()["MediaContainer"]["size"] == 1
    assert meta.json()["MediaContainer"]["Metadata"][0]["type"] == "collection"
    assert gone.status_code == 404


@respx.mock
async def test_collection_items_raise_other_errors():
    _libs()
    respx.get(f"{SILO}/library/1/collections/5/items").mock(return_value=httpx.Response(403))
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/library/collections/collection-5/children", headers=auth())
    assert r.status_code == 403


@respx.mock
async def test_movie_detail():
    respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(return_value=httpx.Response(200, json=DETAIL))
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/library/metadata/movie-tmdb-1", params={"includeGuids": 1}, headers=auth())
    m = r.json()["MediaContainer"]["Metadata"][0]
    assert m["summary"] == "Sand." and m["Media"][0]["Part"][0]["Stream"]


@respx.mock
async def test_episode_detail_finds_its_season():
    respx.get(f"{SILO}/catalog/items/episode-tvdb-9-1-2").mock(return_value=httpx.Response(200, json=EPISODE))
    respx.get(f"{SILO}/catalog/series/series-tvdb-9/seasons").mock(return_value=httpx.Response(200, json={"items": [
        {"content_id": "season-tvdb-9-0", "season_number": 0},
        {"content_id": "season-tvdb-9-1", "season_number": 1}]}))
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/library/metadata/episode-tvdb-9-1-2", headers=auth())
    m = r.json()["MediaContainer"]["Metadata"][0]
    assert m["parentRatingKey"] == "season-tvdb-9-1" and m["Media"][0]["id"] == 77


@respx.mock
async def test_season_lookup_failure_leaves_parent_empty():
    respx.get(f"{SILO}/catalog/series/x/seasons").mock(return_value=httpx.Response(500))
    s = await make_session(token="psg_two")
    assert await gw.season_key_for(s, "x", 1) is None


@respx.mock
async def test_show_detail_with_on_deck():
    respx.get(f"{SILO}/catalog/items/series-tvdb-9").mock(return_value=httpx.Response(200, json=SERIES))
    respx.get(f"{SILO}/catalog/series/series-tvdb-9/seasons").mock(return_value=httpx.Response(200, json={"items": [
        {"content_id": "s0", "season_number": 0}, {"content_id": "s1", "season_number": 1},
        {"content_id": "s2", "season_number": 2}]}))
    respx.get(f"{SILO}/catalog/items/episode-tvdb-9-1-2").mock(return_value=httpx.Response(200, json=EPISODE))
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/library/metadata/series-tvdb-9", params={"includeOnDeck": 1}, headers=auth())
        plain = await ac.get("/silo/library/metadata/series-tvdb-9", headers=auth())
    m = r.json()["MediaContainer"]["Metadata"][0]
    assert m["childCount"] == 2
    assert m["OnDeck"]["Metadata"]["ratingKey"] == "episode-tvdb-9-1-2"  # a single object, not a list
    assert "OnDeck" not in plain.json()["MediaContainer"]["Metadata"][0]


@respx.mock
async def test_show_detail_tolerates_missing_parts():
    respx.get(f"{SILO}/catalog/items/series-tvdb-9").mock(return_value=httpx.Response(200, json=SERIES))
    respx.get(f"{SILO}/catalog/series/series-tvdb-9/seasons").mock(return_value=httpx.Response(500))
    respx.get(f"{SILO}/catalog/items/episode-tvdb-9-1-2").mock(return_value=httpx.Response(404))
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/library/metadata/series-tvdb-9", params={"includeOnDeck": 1}, headers=auth())
    m = r.json()["MediaContainer"]["Metadata"][0]
    assert "childCount" not in m and "OnDeck" not in m


@respx.mock
async def test_children_of_show_season_and_other():
    respx.get(f"{SILO}/catalog/items/series-tvdb-9").mock(return_value=httpx.Response(200, json=SERIES))
    respx.get(f"{SILO}/catalog/series/series-tvdb-9/seasons").mock(return_value=httpx.Response(200, json={"items": [
        {"content_id": "s1", "season_number": 1, "title": "Season 1", "episode_count": 2,
         "user_data": {"watched_count": 1, "unplayed_count": 1}}]}))
    respx.get(f"{SILO}/catalog/items/s1").mock(return_value=httpx.Response(200, json={
        "content_id": "s1", "type": "season", "series_id": "series-tvdb-9", "series_title": "Show",
        "season_number": 1, "poster_url": "/api/v2/artwork/sp.webp"}))
    respx.get(f"{SILO}/catalog/items/s1/episodes").mock(return_value=httpx.Response(200, json={"items": [
        dict(EPISODE, episode_number=3, content_id="e3"), dict(EPISODE, episode_number=1, content_id="e1")]}))
    respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(return_value=httpx.Response(200, json=MOVIE))
    async with client_for(gw.router) as ac:
        seasons = await ac.get("/silo/library/metadata/series-tvdb-9/children", headers=auth())
        eps = await ac.get("/silo/library/metadata/s1/children", headers=auth())
        none = await ac.get("/silo/library/metadata/movie-tmdb-1/children", headers=auth())
    s = seasons.json()["MediaContainer"]["Metadata"][0]
    assert s["type"] == "season" and s["parentRatingKey"] == "series-tvdb-9" and s["leafCount"] == 2
    e = eps.json()["MediaContainer"]["Metadata"]
    assert [x["index"] for x in e] == [1, 3]
    assert e[0]["parentRatingKey"] == "s1" and e[0]["grandparentRatingKey"] == "series-tvdb-9"
    assert e[0]["grandparentThumb"] == "/library/metadata/series-tvdb-9/poster_url/0"
    assert none.json()["MediaContainer"]["size"] == 0


@respx.mock
async def test_on_deck_and_search():
    respx.get(f"{SILO}/home/sections").mock(return_value=httpx.Response(200, json={"sections": [
        {"section_type": "trending", "items": [MOVIE]},
        {"section_type": "continue_watching", "items": [MOVIE, EPISODE]}]}))
    respx.get(f"{SILO}/catalog").mock(return_value=httpx.Response(200, json={"items": [MOVIE, SERIES]}))
    respx.get(f"{SILO}/catalog/people").mock(return_value=httpx.Response(200, json={"items": [
        {"id": "158065487622741428", "name": "Timothee", "photo_url": "https://image.tmdb.org/p.jpg"}]}))
    async with client_for(gw.router) as ac:
        deck = await ac.get("/silo/library/onDeck", headers=auth())
        hubs = await ac.get("/silo/hubs/search", params={"query": "du", "limit": 50}, headers=auth())
        empty = await ac.get("/silo/hubs/search", params={"query": " "}, headers=auth())
    assert [m["type"] for m in deck.json()["MediaContainer"]["Metadata"]] == ["movie", "episode"]
    h = hubs.json()["MediaContainer"]["Hub"]
    assert [x["type"] for x in h] == ["movie", "show", "actor"]
    actor = h[2]["Directory"][0]
    assert isinstance(actor["id"], int) and actor["id"] < 2**31
    assert actor["key"] == "/library/sections/0/all?actor=158065487622741428"
    assert empty.json()["MediaContainer"]["Hub"] == []


@respx.mock
async def test_on_deck_without_continue_watching():
    respx.get(f"{SILO}/home/sections").mock(return_value=httpx.Response(200, json={"sections": []}))
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/library/onDeck", headers=auth())
        sessions = await ac.get("/silo/status/sessions", headers=auth())
    assert r.json()["MediaContainer"]["size"] == 0
    assert sessions.json()["MediaContainer"]["size"] == 0


@respx.mock
async def test_scrobble_unscrobble_and_continue_watching():
    w = respx.post(f"{SILO}/watched/movie-tmdb-1").mock(return_value=httpx.Response(204))
    u = respx.delete(f"{SILO}/watched/movie-tmdb-1").mock(return_value=httpx.Response(204))
    p = respx.delete(f"{SILO}/progress/movie-tmdb-1/position").mock(return_value=httpx.Response(404))
    async with client_for(gw.router) as ac:
        a = await ac.get("/silo/:/scrobble", params={"identifier": "com.plexapp.plugins.library",
                                                      "key": "movie-tmdb-1"}, headers=auth())
        b = await ac.put("/silo/:/unscrobble", params={"key": "/library/metadata/movie-tmdb-1"}, headers=auth())
        c = await ac.put("/silo/actions/removeFromContinueWatching", params={"ratingKey": "movie-tmdb-1"},
                         headers=auth())
        bad = await ac.get("/silo/:/scrobble", headers=auth())
    assert a.status_code == b.status_code == c.status_code == 200
    assert w.called and u.called and p.called
    assert w.calls.last.request.headers["X-Profile-Id"] == PROFILE
    assert bad.status_code == 400


@respx.mock
async def test_stream_selection_is_remembered_and_shown():
    respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(return_value=httpx.Response(200, json=DETAIL))
    async with client_for(gw.router) as ac:
        await ac.put("/silo/library/parts/42", params={"allParts": 1, "audioStreamID": 42010,
                                                       "subtitleStreamID": 42202}, headers=auth())
        r = await ac.get("/silo/library/metadata/movie-tmdb-1", headers=auth())
        await ac.put("/silo/library/parts/42", params={"subtitleStreamID": 0}, headers=auth())
    streams = r.json()["MediaContainer"]["Metadata"][0]["Media"][0]["Part"][0]["Stream"]
    sel = {s["id"] for s in streams if s.get("selected")}
    assert sel == {42000, 42010, 42202}
    s = await make_session(token="psg_x2", profile_id="p9")
    assert await gw.pick(s, "42") == {}
    me = await silo.session_for(TOKEN)
    assert await gw.pick(me, "42") == {"audio": 0, "subtitle": -1}  # stored in SQLite


@respx.mock
async def test_art_avatar_and_photo_transcode():
    art = respx.get("http://silo.test/api/v2/artwork/tmdb/p.webp").mock(
        return_value=httpx.Response(200, content=b"img", headers={"content-type": "image/webp"}))
    respx.get("http://silo.test/api/v2/profile-avatars/a").mock(return_value=httpx.Response(200, content=b"av"))
    tmdb = respx.get("https://image.tmdb.org/t/p/x.jpg").mock(return_value=httpx.Response(200, content=b"t"))
    async with client_for(gw.router) as ac:
        a = await ac.get("/silo/art/tmdb/p.webp?exp=1&sig=s")
        p = await ac.get("/silo/photo/:/transcode", params={"url": "/art/tmdb/p.webp?exp=1&sig=s", "width": 300})
        p2 = await ac.get("/silo/photo/:/transcode", params={"url": "/api/v2/artwork/tmdb/p.webp"})
        t = await ac.get("/silo/photo/:/transcode", params={"url": "https://image.tmdb.org/t/p/x.jpg"})
        evil = await ac.get("/silo/photo/:/transcode", params={"url": "http://169.254.169.254/"})
        av = await ac.get("/silo/avatar", params={"u": "/api/v2/profile-avatars/a"}, headers=auth())
        av_bad = await ac.get("/silo/avatar", params={"u": "http://x"})
    assert a.content == b"img" and a.headers["content-type"] == "image/webp"
    assert art.calls[0].request.url.query == b"exp=1&sig=s"
    assert p.content == b"img" and p2.status_code == 200 and t.content == b"t" and tmdb.called
    assert evil.status_code == 404
    assert av.content == b"av" and av_bad.status_code == 404


@respx.mock
async def test_image_fetch_failure():
    respx.get("http://silo.test/api/v2/artwork/x").mock(side_effect=httpx.ConnectError("x"))
    async with client_for(gw.router) as ac:
        r = await ac.get("/silo/art/x")
    assert r.status_code == 502


async def test_plex_only_features_answer_501():
    async with client_for(gw.router) as ac:
        codes = [
            (await ac.get("/silo/library/metadata/1/posters", headers=auth())).status_code,
            (await ac.put("/silo/library/metadata/1/poster", headers=auth())).status_code,
            (await ac.get("/silo/library/metadata/1/subtitles", headers=auth())).status_code,
            (await ac.post("/silo/library/collections", headers=auth())).status_code,
            (await ac.put("/silo/library/collections/c/items", headers=auth())).status_code,
            (await ac.delete("/silo/library/collections/c/items/i", headers=auth())).status_code,
        ]
    assert codes == [501] * 6


@respx.mock
async def test_watchlist():
    respx.get(f"{SILO}/catalog").mock(return_value=httpx.Response(200, json={"items": [MOVIE]}))
    add = respx.put(f"{SILO}/watchlist/movie-tmdb-1").mock(return_value=httpx.Response(204))
    rm = respx.delete(f"{SILO}/watchlist/movie-tmdb-1").mock(return_value=httpx.Response(204))
    async with client_for(gw.router) as ac:
        lst = await ac.get("/silo/watchlist", headers=auth())
        a = await ac.put("/silo/watchlist/movie-tmdb-1", headers=auth())
        d = await ac.delete("/silo/watchlist/movie-tmdb-1", headers=auth())
    assert lst.json()["MediaContainer"]["Metadata"][0]["ratingKey"] == "movie-tmdb-1"
    assert respx.calls[0].request.url.params["source"] == "watchlist"
    assert a.json() == {"ok": True} and d.json() == {"ok": True} and add.called and rm.called


@respx.mock
async def test_account_profile_get_and_put():
    profiles = respx.get(f"{SILO}/profiles").mock(return_value=httpx.Response(200, json={"items": [
        {"id": "other"}, {"id": PROFILE, "subtitle_language": "nl", "subtitle_mode": "always", "language": "en"}]}))
    patch = respx.patch(f"{SILO}/profiles/{PROFILE}").mock(return_value=httpx.Response(200, json={}))
    async with client_for(gw.router) as ac:
        g = await ac.get("/silo/account/profile", headers=auth())
        form = await ac.put("/silo/account/profile", content="defaultSubtitleLanguage=eng&autoSelectSubtitle=0",
                            headers=dict(auth(), **{"content-type": "application/x-www-form-urlencoded"}))
        js = await ac.put("/silo/account/profile", json={"autoSelectSubtitle": 2}, headers=auth())
        bad = await ac.put("/silo/account/profile", content="{oops", headers=dict(auth(), **{"content-type": "application/json"}))
        q = await ac.put("/silo/account/profile", params={"autoSelectSubtitle": "x"}, headers=auth())
    assert g.json() == {"defaultSubtitleLanguage": "nl", "autoSelectSubtitle": 2, "defaultAudioLanguage": "en"}
    assert json.loads(patch.calls[0].request.content) == {"subtitle_language": "en", "subtitle_mode": "off"}
    assert json.loads(patch.calls[1].request.content) == {"subtitle_mode": "always"}
    assert form.status_code == js.status_code == bad.status_code == q.status_code == 200
    assert patch.call_count == 2
    profiles.mock(return_value=httpx.Response(200, json={"items": []}))
    async with client_for(gw.router) as ac:
        assert (await ac.get("/silo/account/profile", headers=auth())).status_code == 404


async def test_cors_on_gateway_paths_only():
    from app.server import app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as ac:
        pre = await ac.options("/poptonium/silo/library/sections", headers={"Origin": "https://x.example"})
        ident = await ac.get("/silo/identity", headers={"Origin": "https://x.example"})
        other = await ac.get("/capabilities", headers={"Origin": "https://x.example"})
    assert pre.status_code == 204 and pre.headers["access-control-allow-origin"] == "*"
    assert ident.headers["access-control-allow-origin"] == "*"
    assert "Content-Range" in ident.headers["access-control-expose-headers"]
    assert "access-control-allow-origin" not in other.headers


@respx.mock
async def test_artwork_paths_pick_ladder_size_and_resign(monkeypatch):
    """Stable artwork paths: served from the signed URL seen while mapping when it
    is big enough; a bigger width (or an expired signature) asks Silo again."""
    import time as _t
    gw._ladder_cache.update(expiry=0.0, widths=None)
    respx.get(f"{SILO}/images/capabilities").mock(return_value=httpx.Response(200, json={"widths": {
        "poster": {"small": 300, "medium": 500, "large": 1000}}}))
    small = f"/api/v2/artwork/p/w300.aaaaaaaaaaaa.webp?exp={int(_t.time()) + 86400}&sig=1"
    sm.art_ref(small, "movie-tmdb-1", "poster_url")
    big = f"/api/v2/artwork/p/w1000.aaaaaaaaaaaa.webp?exp={int(_t.time()) + 86400}&sig=2"
    detail = respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(
        return_value=httpx.Response(200, json=dict(MOVIE, poster_url=big)))
    w300 = respx.get("http://silo.test/api/v2/artwork/p/w300.aaaaaaaaaaaa.webp").mock(
        return_value=httpx.Response(200, content=b"small"))
    w1000 = respx.get("http://silo.test/api/v2/artwork/p/w1000.aaaaaaaaaaaa.webp").mock(
        return_value=httpx.Response(200, content=b"big"))
    path = "/library/metadata/movie-tmdb-1/poster_url/aaaaaaaaaaaa"
    async with client_for(gw.router) as ac:
        a = await ac.get("/silo/photo/:/transcode", params={"url": path, "width": 300, "X-Plex-Token": TOKEN})
        b = await ac.get("/silo/photo/:/transcode", params={"url": path, "width": 800, "X-Plex-Token": TOKEN})
        c = await ac.get(f"/silo{path}", params={"width": 900})  # no token, but now known
        d = await ac.get(f"/silo{path}")
        bad = await ac.get("/silo/library/metadata/movie-tmdb-1/nonsense/x")
        anon = await ac.get("/silo/library/metadata/other/poster_url/x")
    assert a.content == b"small" and b.content == b"big" and c.content == b"big" and d.content == b"big"
    assert detail.call_count == 1
    assert detail.calls[0].request.url.params["poster_width"] == "1000"
    assert bad.status_code == 404 and anon.status_code == 401
    assert w300.called and w1000.called


@respx.mock
async def test_artwork_expired_signature_and_failures():
    gw._ladder_cache.update(expiry=0.0, widths=None)
    respx.get(f"{SILO}/images/capabilities").mock(return_value=httpx.Response(500))
    old = "/api/v2/artwork/e/w500.bbbbbbbbbbbb.webp?exp=1&sig=old"
    sm.art_ref(old, "episode-x", "still_url")
    s = await make_session(token="psg_art")
    fresh = "/api/v2/artwork/e/w640.bbbbbbbbbbbb.webp?exp=9999999999&sig=new"
    route = respx.get(f"{SILO}/catalog/items/episode-x").mock(
        return_value=httpx.Response(200, json={"content_id": "episode-x", "poster_url": fresh}))
    assert await gw.resolve_art(s, "episode-x", "still_url", 600) == fresh  # still falls back to poster
    assert route.calls[0].request.url.params["still_width"] == "640"
    route.mock(return_value=httpx.Response(404))
    assert await gw.resolve_art(s, "nothing", "logo_url", None) is None
    sm.art_ref("/api/v2/artwork/l/w500.cccccccccccc.webp?exp=9999999999&sig=k", "kept", "logo_url")
    respx.get(f"{SILO}/catalog/items/kept").mock(return_value=httpx.Response(500))
    assert "w500" in await gw.resolve_art(s, "kept", "logo_url", 1280)  # Silo down: keep what we have
