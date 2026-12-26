"""HolyArrs asks credited to the person: Silo sign-in at gateway login, the Plex
PIN link, and the owner-key fallback in every failure case."""

import json

import httpx
import pytest
import respx

from app import holyarrs, holyarrs_people as hp, overseerr, silo
from app.client_auth import require_plex_user_token
from app.config import settings
from tests.silo_helpers import SILO, TOKEN, client_for, make_session, silo_on  # noqa: F401

HA = "http://holyarrs.test/api/v1"
OK_SESSION = {"set-cookie": "holyarrs_session=sess-1; Path=/; HttpOnly"}


@pytest.fixture(autouse=True)
async def _ha(monkeypatch, silo_on):
    monkeypatch.setitem(settings._values, "HOLYARRS_URL", "http://holyarrs.test")
    monkeypatch.setitem(settings._values, "HOLYARRS_API_KEY", "ha-key")
    monkeypatch.setitem(settings._values, "REQUESTS_BACKEND", "holyarrs")
    holyarrs._owned_cache.update(expiry=0.0, marks={})
    db = await hp.get_db()
    try:
        await hp._ensure(db)
        await db.execute("DELETE FROM holyarrs_people")
        await db.commit()
    finally:
        await db.close()
    monkeypatch.setattr(hp.asyncio, "sleep", _no_sleep)

    async def plex_identity(token):
        return {"plex_id": 4242, "email": "p@example.com"} if token == "plex-tok" else None
    monkeypatch.setattr("app.client_auth.resolve_caller_identity", plex_identity)


async def _no_sleep(_):
    return None


def _owner_ask():
    return respx.post(f"{HA}/asks", headers={"X-Api-Key": "ha-key"}).mock(
        return_value=httpx.Response(201, json={"id": 1, "by": "owner"}))


def _person_ask(status=201, extra_headers=None):
    return respx.post(f"{HA}/asks", headers={"X-CSRF-Token": "csrf-1"}).mock(
        return_value=httpx.Response(status, json={"id": 2, "by": "person"}, headers=extra_headers or {}))


async def _request(token):
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(overseerr.router)
    app.dependency_overrides[require_plex_user_token] = lambda: token
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as ac:
        return await ac.post("/overseerr/request", json={"tmdb_id": 438631, "media_type": "movie"})


# ---------- Silo ----------

@respx.mock
async def test_silo_login_signs_in_to_holyarrs_and_asks_as_them():
    respx.post(f"{SILO}/auth/login").mock(return_value=httpx.Response(200, json={
        "access_token": "at", "refresh_token": "rt", "expires_in": 3600, "user": {"id": "7", "username": "ann"}}))
    respx.get(f"{SILO}/profiles").mock(return_value=httpx.Response(200, json={"items": [{"id": "p1", "name": "Ann"}]}))
    ha_login = respx.post(f"{HA}/auth/media-server/silo").mock(return_value=httpx.Response(
        200, json={"name": "ann", "csrf": "csrf-1"}, headers=OK_SESSION))
    async with client_for(silo.router) as ac:
        token = (await ac.post("/silo/auth/login", json={"username": "ann", "password": "pw"})).json()["token"]
    import asyncio
    for _ in range(20):
        if await hp._get("silo:7"):
            break
        await asyncio.sleep(0.01)
    assert json.loads(ha_login.calls[0].request.content) == {"name": "ann", "password": "pw"}
    person = _person_ask(extra_headers={"set-cookie": "holyarrs_session=sess-2; Path=/"})
    owner = _owner_ask()
    r = await _request(token)
    assert r.json() == {"status": "requested", "detail": {"id": 2, "by": "person"}}
    assert person.calls[0].request.headers["Cookie"] == "holyarrs_session=sess-1"
    assert json.loads(person.calls[0].request.content) == {"id": "tmdb:438631", "kind": "movie"}
    assert not owner.called
    assert json.loads((await hp._get("silo:7"))["cookies"]) == {"holyarrs_session": "sess-2"}  # rotated


@respx.mock
async def test_silo_session_expired_falls_back_to_owner():
    await make_session()
    await hp._put("silo:7", {"holyarrs_session": "old"}, "csrf-1")
    _person_ask(status=401)
    owner = _owner_ask()
    r = await _request(TOKEN)
    assert r.json()["detail"]["by"] == "owner" and owner.called
    assert (await hp._get("silo:7"))["cookies"] is None
    again = await _request(TOKEN)  # no session now: straight to the owner key
    assert again.json()["detail"]["by"] == "owner"


@respx.mock
async def test_silo_sign_in_refused_or_unreachable():
    route = respx.post(f"{HA}/auth/media-server/silo")
    route.mock(return_value=httpx.Response(403, json={"error": "not allowed"}))
    assert await hp.sign_in_silo("7", "ann", "pw") is False
    route.mock(return_value=httpx.Response(200, json={"two_factor": True, "ticket": "t"}))
    assert await hp.sign_in_silo("7", "ann", "pw") is False
    route.mock(return_value=httpx.Response(200, text="not json"))
    assert await hp.sign_in_silo("7", "ann", "pw") is False
    route.mock(side_effect=httpx.ConnectError("down"))
    assert await hp.sign_in_silo("7", "ann", "pw") is False
    settings._values["HOLYARRS_URL"] = ""
    assert await hp.sign_in_silo("7", "ann", "pw") is False
    assert await hp.person_for(TOKEN) is None


