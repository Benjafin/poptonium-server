"""Cast and crew photos on Silo: full signed addresses the apps load without a token."""

import json
import time

import httpx
import pytest
import respx

from app import share, silo, silo_people
from app import silo_gateway as gw
from app import silo_map as sm
from app import silo_playback as pb
from app.config import settings
from app.db import get_db
from tests.silo_helpers import SILO, TOKEN, auth, client_for, make_session, silo_on  # noqa: F401
from tests.test_silo_gateway import MOVIE, SERIES, VERSION

pytestmark = pytest.mark.usefixtures("silo_on")
PID = "158065487506873780"
HOST = "http://silo.test"


def link(name="2037", rev="aaaaaaaaaaaa", exp=None, sig="1"):
    return f"/api/v2/artwork/tmdb/people/{name}/profile/w500.{rev}.webp?exp={exp or int(time.time()) + 86400}&sig={sig}"


def film(**kw):
    return dict(MOVIE, versions=[VERSION], cast=[
        {"name": "Cillian", "character": "Robert", "person_id": PID, "photo_url": link(**kw)},
        {"name": "Nobody", "character": "Extra", "person_id": "5"}], crew=[
        {"name": "Nolan", "job": "Director", "person_id": "6", "photo_url": link("525")},
        {"name": "Nolan", "job": "Writer", "person_id": "6", "photo_url": link("525")},
        {"name": "Kai", "job": "Screenplay", "person_id": "7"}])


@pytest.fixture(autouse=True)
async def _session():
    await make_session()


def mock_film(**kw):
    respx.get(f"{SILO}/catalog/items/movie-tmdb-1").mock(return_value=httpx.Response(200, json=film(**kw)))


def mock_image(name="2037", content=b"face", status=200, ctype="image/webp"):
    return respx.get(url__startswith=f"{HOST}/api/v2/artwork/tmdb/people/{name}/").mock(
        return_value=httpx.Response(status, content=content, headers={"content-type": ctype}))


def client():
    return client_for(gw.router, silo_people.router, pb.router, share.router)


async def _detail(ac, prefix="", **headers):
    r = await ac.get(f"{prefix}/silo/library/metadata/movie-tmdb-1", headers={**auth(), **headers})
    return r.json()["MediaContainer"]["Metadata"][0]


@respx.mock
async def test_cast_and_crew_get_full_addresses_that_load_without_a_token():
    mock_film()
    mock_image()
    mock_image("525", b"nolan")
    async with client() as ac:
        m = await _detail(ac)
        thumb = m["Role"][0]["thumb"]
        assert thumb.startswith(f"http://t/silo/people/{PID}/aaaaaaaaaaaa/") and TOKEN not in thumb
        img = await ac.get(thumb)
        crew = await ac.get(m["Director"][0]["thumb"])
        # The image transcoder takes the same address.
        via = await ac.get("/silo/photo/:/transcode", params={"url": thumb, "width": 200})
    assert img.status_code == 200 and img.content == b"face" and img.headers["content-type"] == "image/webp"
    assert "immutable" in img.headers["cache-control"]
    assert crew.content == b"nolan" and via.content == b"face"
    assert m["Writer"][0] == {"tag": "Nolan", "thumb": m["Director"][0]["thumb"]}
    # No photo: no thumb at all, so the apps show their placeholder.
    assert "thumb" not in m["Role"][1] and m["Writer"][1] == {"tag": "Kai"}


@respx.mock
@pytest.mark.parametrize("headers,path,want", [
    ({"X-Forwarded-Host": "watch2.example", "X-Forwarded-Proto": "https"}, "/poptonium/", "https://watch2.example/poptonium"),
    ({"X-Forwarded-Host": "a.example, b.example", "X-Forwarded-Proto": "https, http"}, "/", "https://a.example"),
    ({"Host": "192.168.1.16:3655"}, "/", "http://192.168.1.16:3655"),
    ({"X-Forwarded-Host": "evil.example/x?", "X-Forwarded-Proto": "javascript"}, "/", "http://t"),
])
async def test_address_is_the_one_the_caller_used(headers, path, want):
    from fastapi import Request
    scope = {"type": "http", "method": "GET", "scheme": "http", "path": f"{path}silo/x", "query_string": b"",
             "server": ("t", 80), "headers": [(k.lower().encode(), v.encode()) for k, v in
                                               {"Host": "t", **headers}.items()]}
    assert silo_people.base_url(Request(scope)) == want


