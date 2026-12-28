"""The one refresh of copied audio/subtitle preferences at a person's first Silo sign-in."""

import asyncio
import json

import httpx
import pytest
import respx

from app import silo
from app import silo_prefs_copy as pc
from app.config import settings
from app.db import get_db
from tests.silo_helpers import PROFILE, SILO, client_for, make_session, silo_on  # noqa: F401
from tests.test_silo import _plex_people_routes

pytestmark = pytest.mark.usefixtures("silo_on")
PLEX = "http://plex.test"
COPIED = {"language": "en", "subtitle_language": "en", "subtitle_mode": "auto"}


@pytest.fixture(autouse=True)
def _plex_on(monkeypatch, tmp_path):
    monkeypatch.setitem(settings._values, "PLEX_URL", PLEX)
    monkeypatch.setitem(settings._values, "PLEX_TOKEN", "pt")
    monkeypatch.setattr(pc, "import_path", lambda: str(tmp_path / "copied.json"))


async def _import(*people):
    with open(pc.import_path(), "w") as f:
        json.dump({"people": [{"user_id": u, "profile_id": p, "copied": v} for u, p, v in people]}, f)
    return await pc.import_copied()


def _silo_profile(**values):
    """The signed-in person's profile (ann@example.com, Plex account 11); PATCH changes it."""
    state = {"id": PROFILE, "is_primary": True, **COPIED, **values}
    respx.get(f"{SILO}/profiles").mock(side_effect=lambda q: httpx.Response(200, json={"items": [state]}))

    def patch(request):
        state.update({k: v or "" for k, v in json.loads(request.content).items()})
        return httpx.Response(200, json=state)
    return respx.patch(f"{SILO}/profiles/{PROFILE}").mock(side_effect=patch)


def _plex(audio="nl", sub="nl", mode=2, auto=True, account=11):
    _plex_people_routes()
    return respx.get(f"{PLEX}/accounts").mock(return_value=httpx.Response(200, json={"MediaContainer": {"Account": [
        {"id": 1, "defaultAudioLanguage": "de", "autoSelectAudio": True, "defaultSubtitleLanguage": "de", "subtitleMode": 0},
        {"id": account, "defaultAudioLanguage": audio, "autoSelectAudio": auto, "defaultSubtitleLanguage": sub,
         "subtitleMode": mode}]}}))


async def _outcome():
    db = await get_db()
    try:
        await pc._ensure(db)
        row = await (await db.execute("SELECT outcome FROM silo_prefs_copied")).fetchone()
        return row and row["outcome"]
    finally:
        await db.close()


@respx.mock
async def test_unchanged_values_are_refreshed_once():
    await _import(("7", PROFILE, COPIED))
    patch, plex = _silo_profile(), _plex()
    s = await make_session()
    await pc.refresh(s)
    assert json.loads(patch.calls[0].request.content) == {
        "language": "nl", "subtitle_language": "nl", "subtitle_mode": "always"}
    assert patch.calls[0].request.headers["authorization"] == "Bearer at-1"  # their own session
    assert await _outcome() == "refreshed from Plex"
    # Never again: not after another change on Plex, nor after importing the file again.
    plex.mock(return_value=httpx.Response(500))
    assert await _import(("7", PROFILE, COPIED)) == 0
    await pc.refresh(s)
    assert patch.call_count == 1 and plex.call_count == 1


@respx.mock
@pytest.mark.parametrize("plex,want", [
    (dict(audio="eng", sub="en", mode=1), None),                         # the same: nothing to write
    (dict(audio="de", sub="de", mode=0, auto=False),
     {"language": None, "subtitle_language": "de", "subtitle_mode": "off"}),   # no automatic audio choice
])
async def test_plex_values_in_silo_terms(plex, want):
    await _import(("7", PROFILE, COPIED))
    patch = _silo_profile()
    _plex(**plex)
    await pc.refresh(await make_session())
    assert ([json.loads(c.request.content) for c in patch.calls] == ([want] if want else []))
    assert await _outcome() == ("refreshed from Plex" if want else "still the same on Plex")


