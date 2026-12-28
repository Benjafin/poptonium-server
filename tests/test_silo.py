"""Silo sign-in, gateway sessions, and Silo tokens at the backend's client gate."""

import json
import time

import httpx
import pytest
import respx
from fastapi import HTTPException

from app import admin, capabilities, client_auth, silo, subtitle_prefs
from app.config import settings
from tests.silo_helpers import PROFILE, SILO, TOKEN, auth, client_for, make_session, silo_on  # noqa: F401

pytestmark = pytest.mark.usefixtures("silo_on")

PAIR = {"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 3600,
        "user": {"id": "7", "username": "ann", "email": "ann@example.com"}}


def _profiles(*items):
    return httpx.Response(200, json={"items": list(items)})


def _p(pid, name, has_pin=False, avatar=None):
    return {"id": pid, "name": name, "has_pin": has_pin, "avatar_url": avatar}


def test_configured_and_token_shape(monkeypatch):
    assert silo.configured()
    assert silo.is_gateway_token("psg_x") and not silo.is_gateway_token("plex-token")
    assert silo.api_url("catalog") == "http://silo.test/api/v2/catalog"
    assert silo.api_url("/api/v2/stream/x") == "http://silo.test/api/v2/stream/x"
    monkeypatch.setitem(settings._values, "SILO_URL", "")
    assert not silo.configured()


@respx.mock
async def test_login_single_profile_mints_gateway_token():
    login = respx.post(f"{SILO}/auth/login").mock(return_value=httpx.Response(200, json=PAIR))
    respx.get(f"{SILO}/profiles").mock(return_value=_profiles(_p(PROFILE, "Ann", avatar="/api/v2/profile-avatars/a")))
    async with client_for(silo.router) as ac:
        r = await ac.post("/silo/auth/login", json={"username": "ann", "password": "pw",
                                                    "device_name": "Phone", "device_id": "d1"})
    body = r.json()
    assert r.status_code == 200
    assert body["token"].startswith("psg_")
    assert body["user"]["email"] == "ann@example.com"
    assert body["user"]["avatar_url"] == "/silo/avatar?u=/api/v2/profile-avatars/a"
    assert body["profile"] == {"id": PROFILE, "name": "Ann"}
    assert body["server"] == {"id": "srv-1", "name": "Test Silo"}
    sent = login.calls.last.request
    assert sent.headers["X-Silo-Device-Id"] == "d1"
    assert json.loads(sent.content) == {"username": "ann", "password": "pw"}
    s = await silo.session_for(body["token"])
    assert s.identity == f"silo:7:{PROFILE}"
    assert s.access_token == "at-new" and s.refresh_token == "rt-new"


@respx.mock
async def test_login_several_profiles_asks_and_ends_the_login():
    respx.post(f"{SILO}/auth/login").mock(return_value=httpx.Response(200, json=PAIR))
    respx.get(f"{SILO}/profiles").mock(return_value=_profiles(_p("a", "Ann"), _p("b", "Kid", has_pin=True)))
    logout = respx.post(f"{SILO}/auth/logout").mock(return_value=httpx.Response(204))
    async with client_for(silo.router) as ac:
        r = await ac.post("/silo/auth/login", json={"username": "ann", "password": "pw"})
    assert r.json() == {"needs_profile": True, "profiles": [
        {"id": "a", "name": "Ann", "has_pin": False, "avatar_url": None},
        {"id": "b", "name": "Kid", "has_pin": True, "avatar_url": None}]}
    assert logout.called


@respx.mock
async def test_login_with_pin():
    respx.post(f"{SILO}/auth/login").mock(return_value=httpx.Response(200, json=PAIR))
    respx.get(f"{SILO}/profiles").mock(return_value=_profiles(_p("a", "Ann"), _p("b", "Kid", has_pin=True)))
    respx.post(f"{SILO}/auth/logout").mock(return_value=httpx.Response(204))
    pin = respx.post(f"{SILO}/profiles/b/verify-pin").mock(
        return_value=httpx.Response(200, json={"valid": True, "profile_token": "pvt_1", "expires_at": None}))
    async with client_for(silo.router) as ac:
        missing = await ac.post("/silo/auth/login", json={"username": "u", "password": "p", "profile_id": "b"})
        r = await ac.post("/silo/auth/login", json={"username": "u", "password": "p",
                                                    "profile_id": "b", "pin": "1234"})
    assert missing.json()["needs_profile"] is True
    assert json.loads(pin.calls.last.request.content) == {"pin": "1234"}
    s = await silo.session_for(r.json()["token"])
    assert s.profile_id == "b" and s.profile_token == "pvt_1"
    assert s.headers()["X-Profile-Token"] == "pvt_1"