@respx.mock
async def test_expired_link_is_renewed_with_a_session_of_the_same_profile():
    mock_film(exp=1)
    mock_image()
    person = respx.get(f"{SILO}/catalog/people/{PID}").mock(return_value=httpx.Response(200, json={
        "id": PID, "photo_url": link(sig="new")}))
    async with client() as ac:
        thumb = (await _detail(ac))["Role"][0]["thumb"]
        first = await ac.get(thumb)
        await ac.get(thumb)
        assert first.content == b"face" and person.call_count == 1  # the new link is kept
        sm.art_seen.clear()  # a restart
        silo_people._secret.clear()
        assert (await ac.get(thumb)).content == b"face" and person.call_count == 2
        assert person.calls[0].request.headers["authorization"] == "Bearer at-1"
        # Another device of the profile keeps it going; without any session it ends.
        await make_session(token="psg_other", access_token="at-2")
        await silo._delete(silo._digest(TOKEN))
        sm.art_seen.clear()
        assert (await ac.get(thumb)).content == b"face"
        assert person.calls[2].request.headers["authorization"] == "Bearer at-2"
        await silo._delete(silo._digest("psg_other"))
        sm.art_seen.clear()
        assert (await ac.get(thumb)).status_code == 404 and person.call_count == 3


@respx.mock
async def test_a_link_silo_refuses_is_renewed_and_errors_are_never_served_as_images():
    mock_film()
    image = mock_image()
    image.side_effect = [httpx.Response(404, json={"title": "Not found"}),
                         httpx.Response(200, content=b"face", headers={"content-type": "image/webp"})]
    person = respx.get(f"{SILO}/catalog/people/{PID}").mock(return_value=httpx.Response(200, json={
        "photo_url": link(sig="new")}))
    async with client() as ac:
        thumb = (await _detail(ac))["Role"][0]["thumb"]
        assert (await ac.get(thumb)).content == b"face"
        image.side_effect = None
        mock_image(status=200, ctype="application/json", content=b"{}")
        assert (await ac.get(thumb)).status_code == 404
        mock_image(status=500)
        assert (await ac.get(thumb)).status_code == 502
        image.side_effect = httpx.ConnectError("down")
        assert (await ac.get(thumb)).status_code == 502
        sm.art_seen.clear()
        for answer, want in ((httpx.Response(200, json={"id": PID}), 404), (httpx.Response(404), 404),
                             (httpx.Response(200, json={"photo_url": "https://elsewhere/x.jpg"}), 404),
                             (httpx.Response(500), 502)):
            person.mock(return_value=answer)
            assert (await ac.get(thumb)).status_code == want
        person.mock(return_value=httpx.Response(401))
        respx.post(f"{SILO}/auth/refresh").mock(return_value=httpx.Response(401))
        assert (await ac.get(thumb)).status_code == 404


@respx.mock
async def test_only_signed_addresses_work(monkeypatch):
    mock_film()
    mock_image()
    async with client() as ac:
        thumb = (await _detail(ac))["Role"][0]["thumb"]
        calls = len(respx.calls)
        head, ref = thumb.rsplit("/", 1)
        viewer, sig = ref.split(".")
        for bad in (f"{head}/{viewer}.{'0' * 32}", f"{head}/{viewer}", f"{head}/{'0' * 16}.{sig}",
                    thumb.replace(PID, "6"), thumb.replace("aaaaaaaaaaaa", "bbbbbbbbbbbb"), f"{head}/{viewer}.%C3%A9"):
            assert (await ac.get(bad)).status_code == 404
        assert len(respx.calls) == calls  # refused before anything is asked of Silo
        monkeypatch.setitem(settings._values, "AUTH_PROVIDER", "plex")
        assert (await ac.get(thumb)).status_code == 403
        monkeypatch.setitem(settings._values, "AUTH_PROVIDER", "")
        monkeypatch.setitem(settings._values, "SILO_URL", "")
        assert (await ac.get(thumb)).status_code == 404


