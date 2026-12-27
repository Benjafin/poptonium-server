"""AUTH_PROVIDER: the admin picks Plex, Silo or both for app sign-in."""

import httpx
import pytest
import respx

from app import admin, auth_provider, capabilities, plex_proxy, sections, silo, silo_gateway, subtitle_prefs
from app.config import settings
from tests.silo_helpers import SILO, TOKEN, auth, client_for, make_session, silo_on  # noqa: F401

pytestmark = pytest.mark.usefixtures("silo_on")

MISMATCH = lambda req: {"error": "auth_provider_mismatch", "required": req}  # noqa: E731


@pytest.fixture(autouse=True)
async def _session():
    await make_session()


def _provider(monkeypatch, value):
    monkeypatch.setitem(settings._values, "AUTH_PROVIDER", value)


def test_values_and_fallbacks(monkeypatch):
    assert auth_provider.current() == "both"  # empty
    for v, want in (("PLEX", "plex"), ("silo", "silo"), ("both", "both"), ("nonsense", "both")):
        _provider(monkeypatch, v)
        assert auth_provider.current() == want
    _provider(monkeypatch, "silo")
    monkeypatch.setitem(settings._values, "SILO_URL", "")
    assert auth_provider.current() == "both"  # never lock everyone out


async def test_capabilities_reports_it(monkeypatch):
    async with client_for(capabilities.router) as ac:
        both = (await ac.get("/capabilities")).json()["auth_provider"]
        _provider(monkeypatch, "silo")
        only_silo = (await ac.get("/capabilities")).json()["auth_provider"]
    assert both == "both" and only_silo == "silo"


async def test_admin_save_validation(monkeypatch):
    with pytest.raises(Exception) as e:
        await admin.admin_config_put({"AUTH_PROVIDER": "jellyfin"})
    assert "plex, silo or both" in str(e.value.detail)
    monkeypatch.setitem(settings._values, "SILO_URL", "")
    with pytest.raises(Exception) as e:
        await admin.admin_config_put({"AUTH_PROVIDER": "silo"})
    assert "Silo URL" in e.value.detail
    with pytest.raises(Exception):  # both in one patch: still needs the URL
        await admin.admin_config_put({"AUTH_PROVIDER": "silo", "SILO_URL": " "})
    out = await admin.admin_config_put({"AUTH_PROVIDER": "Silo", "SILO_URL": "http://silo.test"})
    assert out["AUTH_PROVIDER"] == "silo"
    with pytest.raises(Exception):  # can't remove Silo while it is the only sign-in
        await admin.admin_config_put({"SILO_URL": ""})
    assert (await admin.admin_config_put({"AUTH_PROVIDER": ""}))["AUTH_PROVIDER"] == ""


@respx.mock
async def test_silo_only_refuses_plex_tokens(monkeypatch):
    _provider(monkeypatch, "silo")
    plex = respx.get("http://plex.test/library/sections").mock(return_value=httpx.Response(200, json={}))
    async with client_for(subtitle_prefs.router, plex_proxy.router) as ac:
        prefs = await ac.get("/subtitle-prefs", headers=auth("plex-token"))
        proxy = await ac.get("/plex/library/sections", headers=auth("plex-token"))
        mine = await ac.get("/subtitle-prefs", headers=auth())
        none = await ac.get("/plex/library/sections")
    assert prefs.status_code == proxy.status_code == 403
    assert prefs.json() == proxy.json() == MISMATCH("silo")
    assert mine.status_code == 200 and not plex.called
    assert none.status_code == 401  # no token at all: the usual answer


@respx.mock
async def test_plex_only_refuses_silo_tokens_and_sign_in(monkeypatch):
    _provider(monkeypatch, "plex")
    respx.get("http://plex.test/library/sections").mock(return_value=httpx.Response(200, json={}))
    async with client_for(subtitle_prefs.router, silo.router, silo_gateway.router, sections.router) as ac:
        prefs = await ac.get("/subtitle-prefs", headers=auth())
        gw = await ac.get("/silo/library/sections", headers=auth())
        art = await ac.get("/silo/library/metadata/x/poster_url/0", headers=auth())
        login = await ac.post("/silo/auth/login", json={"username": "u", "password": "p"})
        resolved = await ac.get("/sections/resolved", headers=auth())
        plex_ok = await ac.get("/subtitle-prefs", headers=auth("plex-token"))
        logout = await ac.post("/silo/auth/logout", headers=auth("psg_unknown"))
        ident = await ac.get("/silo/identity")
    for r in (prefs, gw, art, login, resolved):
        assert r.status_code == 403 and r.json() == MISMATCH("plex")
    assert plex_ok.status_code != 403
    assert logout.status_code == 200  # signing out always works
    assert ident.status_code == 200   # open endpoints stay open


async def test_admin_session_passes_whatever_the_provider(monkeypatch):
    from app import client_auth
    _provider(monkeypatch, "silo")

    async def admin_yes(request):
        return True
    monkeypatch.setattr("app.auth.has_admin_session", admin_yes)
    monkeypatch.setattr("app.auth.check_admin_csrf", lambda request: None)

    class R:
        headers = {"X-Plex-Token": "plex-token"}
        query_params = {}
    await client_auth.require_admin_or_plex_user(R())  # no exception


def test_server_installs_the_handler():
    from app.server import app
    assert auth_provider.Mismatch in app.exception_handlers
