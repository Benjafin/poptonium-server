"""Server-wide Recently Watched on Silo: collecting (Plex + Silo plays) and showing."""

import json

import httpx
import pytest
import respx

from app import section_resolve, silo
from app import silo_gateway as gw
from app import silo_history as sh
from app.config import settings
from app.db import meta_get, meta_set
from tests.silo_helpers import SILO, TOKEN, make_session, silo_on  # noqa: F401
from tests.test_silo_gateway import MOVIE, SERIES

pytestmark = pytest.mark.usefixtures("silo_on")
PLEX = "http://plex.test"


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setitem(settings._values, "SILO_ADMIN_API_KEY", "admin-key")
    monkeypatch.setitem(settings._values, "PLEX_URL", PLEX)
    monkeypatch.setitem(settings._values, "PLEX_TOKEN", "pt")


def ok(body):
    return httpx.Response(200, json=body)


def mock_catalog(movies=(), shows=()):
    """The admin-key reads: the key's profile and the external id index."""
    respx.get(f"{SILO}/profiles").mock(return_value=ok({"items": [{"id": "x"}, {"id": "own", "is_primary": True}]}))
    respx.get(f"{SILO}/user/libraries").mock(return_value=ok({"items": [
        {"id": "1", "type": "movies"}, {"id": "2", "type": "series"}, {"id": "3", "type": "music"}]}))

    def catalog(request):
        q = request.url.params
        assert request.headers["authorization"] == "Bearer admin-key" and request.headers["x-profile-id"] == "own"
        items = list(movies if q["type"] == "movie" else shows)
        at = int(q.get("cursor") or 0)  # one title a page, so paging is exercised
        return ok({"items": items[at:at + 1],
                   "page": {"next_cursor": str(at + 1), "has_more": at + 1 < len(items)}})
    return respx.get(f"{SILO}/catalog").mock(side_effect=catalog)


def mock_silo_plays(*plays):
    return respx.get(f"{SILO}/admin/playback-history").mock(return_value=ok({"items": list(plays)}))


def mock_plex(history, guids, accounts=(("1", "Ann"), ("22", "Bob"))):
    respx.get(f"{PLEX}/status/sessions/history/all").mock(return_value=ok({"MediaContainer": {"Metadata": history}}))
    respx.get(f"{PLEX}/accounts").mock(return_value=ok({"MediaContainer": {
        "Account": [{"id": int(i), "name": n} for i, n in accounts]}}))
    for rk, ids in guids.items():
        respx.get(f"{PLEX}/library/metadata/{rk}").mock(return_value=ok({"MediaContainer": {
            "Metadata": [{"ratingKey": rk, "Guid": [{"id": g} for g in ids]}]}}))


def film(rk, at, who=1):
    return {"type": "movie", "ratingKey": rk, "viewedAt": at, "accountID": who}


def play(rk, ended, **kw):
    return {"media_item_id": rk, "media_type": "movie", "ended_at": ended, "profile_id": "p2",
            "profile_name": "Kid", "played_seconds": 90, "duration_seconds": 100, **kw}


F1 = {"content_id": "movie-tmdb-1", "tmdb_id": "1"}
F2 = {"content_id": "movie-x", "imdb_id": "tt2"}
S9 = {"content_id": "series-tvdb-9", "tvdb_id": "9", "tmdb_id": "316841"}


def brief(rows):
    return [(r["rk"], r["who"]) for r in rows]


@respx.mock
async def test_merges_plex_and_silo_plays_newest_first():
    mock_catalog([F1, F2], [S9])
    mock_plex([
        {"type": "episode", "grandparentKey": "/library/metadata/90", "viewedAt": 1798452000, "accountID": 22},
        film("11", 1798300000), film("12", 1798200000, 22), film("13", 1798100000),
        film("11", 1798300000), {"type": "track", "ratingKey": "14"}, {"type": "episode"},
    ], {"90": ["tvdb://555", "tmdb://316841"], "11": ["tmdb://1"], "12": ["imdb://tt2"], "13": ["tmdb://404"]})
    mock_silo_plays(play("movie-tmdb-1", "2026-12-28T10:00:00Z"),
                    play("e1", "2026-12-20T10:00:00Z", media_type="episode"),
                    play("e1", "2026-12-19T10:00:00Z", media_type="episode"))
    episode = respx.get(f"{SILO}/catalog/items/e1").mock(return_value=ok({"series_id": "series-tvdb-9"}))
    assert await sh.refresh() == 6
    rows = await sh.saved()
    # Title 13 is not in Silo, the repeated row counts once, episodes stand for the show.
    assert brief(rows) == [("series-tvdb-9", "22"), ("movie-tmdb-1", "silo:p2"), ("movie-tmdb-1", "1"),
                           ("movie-x", "22"), ("series-tvdb-9", "silo:p2"), ("series-tvdb-9", "silo:p2")]
    assert [r["at"] for r in rows] == sorted((r["at"] for r in rows), reverse=True)
    assert rows[0]["name"] == "Bob" and rows[1]["name"] == "Kid" and episode.call_count == 1
    assert {c.request.method for c in respx.calls} == {"GET"}  # nothing is ever changed


