"""HolyArrs as the request backend: the /overseerr/* endpoints answered from
HolyArrs in the same shapes when REQUESTS_BACKEND=holyarrs."""

import json

import httpx
import pytest
import respx
from fastapi import FastAPI
from httpx import ASGITransport

from app import holyarrs, overseerr
from app.client_auth import require_plex_user, require_plex_user_token
from app.config import settings

HA = "http://holyarrs.test/api/v1"


@pytest.fixture(autouse=True)
def _holyarrs_on(monkeypatch):
    monkeypatch.setitem(settings._values, "HOLYARRS_URL", "http://holyarrs.test")
    monkeypatch.setitem(settings._values, "HOLYARRS_API_KEY", "ha-key")
    monkeypatch.setitem(settings._values, "REQUESTS_BACKEND", "holyarrs")
    holyarrs._owned_cache.update(expiry=0.0, marks={})
    yield


def _client():
    app = FastAPI()
    app.include_router(overseerr.router)
    app.dependency_overrides[require_plex_user] = lambda: None
    app.dependency_overrides[require_plex_user_token] = lambda: "caller-tok"
    return httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _owned(items):
    return respx.get(f"{HA}/titles/owned").mock(return_value=httpx.Response(200, json={"items": items}))


def test_active_only_on_explicit_opt_in(monkeypatch):
    assert holyarrs.active()
    monkeypatch.setitem(settings._values, "REQUESTS_BACKEND", "")
    assert not holyarrs.active()
    assert overseerr.requests_backend() == "overseerr"


@respx.mock
async def test_requested_maps_owned_marks():
    route = _owned([
        {"kind": "movie", "tmdb": "1", "id": 1, "state": "owned"},
        {"kind": "show", "tmdb": "2", "id": 2, "state": "partial"},
        {"kind": "movie", "tmdb": "3", "id": 3, "state": "requested"},
        {"kind": "artist", "mbid": "x", "id": 4, "state": "owned"},
    ])
    async with _client() as ac:
        r = await ac.get("/overseerr/requested")
    assert r.json() == {"movie": [1, 3], "tv": [2]}
    assert route.calls.last.request.headers["X-Api-Key"] == "ha-key"


@respx.mock
async def test_search_interleaves_and_maps_status():
    respx.get(f"{HA}/titles/lookup").mock(return_value=httpx.Response(200, json={"movies": [
        {"name": "Dune", "year": 2021, "ids": {"tmdb": "438631"}, "poster": "p1", "overview": "o", "title_id": 9},
        {"name": "Dune 3", "year": 2026, "ids": {"tmdb": "1170608"}},
    ]}))
    respx.get(f"{HA}/shows/lookup").mock(return_value=httpx.Response(200, json={"shows": [
        {"name": "Dune: Prophecy", "year": 2024, "ids": {"tmdb": "90228"}},
        {"name": "Only on TVmaze", "ids": {"tvmaze": "5"}},
    ]}))
    _owned([{"kind": "show", "tmdb": "90228", "id": 5, "state": "requested"}])
    async with _client() as ac:
        r = await ac.get("/overseerr/search", params={"query": "dune"})
    items = r.json()["items"]
    assert [(i["tmdb_id"], i["media_type"], i["media_status"]) for i in items] == [
        (438631, "movie", 5), (90228, "show", 2), (1170608, "movie", 0),
    ]
    assert items[0]["poster_url"] == "p1"


