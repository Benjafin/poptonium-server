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


# ---------- Plex callers and failures ----------

@respx.mock
async def test_plex_callers_ask_with_the_owner_key():
    owner = _owner_ask()
    assert await hp.person_for("plex-tok") is None
    r = await _request("plex-tok")
    assert r.json()["detail"]["by"] == "owner" and owner.called


@respx.mock
async def test_person_ask_errors_use_the_owner_key(monkeypatch):
    await make_session()
    await hp._put("silo:7", {"holyarrs_session": "s"}, "csrf-1")
    route = _person_ask(status=422)
    owner = _owner_ask()
    assert (await _request(TOKEN)).json()["detail"]["by"] == "owner"
    route.mock(side_effect=httpx.ConnectError("x"))
    assert (await _request(TOKEN)).json()["detail"]["by"] == "owner"
    assert owner.call_count == 2

    async def boom(token):
        raise RuntimeError("x")
    monkeypatch.setattr(hp, "person_for", boom)
    assert await hp.ask(TOKEN, {}) is None


async def test_no_token_no_person():
    assert await hp.person_for(None) is None


# ---------- alert address ----------

ALERTS = {"email": "", "discord_id": "42", "pushover_key": "pk", "new_episodes": True}


@pytest.fixture
async def _fresh_offers():
    await hp._email_offered("silo:7")
    db = await hp.get_db()
    try:
        await db.execute("DELETE FROM holyarrs_email_offered")
        await db.commit()
    finally:
        await db.close()


def _mock_sign_in():
    respx.post(f"{HA}/auth/media-server/silo").mock(return_value=httpx.Response(
        200, json={"name": "ann", "csrf": "csrf-1"}, headers=OK_SESSION))


@respx.mock
async def test_first_sign_in_fills_an_empty_alert_address_once(_fresh_offers):
    _mock_sign_in()
    get = respx.get(f"{HA}/my/alerts").mock(return_value=httpx.Response(
        200, json=ALERTS, headers={"set-cookie": "holyarrs_session=sess-2; Path=/"}))
    put = respx.put(f"{HA}/my/alerts").mock(return_value=httpx.Response(200, json=ALERTS))
    assert await hp.sign_in_silo("7", "ann", "pw", "ann@example.com")
    sent = put.calls[0].request
    assert json.loads(sent.content) == {**ALERTS, "email": "ann@example.com"}  # the rest unchanged
    assert get.calls[0].request.headers["Cookie"] == "holyarrs_session=sess-1"
    assert sent.headers["Cookie"] == "holyarrs_session=sess-2" and sent.headers["X-CSRF-Token"] == "csrf-1"
    # They clear it later: the next sign-in leaves it empty.
    assert await hp.sign_in_silo("7", "ann", "pw", "ann@example.com")
    assert get.call_count == 1 and put.call_count == 1


@respx.mock
async def test_a_set_alert_address_is_never_changed_even_after_clearing(_fresh_offers):
    _mock_sign_in()
    get = respx.get(f"{HA}/my/alerts").mock(return_value=httpx.Response(200, json={**ALERTS, "email": "own@example.com"}))
    put = respx.put(f"{HA}/my/alerts").mock(return_value=httpx.Response(200, json={}))
    await hp.sign_in_silo("7", "ann", "pw", "ann@example.com")
    get.mock(return_value=httpx.Response(200, json=ALERTS))
    await hp.sign_in_silo("7", "ann", "pw", "ann@example.com")
    assert not put.called


@respx.mock
@pytest.mark.parametrize("email", [None, "", "  "])
async def test_no_silo_address_nothing_to_offer(email, _fresh_offers):
    _mock_sign_in()  # an alerts call would fail the test: it is not mocked
    assert await hp.sign_in_silo("7", "ann", "pw", email)
    assert not await hp._email_offered("silo:7")


@respx.mock
@pytest.mark.parametrize("broken", ["get", "put", "down", "shape"])
async def test_alert_address_trouble_never_breaks_the_sign_in(broken, _fresh_offers):
    _mock_sign_in()
    get = respx.get(f"{HA}/my/alerts").mock(return_value=httpx.Response(200, json=ALERTS))
    put = respx.put(f"{HA}/my/alerts").mock(return_value=httpx.Response(200, json=ALERTS))
    if broken == "get":
        get.mock(return_value=httpx.Response(500))
    elif broken == "put":
        put.mock(return_value=httpx.Response(400))
    elif broken == "down":
        get.mock(side_effect=httpx.ConnectError("x"))
    else:
        get.mock(return_value=httpx.Response(200, json=["odd"]))
    assert await hp.sign_in_silo("7", "ann", "pw", "ann@example.com")
    assert not await hp._email_offered("silo:7")  # tried again at the next sign-in
    assert (await hp._get("silo:7"))["cookies"]