# ---------- Plex ----------

def _plex_start():
    return respx.post(f"{HA}/auth/plex/start").mock(return_value=httpx.Response(200, json={
        "id": 99, "auth_url": "https://app.plex.tv/auth#?clientID=ha-client&code=ABCD&context%5Bdevice%5D%5Bproduct%5D=HolyArrs"},
        headers={"set-cookie": "holyarrs_plex_99=pinsecret; Path=/"}))


@respx.mock
async def test_plex_pin_link_then_ask_as_them():
    _plex_start()
    link = respx.put(hp.PLEX_LINK_URL).mock(return_value=httpx.Response(204))
    finish = respx.post(f"{HA}/auth/plex/finish").mock(side_effect=[
        httpx.Response(202, json={"waiting": True}),
        httpx.Response(200, json={"name": "pat", "csrf": "csrf-1"}, headers=OK_SESSION)])
    person = _person_ask()
    r = await _request("plex-tok")
    assert r.json()["detail"]["by"] == "person"
    req = link.calls[0].request
    assert req.headers["X-Plex-Token"] == "plex-tok" and req.headers["X-Plex-Client-Identifier"] == "ha-client"
    assert req.content == b"code=ABCD"
    assert finish.calls[0].request.headers["Cookie"] == "holyarrs_plex_99=pinsecret"
    assert json.loads(finish.calls[1].request.content) == {"id": 99}
    assert person.calls[0].request.headers["Cookie"] == "holyarrs_session=sess-1"
    # The session is kept: the next ask skips the PIN.
    await _request("plex-tok")
    assert link.call_count == 1


@respx.mock
async def test_plex_server_scoped_token_falls_back_and_waits():
    start = _plex_start()
    respx.put(hp.PLEX_LINK_URL).mock(return_value=httpx.Response(401))
    owner = _owner_ask()
    r = await _request("plex-tok")
    assert r.json()["detail"]["by"] == "owner" and owner.called
    await _request("plex-tok")
    assert start.call_count == 1  # not retried within the hour
    assert (await hp._get("plex:4242"))["failed_until"] > 0


@respx.mock
async def test_plex_flow_failures_fall_back():
    owner = _owner_ask()
    route = respx.post(f"{HA}/auth/plex/start")
    route.mock(return_value=httpx.Response(404, json={"error": "off"}))
    assert await hp.plex_session(1, "plex-tok") is None
    route.mock(return_value=httpx.Response(200, json={"id": 5, "auth_url": "https://app.plex.tv/auth#?nothing=1"}))
    assert await hp.plex_session(2, "plex-tok") is None
    _plex_start()
    respx.put(hp.PLEX_LINK_URL).mock(return_value=httpx.Response(204))
    respx.post(f"{HA}/auth/plex/finish").mock(return_value=httpx.Response(403, json={"error": "not allowed"}))
    assert await hp.plex_session(3, "plex-tok") is None
    respx.post(f"{HA}/auth/plex/start").mock(side_effect=httpx.ConnectError("x"))
    assert await hp.plex_session(4, "plex-tok", force=True) is None
    # An unknown caller (no Plex identity) asks with the owner key.
    r = await _request("other-tok")
    assert r.json()["detail"]["by"] == "owner" and owner.called


@respx.mock
async def test_plex_session_ended_relinks_once():
    await hp._put("plex:4242", {"holyarrs_session": "old"}, "csrf-old")
    respx.post(f"{HA}/asks", headers={"X-CSRF-Token": "csrf-old"}).mock(return_value=httpx.Response(401))
    _plex_start()
    respx.put(hp.PLEX_LINK_URL).mock(return_value=httpx.Response(204))
    respx.post(f"{HA}/auth/plex/finish").mock(return_value=httpx.Response(
        200, json={"name": "pat", "csrf": "csrf-1"}, headers=OK_SESSION))
    person = _person_ask()
    r = await _request("plex-tok")
    assert r.json()["detail"]["by"] == "person" and person.called


@respx.mock
async def test_person_ask_errors_use_the_owner_key(monkeypatch):
    await hp._put("plex:4242", {"holyarrs_session": "s"}, "csrf-1")
    route = _person_ask(status=422)
    owner = _owner_ask()
    assert (await _request("plex-tok")).json()["detail"]["by"] == "owner"
    route.mock(side_effect=httpx.ConnectError("x"))
    assert (await _request("plex-tok")).json()["detail"]["by"] == "owner"
    assert owner.call_count == 2

    async def boom(token):
        raise RuntimeError("x")
    monkeypatch.setattr(hp, "person_for", boom)
    assert await hp.ask("plex-tok", {}) is None


async def test_no_token_no_person():
    assert await hp.person_for(None) is None