@respx.mock
async def test_login_wrong_pin_and_lockout():
    respx.post(f"{SILO}/auth/login").mock(return_value=httpx.Response(200, json=PAIR))
    respx.get(f"{SILO}/profiles").mock(return_value=_profiles(_p("b", "Kid", has_pin=True)))
    respx.post(f"{SILO}/auth/logout").mock(return_value=httpx.Response(204))
    route = respx.post(f"{SILO}/profiles/b/verify-pin")
    async with client_for(silo.router) as ac:
        route.mock(return_value=httpx.Response(200, json={"valid": False, "expires_at": None}))
        wrong = await ac.post("/silo/auth/login", json={"username": "u", "password": "p", "pin": "0"})
        route.mock(return_value=httpx.Response(429, json={"detail": "locked"}))
        locked = await ac.post("/silo/auth/login", json={"username": "u", "password": "p", "pin": "0"})
    assert wrong.status_code == 401 and wrong.json()["detail"] == "Incorrect PIN"
    assert locked.status_code == 429


@respx.mock
async def test_login_failures():
    route = respx.post(f"{SILO}/auth/login")
    respx.post(f"{SILO}/auth/logout").mock(return_value=httpx.Response(204))
    async with client_for(silo.router) as ac:
        route.mock(return_value=httpx.Response(401, json={"detail": "Invalid username or password."}))
        bad = await ac.post("/silo/auth/login", json={"username": "u", "password": "x"})
        route.mock(return_value=httpx.Response(500, text="boom"))
        down = await ac.post("/silo/auth/login", json={"username": "u", "password": "x"})
        route.mock(side_effect=httpx.ConnectError("no"))
        unreachable = await ac.post("/silo/auth/login", json={"username": "u", "password": "x"})
        route.mock(return_value=httpx.Response(200, json=PAIR))
        respx.get(f"{SILO}/profiles").mock(return_value=_profiles())
        empty = await ac.post("/silo/auth/login", json={"username": "u", "password": "x"})
        respx.get(f"{SILO}/profiles").mock(return_value=_profiles(_p("a", "Ann")))
        unknown = await ac.post("/silo/auth/login", json={"username": "u", "password": "x", "profile_id": "zz"})
    assert bad.status_code == 401 and bad.json()["detail"] == "Invalid username or password."
    assert down.status_code == 502
    assert unreachable.status_code == 502
    assert empty.status_code == 502
    assert unknown.status_code == 404


async def test_login_when_silo_is_off(monkeypatch):
    monkeypatch.setitem(settings._values, "SILO_URL", "")
    async with client_for(silo.router) as ac:
        r = await ac.post("/silo/auth/login", json={"username": "u", "password": "x"})
        a = await ac.get("/silo/account", headers=auth())
    assert r.status_code == 404 and a.status_code == 404


@respx.mock
async def test_logout_ends_silo_session_and_drops_token():
    await make_session()
    out = respx.post(f"{SILO}/auth/logout").mock(return_value=httpx.Response(204))
    async with client_for(silo.router) as ac:
        r = await ac.post("/silo/auth/logout", headers=auth())
        again = await ac.post("/silo/auth/logout", headers=auth())
    assert r.json() == {"ok": True} and again.json() == {"ok": True}
    assert json.loads(out.calls[0].request.content) == {"refresh_token": "rt-1"}
    assert out.call_count == 1
    assert await silo.session_for(TOKEN) is None


@respx.mock
async def test_logout_survives_silo_error():
    await make_session()
    respx.post(f"{SILO}/auth/logout").mock(side_effect=httpx.ConnectError("down"))
    async with client_for(silo.router) as ac:
        r = await ac.post("/silo/auth/logout", headers=auth())
    assert r.json() == {"ok": True}
    assert await silo.session_for(TOKEN) is None