@respx.mock
async def test_people_search():
    respx.get(f"{SILO}/catalog").mock(return_value=httpx.Response(200, json={"items": []}))
    respx.get(f"{SILO}/catalog/people").mock(return_value=httpx.Response(200, json={"items": [
        {"id": PID, "name": "Cillian", "photo_url": link()}, {"id": "5", "name": "Nobody"}]}))
    mock_image()
    async with client() as ac:
        r = await ac.get("/silo/hubs/search", params={"query": "ci"}, headers=auth())
        found = r.json()["MediaContainer"]["Hub"][0]["Directory"]
        assert (await ac.get(found[0]["thumb"])).content == b"face"
    assert "thumb" not in found[1] and found[1]["tag"] == "Nobody"


@respx.mock
async def test_stored_play_queue_follows_the_address_of_each_request():
    mock_film()
    async with client() as ac:
        made = await ac.post("/silo/playQueues", params={"uri": "server://x/library/metadata/movie-tmdb-1"}, headers=auth())
        qid = made.json()["MediaContainer"]["playQueueID"]
        again = await ac.get(f"/silo/playQueues/{qid}", headers={
            **auth(), "X-Forwarded-Host": "watch2.example", "X-Forwarded-Proto": "https"})
    one, two = (r.json()["MediaContainer"]["Metadata"][0]["Role"][0]["thumb"] for r in (made, again))
    assert one.startswith("http://t/silo/people/") and two == one.replace("http://t", "https://watch2.example")
    db = await get_db()
    try:
        row = await (await db.execute("SELECT items FROM silo_play_queues WHERE id = ?", (qid,))).fetchone()
    finally:
        await db.close()
    assert json.loads(row["items"])[0]["Role"][0]["thumb"] == f"/people/{PID}/aaaaaaaaaaaa"


@respx.mock
async def test_share_page_shows_cast_photos(monkeypatch):
    monkeypatch.setitem(settings._values, "PUBLIC_URL", "https://pop.example/poptonium")
    monkeypatch.setitem(settings._values, "PLEX_URL", "")
    mock_film()
    mock_image()
    async with client() as ac:
        slug = (await ac.post("/share", json={"rating_key": "movie-tmdb-1"}, headers=auth())).json()["slug"]
        page = (await ac.get(f"/s/{slug}")).text
        src = page.split('<div class="face"><img src="')[1].split('"')[0]
        assert src.startswith(f"https://pop.example/poptonium/s/people/{PID}/")
        assert (await ac.get(src.replace("https://pop.example/poptonium", ""))).content == b"face"
    assert "<span>N</span>" in page  # no photo: initials


def test_person_ref_edges():
    assert sm.person_ref(None, "1") is None and sm.person_ref("", "1") is None
    assert sm.person_ref("https://image.tmdb.org/p.jpg", "1") == "https://image.tmdb.org/p.jpg"
    assert sm.person_ref("/elsewhere/p.jpg", "1") is None and sm.person_ref(link(), None) is None


async def test_nested_next_episode_and_other_shapes_pass_through():
    s = await silo.session_for(TOKEN)
    data = {"MediaContainer": {"Metadata": [dict(SERIES, Role=["odd", {"tag": "A", "thumb": None}], OnDeck={
        "Metadata": {"Role": [{"tag": "A", "thumb": "/people/1/abc"}]}})], "Hub": None}}
    out = await silo_people.with_photos(data, s, "http://h/silo/people")
    m = out["MediaContainer"]["Metadata"][0]
    assert m["OnDeck"]["Metadata"]["Role"][0]["thumb"].startswith("http://h/silo/people/1/abc/")
    assert m["Role"] == ["odd", {"tag": "A", "thumb": None}]
    assert data["MediaContainer"]["Metadata"][0]["OnDeck"]["Metadata"]["Role"][0]["thumb"] == "/people/1/abc"