@respx.mock
@pytest.mark.parametrize("own", [{"language": "fr"}, {"subtitle_language": ""}, {"subtitle_mode": "off"}])
async def test_values_changed_in_silo_are_never_touched(own):
    await _import(("7", PROFILE, COPIED))
    patch = _silo_profile(**own)
    _plex()
    s = await make_session()
    await pc.refresh(s)
    assert not patch.called and await _outcome() == "left alone, changed in Silo"
    _silo_profile()  # set back by hand: still theirs
    await pc.refresh(s)
    assert not patch.called


@respx.mock
@pytest.mark.parametrize("trouble", ["server down", "plex.tv down", "odd mode", "write refused"])
async def test_trouble_is_retried_at_the_next_sign_in(trouble):
    await _import(("7", PROFILE, COPIED))
    patch, accounts = _silo_profile(), _plex()
    s = await make_session()
    if trouble == "server down":
        accounts.mock(side_effect=httpx.ConnectError("down"))
    elif trouble == "plex.tv down":
        respx.get("https://plex.tv/api/v2/user").mock(side_effect=httpx.ConnectError("down"))
    elif trouble == "odd mode":
        _plex(mode=9)
    else:
        patch.side_effect = None
        patch.mock(return_value=httpx.Response(500))
    await pc._quietly(s)
    assert await _outcome() is None
    from app import client_auth
    client_auth._plex_people_cache.update(expiry=0.0, people=[])
    patch = _silo_profile()
    _plex()
    before = patch.call_count
    await pc._quietly(s)
    assert patch.call_count == before + 1 and await _outcome() == "refreshed from Plex"


@respx.mock
async def test_nobody_on_plex_matches():
    await _import(("9", PROFILE, COPIED))
    patch, accounts = _silo_profile(), _plex()
    await pc.refresh(await make_session(user_id="9", email="no@example.com", username="ghost"))
    assert not patch.called and not accounts.called and await _outcome() is None
    # Known on plex.tv but not in the server's list.
    await _import(("7", PROFILE, COPIED))
    _plex(account=99)
    await pc.refresh(await make_session())
    assert not patch.called


@respx.mock
async def test_no_record_or_another_profile_is_left_alone():
    s = await make_session()
    await pc.refresh(s)  # no record at all; any request would fail the test
    await _import(("7", "another-profile", COPIED), ("8", PROFILE, COPIED))
    await pc.refresh(s)
    assert not respx.calls


@respx.mock
async def test_sign_in_neither_waits_nor_fails(monkeypatch):
    respx.post(f"{SILO}/auth/login").mock(return_value=httpx.Response(200, json={
        "access_token": "at", "refresh_token": "rt", "expires_in": 3600, "user": {"id": "7", "username": "ann"}}))
    respx.get(f"{SILO}/profiles").mock(return_value=httpx.Response(200, json={"items": [{"id": PROFILE, "name": "Ann"}]}))
    gate, seen = asyncio.Event(), []

    async def slow_and_broken(s):
        seen.append(s.identity)
        await gate.wait()
        raise RuntimeError("broken")
    monkeypatch.setattr(pc, "refresh", slow_and_broken)
    async with client_for(silo.router) as ac:
        r = await ac.post("/silo/auth/login", json={"username": "ann", "password": "pw"})
    assert r.status_code == 200 and r.json()["token"]
    await asyncio.sleep(0)
    assert seen == [f"silo:7:{PROFILE}"] and len(pc._running) == 1
    gate.set()
    await asyncio.gather(*pc._running)
    await asyncio.sleep(0)
    assert not pc._running


@pytest.mark.parametrize("content", ["{broken", "[]", '{"people": [{"user_id": "7"}]}'])
async def test_unreadable_import_is_skipped(content):
    assert await pc.import_copied() == 0  # no file
    with open(pc.import_path(), "w") as f:
        f.write(content)
    assert await pc.import_copied() == 0 and await _outcome() is None


def test_import_sits_next_to_the_database():
    import importlib
    import os
    from app import config
    assert importlib.reload(pc).import_path() == os.path.join(os.path.dirname(config.DB_PATH), "silo-prefs-copied.json")