async def test_tmdb_wins_over_a_stale_tvdb_id():
    index = {"show:tmdb:316841": "right", "show:tvdb:555": "wrong"}
    with respx.mock:
        mock_plex([], {"90": ["tvdb://555", "tmdb://316841"]})
        assert sh._silo_title("show", await sh._guids_of("90"), index) == "right"
    assert sh._silo_title("movie", ["tmdb://316841"], index) is None  # ids are per type


@respx.mock
async def test_a_title_silo_or_plex_matches_later_is_picked_up():
    mock_catalog([F2])
    mock_plex([film("11", 100), film("12", 90)], {"11": ["tmdb://1"], "12": []})
    mock_silo_plays()
    assert await sh.refresh() == 0
    mock_catalog([F1, F2])
    mock_plex([film("11", 100), film("12", 90)], {"11": ["tmdb://1"], "12": ["imdb://tt2"]})
    assert await sh.refresh() == 2


@respx.mock
async def test_only_plays_of_at_least_half_the_runtime_count():
    mock_catalog([F1])
    mock_plex([], {})
    route = mock_silo_plays(play("a", "2026-12-28T10:00:00Z", played_seconds=49),
                            play("b", "2026-12-28T09:00:00Z", played_seconds=50),
                            play("c", "2026-12-28T08:00:00Z", played_seconds=None),
                            play("", "2026-12-28T07:00:00Z"))
    await sh.refresh()
    assert [r["rk"] for r in await sh.saved()] == ["b", "c"]
    assert route.calls[0].request.url.params["completed"] == "true"


async def _one_plex_one_silo_row():
    mock_catalog([F1])
    mock_plex([film("11", 1798300000)], {"11": ["tmdb://1"]})
    mock_silo_plays(play("movie-tmdb-1", "2026-12-20T10:00:00Z"))
    assert await sh.refresh() == 2


@respx.mock
@pytest.mark.parametrize("how", ["error", "unreachable", "emptied", "removed"])
async def test_plex_gone_keeps_its_rows_and_silo_plays_go_on(how, monkeypatch):
    await _one_plex_one_silo_row()
    sh._plex_guids.clear()  # restart: only the saved list is left
    history = respx.get(f"{PLEX}/status/sessions/history/all")
    if how == "error":
        history.mock(return_value=httpx.Response(503))
    elif how == "unreachable":
        history.mock(side_effect=httpx.ConnectError("down"))
    elif how == "emptied":
        history.mock(return_value=ok({"MediaContainer": {"size": 0}}))
    else:
        monkeypatch.setitem(settings._values, "PLEX_URL", "")
    mock_silo_plays(play("movie-new", "2026-12-28T10:00:00Z"))
    assert await sh.refresh() == 2
    assert brief(await sh.saved()) == [("movie-new", "silo:p2"), ("movie-tmdb-1", "1")]


@respx.mock
async def test_plex_failing_halfway_keeps_known_titles_and_names():
    await _one_plex_one_silo_row()
    sh._plex_guids.clear()
    respx.get(f"{PLEX}/library/metadata/11").mock(return_value=httpx.Response(500))
    respx.get(f"{PLEX}/accounts").mock(return_value=httpx.Response(500))
    assert await sh.refresh() == 2
    assert [r["name"] for r in await sh.saved() if r["src"] == "plex"] == ["Ann"]


@respx.mock
async def test_plex_parse_error_keeps_saved_rows(monkeypatch):
    await _one_plex_one_silo_row()

    async def broken(*a):
        raise ValueError("odd answer")
    monkeypatch.setattr(sh, "_plex_rows", broken)
    assert await sh.refresh() == 2


@respx.mock
async def test_without_plex_the_list_is_silo_plays_only(monkeypatch):
    monkeypatch.setitem(settings._values, "PLEX_URL", "")
    mock_catalog([F1])
    mock_silo_plays(play("movie-tmdb-1", "2026-12-20T10:00:00Z"))
    assert await sh.refresh() == 1
    assert not [c for c in respx.calls if c.request.url.host == "plex.test"]


@respx.mock
async def test_silo_trouble_keeps_saved_rows():
    await _one_plex_one_silo_row()
    before = await sh.saved()
    respx.get(f"{SILO}/admin/playback-history").mock(return_value=httpx.Response(500))
    assert await sh.refresh() == 2 and await sh.saved() == before
    mock_silo_plays(play("e1", "2026-12-20T10:00:00Z", media_type="episode"))
    respx.get(f"{SILO}/catalog/items/e1").mock(return_value=httpx.Response(500))
    assert await sh.refresh() == 1  # an episode without its series waits for a later run
    before = await sh.saved()
    mock_catalog()  # an empty library list is no reason to drop everything
    assert await sh.refresh() == 1
    respx.get(f"{SILO}/profiles").mock(return_value=ok({"items": []}))
    assert await sh.refresh() == 1 and await sh.saved() == before


