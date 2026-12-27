"""Shared fixtures for the Silo tests: a configured Silo, a signed-in session."""

import time

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

from app import silo
from app.config import settings

SILO = "http://silo.test/api/v2"
TOKEN = "psg_test-token"
PROFILE = "p1"


@pytest.fixture
def silo_on(monkeypatch):
    monkeypatch.setitem(settings._values, "SILO_URL", "http://silo.test")
    silo._server_cache.update(expiry=time.time() + 600,
                              info={"server_id": "srv-1", "server_name": "Test Silo",
                                    "installation_id": "inst-1"})
    yield


async def make_session(token: str = TOKEN, expiry_in: float = 3600, profile_token=None, **kw):
    s = silo.SiloSession(token_hash=silo._digest(token), user_id="7", username="ann",
                         email="ann@example.com", profile_id=PROFILE, profile_name="Ann",
                         profile_avatar=None, profile_token=profile_token,
                         access_token="at-1", access_expiry=time.time() + expiry_in,
                         refresh_token="rt-1", device_id="dev-1")
    for k, v in kw.items():
        setattr(s, k, v)
    await silo._save(s)
    return s


def client_for(*routers) -> httpx.AsyncClient:
    from app import auth_provider
    app = FastAPI()
    auth_provider.install(app)
    for r in routers:
        app.include_router(r)
    return httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def auth(token: str = TOKEN) -> dict:
    return {"X-Plex-Token": token, "Accept": "application/json"}