async def test_account():
    await make_session(profile_avatar="/api/v2/profile-avatars/x")
    async with client_for(silo.router) as ac:
        r = await ac.get("/silo/account", headers=auth())
        bad = await ac.get("/silo/account", headers=auth("psg_nope"))
    assert r.json() == {"id": "7", "name": "Ann", "email": "ann@example.com",
                        "avatar_url": "/silo/avatar?u=/api/v2/profile-avatars/x",
                        "profile": {"id": PROFILE, "name": "Ann"}}
    assert bad.status_code == 401


@respx.mock
async def test_expired_access_token_is_refreshed_once():
    await make_session(expiry_in=10)
    ref = respx.post(f"{SILO}/auth/refresh").mock(return_value=httpx.Response(
        200, json={"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600}))
    s = await silo.session_for(TOKEN)
    assert s.access_token == "at-2"
    assert json.loads(ref.calls.last.request.content) == {"refresh_token": "rt-1"}
    silo._session_cache.clear()
    again = await silo.session_for(TOKEN)
    assert again.refresh_token == "rt-2" and ref.call_count == 1


@respx.mock
async def test_refresh_rejected_ends_session():
    await make_session(expiry_in=10)
    respx.post(f"{SILO}/auth/refresh").mock(return_value=httpx.Response(401))
    assert await silo.session_for(TOKEN) is None
    assert await silo._load(silo._digest(TOKEN)) is None


@respx.mock
async def test_refresh_errors_raise_502():
    s = await make_session(expiry_in=10)
    route = respx.post(f"{SILO}/auth/refresh")
    route.mock(return_value=httpx.Response(500))
    with pytest.raises(HTTPException) as e:
        await silo._refresh(s)
    assert e.value.status_code == 502
    route.mock(side_effect=httpx.ConnectError("x"))
    with pytest.raises(HTTPException):
        await silo._refresh(s)


async def test_refresh_uses_a_concurrent_refresh():
    s = await make_session(expiry_in=10)
    fresh = await make_session(expiry_in=3600, access_token="at-other", refresh_token="rt-other")
    assert await silo._refresh(s) is True
    assert s.access_token == "at-other" and fresh.access_token == "at-other"
    await silo._delete(s.token_hash)
    assert await silo._refresh(s) is False


@respx.mock
async def test_call_retries_after_401_and_maps_errors():
    s = await make_session()
    respx.post(f"{SILO}/auth/refresh").mock(return_value=httpx.Response(
        200, json={"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600}))
    route = respx.get(f"{SILO}/thing").mock(side_effect=[
        httpx.Response(401), httpx.Response(200, json={"ok": 1})])
    assert (await silo.get_json(s, "thing")) == {"ok": 1}
    assert route.calls[1].request.headers["Authorization"] == "Bearer at-2"
    assert route.calls[1].request.headers["X-Profile-Id"] == PROFILE
    respx.get(f"{SILO}/missing").mock(return_value=httpx.Response(404, json={"detail": "Item not found"}))
    with pytest.raises(HTTPException) as e:
        await silo.get_json(s, "missing")
    assert e.value.status_code == 404 and e.value.detail == "Item not found"
    respx.get(f"{SILO}/broken").mock(return_value=httpx.Response(503, text="x"))
    with pytest.raises(HTTPException) as e:
        await silo.get_json(s, "broken")
    assert e.value.status_code == 502
    respx.get(f"{SILO}/down").mock(side_effect=httpx.ConnectError("x"))
    with pytest.raises(HTTPException) as e:
        await silo.get_json(s, "down")
    assert e.value.status_code == 502


@respx.mock
async def test_call_401_with_dead_refresh():
    s = await make_session()
    respx.post(f"{SILO}/auth/refresh").mock(return_value=httpx.Response(401))
    respx.get(f"{SILO}/thing").mock(return_value=httpx.Response(401))
    with pytest.raises(HTTPException) as e:
        await silo.get_json(s, "thing")
    assert e.value.status_code == 401


@respx.mock
async def test_server_info_and_installation_id():
    silo._server_cache.update(expiry=0.0, info=None)
    respx.get(f"{SILO}/system/identity").mock(return_value=httpx.Response(200, json={"server_id": "abc"}))
    respx.get(f"{SILO}/theme/branding").mock(return_value=httpx.Response(200, json={"server_name": "Home"}))
    assert await silo.server_info() == {"server_id": "abc", "server_name": "Home"}
    s = await make_session()
    respx.get(f"{SILO}/playback/capabilities").mock(return_value=httpx.Response(200, json={"installation_id": "i9"}))
    assert await silo.installation_id(s) == "i9"
    assert await silo.installation_id(s) == "i9"


@respx.mock
async def test_server_info_unreachable_names_silo():
    silo._server_cache.update(expiry=0.0, info=None)
    respx.get(f"{SILO}/system/identity").mock(side_effect=httpx.ConnectError("x"))
    assert await silo.server_info() == {"server_id": None, "server_name": "Silo"}


@respx.mock
async def test_probe():
    route = respx.get(f"{SILO}/system/identity")
    route.mock(return_value=httpx.Response(200, json={"server_id": "abc"}))
    assert await silo.probe("http://silo.test/") == (True, "Connected to Silo")
    route.mock(return_value=httpx.Response(404))
    assert (await silo.probe("http://silo.test"))[0] is False
    route.mock(side_effect=httpx.ConnectError("x"))
    assert (await silo.probe("http://silo.test"))[1].startswith("Unreachable")


# ---------- Silo tokens at the backend's gates ----------

class _Req:
    def __init__(self, token):
        self.headers = {"X-Plex-Token": token} if token else {}
        self.query_params = {}


async def test_gate_accepts_live_silo_token_even_without_plex(monkeypatch):
    await make_session()
    monkeypatch.setitem(settings._values, "PLEX_URL", "")
    await client_auth.require_plex_user(_Req(TOKEN))
    assert await client_auth.require_plex_account(_Req(TOKEN)) == f"silo:7:{PROFILE}"
    with pytest.raises(HTTPException) as e:
        await client_auth.require_plex_user(_Req("psg_dead"))
    assert e.value.status_code == 401
    with pytest.raises(HTTPException):
        await client_auth.require_plex_account(_Req("psg_dead"))


async def test_silo_callers_have_no_plex_identity():
    assert await client_auth.resolve_caller_identity(TOKEN) is None
    assert await client_auth.plex_user_can_access(TOKEN, "1") is False


async def test_subtitle_prefs_keyed_per_silo_profile():
    await make_session()
    await make_session(token="psg_other", profile_id="p2")
    async with client_for(subtitle_prefs.router) as ac:
        await ac.put("/subtitle-prefs", json={"series_key": "series-tvdb-1", "language": "nl"}, headers=auth())
        mine = await ac.get("/subtitle-prefs", headers=auth())
        theirs = await ac.get("/subtitle-prefs", headers=auth("psg_other"))
    assert mine.json() == {"prefs": {"series-tvdb-1": "nld"}}  # as the streams say it
    assert theirs.json() == {"prefs": {}}


async def test_cast_audio_and_subtitles_refuse_silo(monkeypatch):
    from app import cast_audio, cast_subtitles
    await make_session()
    monkeypatch.setattr(cast_audio, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(cast_subtitles, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    async with client_for(cast_audio.router, cast_subtitles.router) as ac:
        a = await ac.get("/cast/audio", params={"ratingKey": "1"}, headers=auth())
        s = await ac.get("/cast/subtitles", params={"ratingKey": "1", "streamId": 1}, headers=auth())
    assert a.status_code == 501 and s.status_code == 501


# ---------- capabilities and admin ----------

async def test_capabilities_silo_block(monkeypatch):
    async with client_for(capabilities.router) as ac:
        on = (await ac.get("/capabilities")).json()["silo"]
        monkeypatch.setitem(settings._values, "SILO_URL", "")
        off = (await ac.get("/capabilities")).json()["silo"]
    assert on["configured"] is True and on["server_id"] == "srv-1" and on["server_name"] == "Test Silo"
    assert "cast_audio" in on["unsupported"]
    assert off == {"configured": False}


@respx.mock
async def test_admin_config_test_and_status():
    respx.get(f"{SILO}/system/identity").mock(return_value=httpx.Response(200, json={"server_id": "x"}))
    assert await admin.admin_config_test(admin.ConfigTest(service="silo", values={"SILO_URL": "http://silo.test"})) == \
        {"ok": True, "detail": "Connected to Silo"}
    assert await admin._probe_silo() is True
    settings._values["SILO_URL"] = ""
    assert await admin._probe_silo() is None
    assert (await admin.admin_config_test(admin.ConfigTest(service="silo")))["ok"] is False


@respx.mock
async def test_gateway_session_survives_a_restart():
    """Sessions live in SQLite: with every in-memory cache gone (a restart or
    redeploy), the token still resolves and refreshes from the stored row."""
    respx.post(f"{SILO}/auth/login").mock(return_value=httpx.Response(200, json=dict(PAIR, expires_in=60)))
    respx.get(f"{SILO}/profiles").mock(return_value=_profiles(_p(PROFILE, "Ann")))
    ref = respx.post(f"{SILO}/auth/refresh").mock(return_value=httpx.Response(
        200, json={"access_token": "at-after", "refresh_token": "rt-after", "expires_in": 3600}))
    async with client_for(silo.router) as ac:
        token = (await ac.post("/silo/auth/login", json={"username": "u", "password": "p"})).json()["token"]
    silo._session_cache.clear()
    silo._refresh_locks.clear()
    s = await silo.session_for(token)
    assert s is not None and s.identity == f"silo:7:{PROFILE}"
    assert s.access_token == "at-after"  # refreshed ahead of expiry
    assert json.loads(ref.calls.last.request.content) == {"refresh_token": "rt-new"}
    row = await silo._load(silo._digest(token))
    assert row.refresh_token == "rt-after"


# ---------- Silo accounts share the Plex person's per-user stores ----------

PLEX_USERS = ('<MediaContainer><User id="11" title="Annelies" username="Kamperfoelie" email="ann@example.com" '
              'thumb="https://plex.tv/users/aaaa1111/avatar?c=1"/>'
              '<User id="12" title="Bram" username="bram" email="" thumb="https://plex.tv/users/bbbb2222/avatar"/>'
              '<User id="13" title="Twin" username="twin" email="dup@example.com" thumb=""/>'
              '<User id="14" title="Twin2" username="twin2" email="dup@example.com" thumb=""/></MediaContainer>')


def _plex_people_routes():
    respx.get("https://plex.tv/api/v2/user").mock(return_value=httpx.Response(200, json={
        "id": 1, "uuid": "owner-uuid", "email": "owner@example.com", "username": "Owner", "title": "Owner"}))
    respx.get("https://plex.tv/api/users").mock(return_value=httpx.Response(200, text=PLEX_USERS))


def _profiles_route(primary=True):
    return respx.get(f"{SILO}/profiles").mock(return_value=httpx.Response(200, json={"items": [
        {"id": PROFILE, "is_primary": primary}]}))


@respx.mock
async def test_silo_account_links_to_plex_person_by_email_then_username():
    _plex_people_routes()
    _profiles_route()
    by_email = await make_session()  # ann@example.com
    assert await client_auth.linked_plex_account(by_email) == "aaaa1111"
    by_name = await make_session(token="psg_b", user_id="8", email="other@x.com", username="bram")
    assert await client_auth.linked_plex_account(by_name) == "bbbb2222"
    nobody = await make_session(token="psg_c", user_id="9", email="no@x.com", username="ghost")
    assert await client_auth.linked_plex_account(nobody) is None
    twin = await make_session(token="psg_d", user_id="10", email="dup@example.com", username="zzz")
    assert await client_auth.linked_plex_account(twin) is None  # two matches: link nobody


@respx.mock
async def test_linked_silo_and_plex_share_subtitle_prefs():
    respx.get("https://plex.tv/api/v2/user", headers={"X-Plex-Token": "ann-plex"}).mock(
        return_value=httpx.Response(200, json={"uuid": "aaaa1111", "id": 11}))
    _plex_people_routes()
    _profiles_route()
    respx.get("http://plex.test/library/sections").mock(return_value=httpx.Response(200, json={}))
    await make_session()
    async with client_for(subtitle_prefs.router) as ac:
        await ac.put("/subtitle-prefs", json={"series_key": "rk-1", "language": "nl"}, headers=auth("ann-plex"))
        silo_side = await ac.get("/subtitle-prefs", headers=auth())
    assert silo_side.json() == {"prefs": {"rk-1": "nld"}}


@respx.mock
async def test_other_household_profiles_keep_their_own_store():
    _plex_people_routes()
    _profiles_route(primary=False)
    kid = await make_session()
    assert await client_auth.linked_plex_account(kid) is None
    assert await client_auth.linked_plex_account(kid) is None  # cached


@respx.mock
async def test_plex_people_failures():
    respx.get("https://plex.tv/api/v2/user").mock(side_effect=httpx.ConnectError("x"))
    assert await client_auth._plex_people() == []
    settings._values["PLEX_TOKEN"] = ""
    assert await client_auth._plex_people() == []