@respx.mock
async def test_off_without_the_admin_key(monkeypatch):
    monkeypatch.setitem(settings._values, "SILO_ADMIN_API_KEY", " ")
    assert await sh.refresh() == 0 and not respx.calls


async def test_unreadable_saved_list_and_cap():
    await meta_set(sh.META_KEY, "{broken")
    assert await sh.saved() == []
    many = [{"at": i, "rk": str(i), "who": "1", "src": "plex"} for i in range(sh.MAX_ROWS + 5)]
    out = sh.merge([], many, [])
    assert len(out) == sh.MAX_ROWS and out[0]["at"] == sh.MAX_ROWS + 4


# Showing the list

def _row(rk, at, who="1", name="Ann", kind="movie"):
    return {"rk": rk, "at": at, "who": who, "name": name, "kind": kind, "src": "plex", "ref": rk}


@respx.mock
async def test_viewer_sees_only_titles_their_profile_can_open():
    await make_session()
    await meta_set(sh.META_KEY, json.dumps({"rows": [
        _row("movie-secret", 50, "22", "Bob"), _row("movie-tmdb-1", 40), _row("movie-gone", 30),
        _row("series-tvdb-9", 20, "22", "Bob", "show"), _row("movie-tmdb-1", 10, "22", "Bob")]}))
    opened = respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(return_value=ok(MOVIE))
    respx.get(f"{SILO}/catalog/items/series-tvdb-9").mock(return_value=ok(SERIES))
    respx.get(f"{SILO}/catalog/series/series-tvdb-9/seasons").mock(return_value=ok({"items": []}))
    respx.get(f"{SILO}/catalog/items/movie-secret").mock(return_value=httpx.Response(403))
    respx.get(f"{SILO}/catalog/items/movie-gone").mock(return_value=httpx.Response(404))
    s = await silo.session_for(TOKEN)
    out = await gw.watch_history(s, 10, None)
    assert [(m["ratingKey"], m["accountID"], m["viewedAt"]) for m in out] == [
        ("movie-tmdb-1", "1", 40), ("series-tvdb-9", "22", 20), ("movie-tmdb-1", "22", 10)]
    # Read once, with the viewer's own session, never the admin key.
    assert opened.call_count == 1
    assert {c.request.headers["authorization"] for c in respx.calls} == {"Bearer at-1"}
    assert [m["ratingKey"] for m in await gw.watch_history(s, 10, "4")] == ["series-tvdb-9"]
    assert len(await gw.watch_history(s, 1, "1")) == 1
    # The shelf: one card per title with its watchers, nothing about the hidden one.
    token = silo.CALLER.set(s)
    try:
        cards = await section_resolve._resolve_history({"limit": 10})
    finally:
        silo.CALLER.reset(token)
    assert [(c["rating_key"], [w["title"] for w in c["watchers"]]) for c in cards] == [
        ("movie-tmdb-1", ["Ann", "Bob"]), ("series-tvdb-9", ["Bob"])]


@respx.mock
async def test_showing_stops_when_silo_is_down_or_the_session_ended():
    await make_session()
    await meta_set(sh.META_KEY, json.dumps({"rows": [_row(f"m{i}", 100 - i) for i in range(40)]}))
    route = respx.get(url__startswith=f"{SILO}/catalog/items/").mock(side_effect=httpx.ConnectError("down"))
    s = await silo.session_for(TOKEN)
    assert await gw.watch_history(s, 10, None) == []
    assert route.call_count == gw.HISTORY_BATCH
    route.mock(return_value=httpx.Response(401))
    respx.post(f"{SILO}/auth/refresh").mock(return_value=httpx.Response(401))
    with pytest.raises(gw.HTTPException):
        await gw.watch_history(s, 10, None)


@respx.mock
async def test_older_plays_of_a_binged_title_do_not_push_out_newer_titles():
    """Titles are read in batches: many old plays of the first ones are no reason to
    stop before the newer plays of the next batch are read."""
    await make_session()
    count = gw.HISTORY_BATCH + 5
    rows = [_row(f"m{i}", 1000 - i) for i in range(count)] + [_row("m0", 500 - i) for i in range(50)]
    await meta_set(sh.META_KEY, json.dumps({"rows": rows}))
    respx.get(url__startswith=f"{SILO}/catalog/items/").mock(
        side_effect=lambda q: ok(dict(MOVIE, content_id=q.url.path.rsplit("/", 1)[-1])))
    out = await gw.watch_history(await silo.session_for(TOKEN), count, None)
    assert [m["ratingKey"] for m in out] == [f"m{i}" for i in range(count)]


@respx.mock
async def test_a_restart_keeps_the_shelf():
    await _one_plex_one_silo_row()
    sh._plex_guids.clear()
    sh._series_of.clear()
    calls = len(respx.calls)
    assert len(await sh.saved()) == 2 and len(respx.calls) == calls
    assert json.loads(await meta_get(sh.META_KEY))["updated"]