@respx.mock
async def test_details_show_season_statuses():
    respx.get(f"{HA}/metadata/show/95396").mock(return_value=httpx.Response(200, json={
        "name": "Severance", "year": 2022, "overview": "o", "runtime_minutes": 50,
        "genres": ["Drama"], "in_library": True, "title_id": 29, "ask": None,
        "people": [{"name": "Adam Scott", "role": "actor", "character": "Mark", "profile": "pp"},
                   {"name": "Ben Stiller", "role": "director"}],
        "seasons": [{"number": 0, "episode_count": 1}, {"number": 1, "episode_count": 9},
                    {"number": 2, "episode_count": 10}, {"number": 3, "episode_count": 0}],
    }))
    respx.get(f"{HA}/titles/29/seasons").mock(return_value=httpx.Response(200, json={"seasons": [
        {"number": 1, "aired": 9, "in_library": 9, "keep_up_to_date": True},
        {"number": 2, "aired": 10, "in_library": 4, "keep_up_to_date": True},
        {"number": 3, "aired": 0, "in_library": 0, "keep_up_to_date": True},
    ]}))
    _owned([{"kind": "show", "tmdb": "95396", "id": 29, "state": "partial"}])
    async with _client() as ac:
        r = await ac.get("/overseerr/details", params={"tmdb_id": 95396, "media_type": "show"})
    d = r.json()
    assert d["media_status"] == 4
    assert [(s["season_number"], s["status"]) for s in d["seasons"]] == [(1, 5), (2, 4), (3, 2)]
    assert d["cast"] == [{"name": "Adam Scott", "character": "Mark", "profile_url": "pp"}]
    assert d["runtime"] == 50


@respx.mock
async def test_details_asked_seasons_show_pending():
    respx.get(f"{HA}/metadata/show/7").mock(return_value=httpx.Response(200, json={
        "name": "X", "in_library": False, "ask": {"state": "asked", "seasons": [2]},
        "seasons": [{"number": 1}, {"number": 2}],
    }))
    _owned([])
    async with _client() as ac:
        r = await ac.get("/overseerr/details", params={"tmdb_id": 7, "media_type": "show"})
    d = r.json()
    assert d["media_status"] == 2
    assert [(s["season_number"], s["status"]) for s in d["seasons"]] == [(1, 1), (2, 2)]


@respx.mock
async def test_request_posts_ask_and_busts_cache():
    route = respx.post(f"{HA}/asks").mock(return_value=httpx.Response(201, json={"ask": {"id": 1}}))
    holyarrs._owned_cache["expiry"] = 1e12
    async with _client() as ac:
        r = await ac.post("/overseerr/request", json={"tmdb_id": 95396, "media_type": "show", "seasons": [1, 2]})
    assert r.json()["status"] == "requested"
    assert json.loads(route.calls.last.request.content) == {"id": "tmdb:95396", "kind": "show", "seasons": [1, 2]}
    assert holyarrs._owned_cache["expiry"] == 0.0


@respx.mock
async def test_request_movie_error_passes_through():
    respx.post(f"{HA}/asks").mock(return_value=httpx.Response(403, text="limit"))
    async with _client() as ac:
        r = await ac.post("/overseerr/request", json={"tmdb_id": 1, "media_type": "movie"})
    assert r.status_code == 403


async def test_status_reports_backend(monkeypatch):
    async with _client() as ac:
        assert (await ac.get("/overseerr/status")).json() == {"configured": True, "backend": "holyarrs"}
        monkeypatch.setitem(settings._values, "HOLYARRS_API_KEY", "")
        assert (await ac.get("/overseerr/status")).json() == {"configured": False, "backend": "holyarrs"}


@respx.mock
async def test_probe_rejects_bad_key():
    respx.get(f"{HA}/titles/owned").mock(return_value=httpx.Response(401))
    assert await holyarrs.probe("http://holyarrs.test", "bad") == (False, "Invalid API key")


def test_new_config_key_seeded_from_env_on_existing_file(tmp_path, monkeypatch):
    from app.config import Settings
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"PLEX_URL": "http://p"}))
    monkeypatch.setenv("HOLYARRS_URL", "http://h")
    monkeypatch.setenv("PLEX_URL", "http://ignored")
    s = Settings(str(path)).load()
    assert s.HOLYARRS_URL == "http://h"
    assert s.PLEX_URL == "http://p"  # keys already in the file keep their value
    assert json.loads(path.read_text())["HOLYARRS_URL"] == "http://h"
