"""Silo gateway playback: Plex transcode decisions, media transport, timeline,
subtitles and play queues, against a mocked Silo."""

import json

import httpx
import pytest
import respx
from fastapi import FastAPI

from app import silo
from app import silo_gateway as gw
from app import silo_playback as pb
from tests.silo_helpers import PROFILE, SILO, TOKEN, auth, client_for, make_session, silo_on  # noqa: F401
from tests.test_silo_gateway import DETAIL, EPISODE, VERSION

pytestmark = pytest.mark.usefixtures("silo_on")

RK = "movie-tmdb-1"
SID = "11111111-2222-4333-8444-555555555555"
HLS_URL = f"/api/v2/playback/transcode/{SID}/st/TOKEN/master.m3u8"


def plan(delivery="server_remux_hls", protocol="hls", url=HLS_URL, transformations=(), subtitle=None,
         timeline=None, selected=None):
    return {"outcome": "playable", "session_id": SID, "playback_plan": {
        "delivery": delivery, "decision_reason": "hls_packaging_required",
        "stream": {"url": url, "protocol": protocol, "container": "hls" if protocol == "hls" else "mkv"},
        "timeline": timeline or {"timeline_offset_seconds": 598.598, "player_start_seconds": 1.402,
                                 "source_start_seconds": 600, "stream_origin_seconds": 598.598},
        "selected_tracks": selected or {"audio": {"id": "file:42:audio:1", "index": 1}},
        "effective_recipe": {"video_codec": "h264", "audio_codec": "aac", "width": 1280, "height": 720,
                             "bitrate_kbps": 2000, "audio_channels": 2},
        "transformations": [{"name": n} for n in transformations],
        "subtitle": subtitle or {"mode": "off", "inventory": [
            {"combined_index": 0, "source": "external", "codec": "srt", "delivery": "sidecar",
             "url": f"/api/v2/stream/{SID}/subtitles/0.vtt?file_id=42&external_subtitle_key=k"},
            {"combined_index": 1, "source": "embedded", "codec": "hdmv_pgs_subtitle", "delivery": "burn_in_only"},
            {"combined_index": 2, "source": "embedded", "codec": "subrip", "delivery": "sidecar",
             "url": f"/api/v2/stream/{SID}/subtitles/2.vtt?file_id=42&embedded_stream_index=4"}]},
    }}


@pytest.fixture(autouse=True)
async def _session():
    await make_session()
    pb._plays.clear()
    pb._loaded = False
    gw.file_items.clear()


def _item(detail=DETAIL, rk=RK):
    return respx.get(f"{SILO}/catalog/items/{rk}").mock(return_value=httpx.Response(200, json=detail))


def _start_route(*decisions):
    return respx.post(f"{SILO}/playback/start").mock(
        side_effect=[httpx.Response(201, json=d) for d in decisions])


def _q(**kw):
    base = {"path": f"/library/metadata/{RK}", "mediaIndex": 0, "partIndex": 0, "protocol": "hls",
            "directPlay": 0, "directStream": 1, "offset": 600, "session": "s1",
            "X-Plex-Platform": "Android", "X-Plex-Token": TOKEN}
    base.update(kw)
    return {k: v for k, v in base.items() if v is not None}


def _body(route, i=-1):
    return json.loads(route.calls[i].request.content)


# ---------- capabilities ----------

def test_profile_extra_codecs_are_parsed():
    extra = ("add-transcode-target(type=videoProfile&context=streaming&protocol=http&container=mkv&"
             "videoCodec=h264,hevc,*&audioCodec=aac,ac3,*)+add-limitation(scope=videoCodec&scopeName=*&"
             "type=upperBound&name=video.bitrate&value=4000)+add-direct-play-profile(type=videoProfile&"
             "container=mp4&videoCodec=h265,av1&audioCodec=mp4a)+add-transcode-target(type=subtitleProfile&"
             "container=webvtt&subtitleCodec=srt)")
    assert pb._profile_codecs(extra) == {"video": ["h264", "hevc", "av1"], "audio": ["aac", "ac3"],
                                         "containers": ["mkv", "mp4"]}


@respx.mock
async def test_derived_and_passed_through_capabilities():
    _item()
    start = _start_route(plan(), plan(), plan())
    extra = "add-direct-play-profile(type=videoProfile&container=mp4&videoCodec=h264&audioCodec=aac)"
    caps = {"video_evidence": "exact", "audio_evidence": "exact", "codecs_video": ["h264"],
            "codecs_video_hardware": ["h264"], "codecs_audio": ["aac"], "containers": ["mp4"], "hdr": False}
    async with client_for(pb.router) as ac:
        await ac.get("/silo/video/:/transcode/universal/decision",
                     params=_q(**{"X-Plex-Client-Profile-Extra": extra, "videoResolution": "1280x720"}))
        await ac.get("/silo/video/:/transcode/universal/decision",
                     params=_q(session="s2", clientCapabilities=json.dumps(caps), **{"X-Plex-Platform": "Chromecast"}))
        await ac.get("/silo/video/:/transcode/universal/decision",
                     params=_q(session="s3", clientCapabilities="{bad", **{"X-Plex-Platform": "Generic"}),
                     headers={"X-Plex-Platform": "iOS"})
    android, cast, ios = _body(start, 0), _body(start, 1), _body(start, 2)
    assert android["client_capabilities"]["codecs_video"] == ["h264"]
    assert android["client_capabilities"]["max_resolution"] == "720p"
    assert android["client_playback_context"]["form_factor"] == "mobile"
    assert cast["client_capabilities"] == caps
    assert cast["client_playback_context"]["output"] == {"sink_type": "cast"}
    assert cast["client_playback_context"]["deliveries"]["hls"]["features"] == ["explicit_codec_lists_v1", "h264_8bit_only_v1"]
    assert "hevc" in ios["client_capabilities"]["codecs_video"] and ios["client_capabilities"]["hdr"] is True


@respx.mock
async def test_start_body_maps_plex_params():
    _item()
    start = _start_route(plan())
    await gw.set_pick(await silo.session_for(TOKEN), "42", {"audio": 1, "subtitle": 1})
    async with client_for(pb.router) as ac:
        await ac.get("/silo/video/:/transcode/universal/decision",
                     params=_q(protocol="http", directPlay=1, maxVideoBitrate=4000, directStreamAudio=0,
                               subtitles="burn"))
    b = _body(start)
    assert b["installation_id"] == "inst-1" and b["protocol_version"] == 3
    assert b["file_id"] == "42" and b["profile_id"] == PROFILE
    assert b["start_position"] == 600.0 and b["bandwidth_cap_kbps"] == 4000
    assert b["audio_track_index"] == 1 and b["subtitle_track_index"] == 1
    assert b["subtitle_fidelity_preference"] == "preserve"
    d = b["client_playback_context"]["deliveries"]
    assert set(d) == {"original_http", "hls", "progressive"}
    assert d["original_http"]["enabled"] is True
    assert d["hls"]["containers"] == ["hls"] and d["hls"]["audio_decode_codecs"] == ["aac"]
    assert d["hls"]["subtitles"]["embedded_bitmap"] is False
    assert d["original_http"]["validated_claims"] == ["client_selected_audio_track_v1"]
    assert start.calls[0].request.headers["X-Profile-Id"] == PROFILE


@respx.mock
async def test_explicit_stream_params_and_subtitles_none():
    _item()
    start = _start_route(plan(), plan())
    await gw.set_pick(await silo.session_for(TOKEN), "42", {"subtitle": 2})
    async with client_for(pb.router) as ac:
        await ac.get("/silo/video/:/transcode/universal/decision",
                     params=_q(audioStreamID=42010, subtitleStreamID=42202, offset="x"))
        await ac.get("/silo/video/:/transcode/universal/decision",
                     params=_q(session="s2", subtitles="none", subtitleStreamID=0, maxVideoBitrate="x"))
    first, second = _body(start, 0), _body(start, 1)
    assert first["audio_track_index"] == 0 and first["subtitle_track_index"] == 2
    assert first["start_position"] == 0.0
    assert "subtitle_track_index" not in second and "bandwidth_cap_kbps" not in second
    assert "progressive" not in first["client_playback_context"]["deliveries"]  # protocol=hls


@respx.mock
async def test_ios_never_gets_progressive_and_reuses_session_for_m3u8():
    """iOS decides with protocol=http, then opens start.m3u8 with protocol=hls:
    one Silo session serves both."""
    _item()
    start = _start_route(plan())
    respx.get(f"http://silo.test{HLS_URL}").mock(return_value=httpx.Response(200, text="#EXTM3U\n"))
    q = _q(protocol="http", **{"X-Plex-Platform": "Generic"})
    ios = {"X-Plex-Platform": "iOS"}
    async with client_for(pb.router) as ac:
        d = await ac.get("/silo/video/:/transcode/universal/decision", params=q, headers=ios)
        m = await ac.get("/silo/video/:/transcode/universal/start.m3u8", params=dict(q, protocol="hls"), headers=ios)
    assert "progressive" not in _body(start)["client_playback_context"]["deliveries"]
    assert start.call_count == 1
    assert d.json()["MediaContainer"]["Metadata"][0]["Media"][0]["protocol"] == "hls"
    assert m.status_code == 200


# ---------- decisions ----------

@respx.mock
async def test_hls_remux_decision_shape():
    _item()
    _start_route(plan())
    async with client_for(pb.router) as ac:
        r = await ac.get("/silo/video/:/transcode/universal/decision", params=_q())
    mc = r.json()["MediaContainer"]
    assert (mc["generalDecisionCode"], mc["directPlayDecisionCode"], mc["transcodeDecisionCode"]) == (1001, 3000, 1000)
    media = mc["Metadata"][0]["Media"][0]
    assert media["protocol"] == "hls" and media["container"] == "hls" and media["decision"] == "transcode"
    assert media["timelineOffset"] == 598.598 and media["playerStart"] == 1.402
    part = media["Part"][0]
    assert part["decision"] == "transcode" and part["id"] == 42
    streams = {s["id"]: s for s in part["Stream"]}
    assert streams[42000]["decision"] == "copy"
    assert streams[42011]["selected"] is True and streams[42011]["decision"] == "copy"
    assert streams[42010]["selected"] is False


@respx.mock
async def test_direct_play_decision():
    _item()
    _start_route(plan(delivery="original_http", protocol="http_progressive", url=f"/api/v2/stream/{SID}?st=x",
                      timeline={"timeline_offset_seconds": 0, "player_start_seconds": 600}))
    async with client_for(pb.router) as ac:
        r = await ac.get("/silo/video/:/transcode/universal/decision", params=_q(directPlay=1, protocol="http"))
    mc = r.json()["MediaContainer"]
    assert mc["generalDecisionCode"] == 1000 and mc["directPlayDecisionCode"] == 1000
    media = mc["Metadata"][0]["Media"][0]
    assert media["protocol"] == "http" and media["Part"][0]["decision"] == "directplay"
    assert media["Part"][0]["key"] == "/library/parts/42/file.mkv"
    assert media["container"] == "mkv" and media["playerStart"] == 600


@respx.mock
async def test_transcode_with_burned_image_subtitle():
    """subtitles=burn with a PGS pick: Silo burns it into the HLS transcode and the
    decision marks that stream `burn` and the video `transcode`."""
    _item()
    start = _start_route(plan(
        delivery="server_transcode_hls", transformations=("video_to_h264", "audio_to_aac", "burn_in_subtitle"),
        subtitle={"mode": "burn_in", "track_id": "file:42:subtitle:1", "inventory": []},
        selected={"audio": {"index": 1}, "subtitle": {"id": "file:42:subtitle:1", "index": 1}},
        timeline={"timeline_offset_seconds": 0, "player_start_seconds": 600}))
    async with client_for(pb.router) as ac:
        r = await ac.get("/silo/video/:/transcode/universal/decision",
                         params=_q(subtitles="burn", subtitleStreamID=42201, directStream=0))
    assert _body(start)["subtitle_track_index"] == 1
    media = r.json()["MediaContainer"]["Metadata"][0]["Media"][0]
    streams = {s["id"]: s for s in media["Part"][0]["Stream"]}
    assert streams[42201]["decision"] == "burn" and streams[42201]["selected"] is True
    assert streams[42202]["selected"] is False
    assert streams[42000]["decision"] == "transcode" and streams[42000]["width"] == 1280
    assert streams[42011]["decision"] == "transcode" and streams[42011]["codec"] == "aac"
    assert media["videoCodec"] == "h264" and media["audioCodec"] == "aac" and media["bitrate"] == 2000
    assert media["timelineOffset"] == 0 and media["playerStart"] == 600


@respx.mock
async def test_terminal_decision_and_start_refusal():
    _item()
    _start_route({"outcome": "adaptation_unavailable",
                  "terminal": {"reason": "source_unreadable", "message": "Broken file", "retryable": False}})
    async with client_for(pb.router) as ac:
        r = await ac.get("/silo/video/:/transcode/universal/decision", params=_q())
        respx.post(f"{SILO}/playback/start").mock(return_value=httpx.Response(201, json={
            "outcome": "adaptation_unavailable", "terminal": {"reason": "x"}}))
        s = await ac.get("/silo/video/:/transcode/universal/start", params=_q(session="s9"))
    mc = r.json()["MediaContainer"]
    assert mc["generalDecisionCode"] == 3000 and mc["generalDecisionText"] == "Broken file"
    assert mc["siloTerminalReason"] == "source_unreadable"
    assert s.status_code == 400 and pb._plays == {}


@respx.mock
async def test_decision_errors():
    respx.get(f"{SILO}/catalog/items/{RK}").mock(return_value=httpx.Response(200, json=dict(DETAIL, versions=[])))
    async with client_for(pb.router) as ac:
        nothing = await ac.get("/silo/video/:/transcode/universal/decision", params=_q())
        bad_path = await ac.get("/silo/video/:/transcode/universal/decision", params=_q(path="/foo"))
    assert nothing.status_code == 404 and bad_path.status_code == 400


@respx.mock
async def test_same_session_reused_and_changed_query_restarts():
    _item()
    start = _start_route(plan(), plan())
    stop = respx.delete(f"{SILO}/playback/{SID}").mock(return_value=httpx.Response(200, json={"outcome": "stopped"}))
    async with client_for(pb.router) as ac:
        await ac.get("/silo/video/:/transcode/universal/decision", params=_q(mediaIndex="x"))
        await ac.get("/silo/video/:/transcode/universal/decision", params=_q(mediaIndex="x"))
        await ac.get("/silo/video/:/transcode/universal/decision", params=_q(offset=900))
    assert start.call_count == 2 and stop.call_count == 1
    assert json.loads(stop.calls[0].request.content)["installation_id"] == "inst-1"


# ---------- transport ----------

PLAYLIST = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-MAP:URI="segment/init.mp4"
#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",URI="master.m3u8?silo_rendition=subtitles&silo_track=3"
#EXTINF:2.0,
segment/seg_00000.m4s
#EXTINF:2.0,
https://elsewhere.example/x.ts
"""


@respx.mock
async def test_start_m3u8_rewrites_playlist_and_proxies_segments():
    _item()
    _start_route(plan())
    base = f"http://silo.test/api/v2/playback/transcode/{SID}/st/TOKEN"
    respx.get(f"{base}/master.m3u8").mock(return_value=httpx.Response(200, text=PLAYLIST))
    seg = respx.get(f"{base}/segment/seg_00000.m4s").mock(return_value=httpx.Response(
        200, content=b"seg", headers={"content-type": "video/iso.segment", "content-length": "3"}))
    app = FastAPI()
    app.include_router(pb.router)
    app.include_router(pb.router, prefix="/poptonium")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as ac:
        r = await ac.get("/poptonium/silo/video/:/transcode/universal/start.m3u8", params=_q())
        lines = r.text.splitlines()
        seg_url = next(line for line in lines if "seg_00000" in line)
        got = await ac.get(seg_url)
        sub_pl = await ac.get(next(line for line in lines if "silo_rendition" in line).split('URI="')[1].rstrip('"'))
        anon = await ac.get(seg_url.split("X-Plex-Token")[0])
        foreign = await ac.get(f"/silo/hls/s1/stream/other-session/x", params={"X-Plex-Token": TOKEN})
        unknown = await ac.get(f"/silo/hls/nope/{SID}/x", params={"X-Plex-Token": TOKEN})
    assert r.headers["content-type"] == "application/vnd.apple.mpegurl"
    prefix = f"/poptonium/silo/hls/s1/playback/transcode/{SID}/st/TOKEN/"
    assert seg_url == f"{prefix}segment/seg_00000.m4s?X-Plex-Token={TOKEN}"
    assert f'URI="{prefix}segment/init.mp4?X-Plex-Token={TOKEN}"' in r.text
    assert "https://elsewhere.example/x.ts" in lines
    assert got.content == b"seg" and got.headers["content-type"] == "video/iso.segment"
    assert "X-Plex-Token" not in str(seg.calls[0].request.url)
    assert sub_pl.status_code == 200 and "#EXTM3U" in sub_pl.text
    assert anon.status_code == 401 and foreign.status_code == 403
    assert unknown.status_code == 410 and unknown.json()["error"] == "playback_session_ended"


@respx.mock
async def test_playlist_of_an_ended_session_is_410():
    """Silo ended the session upstream: start.m3u8 answers 410 like other media,
    and asking again does not open a new Silo session."""
    _item()
    start = _start_route(plan())
    pl = respx.get(f"http://silo.test{HLS_URL}")
    async with client_for(pb.router) as ac:
        pl.mock(return_value=httpx.Response(404, json={"type": "not_found"}))
        r = await ac.get("/silo/video/:/transcode/universal/start.m3u8", params=_q())
        again = await ac.get("/silo/video/:/transcode/universal/start.m3u8", params=_q())
    assert r.status_code == 410 and r.json()["error"] == "playback_session_ended"
    assert again.status_code == 410 and start.call_count == 1
    pb._plays.clear()
    pb._loaded = False
    _start_route(plan())
    async with client_for(pb.router) as ac:
        pl.mock(return_value=httpx.Response(410))
        gone = await ac.get("/silo/video/:/transcode/universal/start.m3u8", params=_q(session="s7"))
        pl.mock(return_value=httpx.Response(500))
        await ac.get("/silo/video/:/transcode/universal/decision", params=_q(session="s8"))
        broken = await ac.get("/silo/video/:/transcode/universal/start.m3u8", params=_q(session="s8"))
    assert gone.status_code == 410 and broken.status_code == 502


@respx.mock
async def test_start_url_of_a_stopped_session_is_410_until_a_new_decision():
    _item()
    start = _start_route(plan(), plan())
    respx.delete(f"{SILO}/playback/{SID}").mock(return_value=httpx.Response(200, json={}))
    respx.get(f"http://silo.test{HLS_URL}").mock(return_value=httpx.Response(200, text="#EXTM3U\n"))
    async with client_for(pb.router) as ac:
        await ac.get("/silo/video/:/transcode/universal/decision", params=_q())
        await ac.get("/silo/video/:/transcode/universal/stop", params={"session": "s1", "X-Plex-Token": TOKEN})
        stale = await ac.get("/silo/video/:/transcode/universal/start.m3u8", params=_q())
        pb._plays.clear()
        pb._loaded = False  # also after a restart
        stale2 = await ac.get("/silo/video/:/transcode/universal/start", params=_q())
        assert start.call_count == 1
        # A new decision (here reusing the id, at the current offset) is live again.
        await ac.get("/silo/video/:/transcode/universal/decision", params=_q(offset=900))
        fresh = await ac.get("/silo/video/:/transcode/universal/start.m3u8", params=_q(offset=900))
    assert stale.status_code == 410 and stale2.status_code == 410
    assert fresh.status_code == 200 and start.call_count == 2
    assert _body(start, 1)["start_position"] == 900.0


@respx.mock
async def test_progressive_stream_of_an_ended_session_is_410():
    _item()
    _start_route(plan(delivery="server_remux_progressive", protocol="http_progressive",
                      url=f"/api/v2/stream/{SID}?st=x"))
    respx.get(f"http://silo.test/api/v2/stream/{SID}").mock(return_value=httpx.Response(404))
    async with client_for(pb.router) as ac:
        r = await ac.get("/silo/video/:/transcode/universal/start", params=_q(protocol="http"))
        again = await ac.get("/silo/video/:/transcode/universal/start", params=_q(protocol="http"))
    assert r.status_code == 410 and again.status_code == 410


@respx.mock
async def test_progressive_start_streams_bytes_and_m3u8_replans():
    _item()
    prog = plan(delivery="server_remux_progressive", protocol="http_progressive",
                url=f"/api/v2/stream/{SID}?st=x&seek=600")
    start = _start_route(prog, plan())
    respx.get(f"http://silo.test/api/v2/stream/{SID}").mock(return_value=httpx.Response(
        200, content=b"mkvdata", headers={"content-type": "video/x-matroska"}))
    respx.delete(f"{SILO}/playback/{SID}").mock(return_value=httpx.Response(200, json={}))
    respx.get(f"http://silo.test{HLS_URL}").mock(return_value=httpx.Response(200, text="#EXTM3U\n"))
    async with client_for(pb.router) as ac:
        r = await ac.get("/silo/video/:/transcode/universal/start", params=_q(protocol="http"))
        m = await ac.get("/silo/video/:/transcode/universal/start.m3u8", params=_q(protocol="http"))
    assert r.content == b"mkvdata" and r.headers["content-type"] == "video/x-matroska"
    assert m.status_code == 200 and start.call_count == 2
    assert set(_body(start, 1)["client_playback_context"]["deliveries"]) == {"hls"}


@respx.mock
async def test_direct_play_part_key_with_range():
    _item()
    start = _start_route(plan(delivery="original_http", protocol="http_progressive", url=f"/api/v2/stream/{SID}?st=x"))
    media = respx.get(f"http://silo.test/api/v2/stream/{SID}").mock(return_value=httpx.Response(
        206, content=b"0123", headers={"content-type": "video/x-matroska", "content-range": "bytes 0-3/100",
                                       "accept-ranges": "bytes"}))
    async with client_for(gw.router, pb.router) as ac:
        # No metadata fetched first (e.g. after a gateway restart): still plays.
        r = await ac.get("/silo/library/parts/42/file.mkv", params={"download": 1, "X-Plex-Token": TOKEN},
                         headers={"Range": "bytes=0-3"})
        again = await ac.get("/silo/library/parts/42/file.mkv", params={"X-Plex-Token": TOKEN},
                             headers={"Range": "bytes=0-3"})
    assert r.status_code == 206 and r.content == b"0123" and r.headers["content-range"] == "bytes 0-3/100"
    assert media.calls[0].request.headers["range"] == "bytes=0-3"
    assert start.call_count == 1 and again.status_code == 206  # the session is reused
    b = _body(start)
    assert set(b["client_playback_context"]["deliveries"]) == {"original_http"}
    assert b["start_position"] == 0.0


@respx.mock
async def test_direct_play_refused_or_upstream_error():
    _item()
    respx.post(f"{SILO}/playback/start").mock(side_effect=[
        httpx.Response(201, json=plan()),  # Silo insists on HLS
        httpx.Response(201, json={"outcome": "adaptation_unavailable", "terminal": {"message": "no"}})])
    respx.delete(f"{SILO}/playback/{SID}").mock(return_value=httpx.Response(200, json={}))
    async with client_for(pb.router) as ac:
        refused = await ac.get("/silo/library/parts/42/file.mkv", params={"X-Plex-Token": TOKEN})
        bad = await ac.get("/silo/library/parts/abc/file.mkv", params={"X-Plex-Token": TOKEN})
        r = await ac.get("/silo/library/parts/42/file.mkv", params={"X-Plex-Token": TOKEN, "ratingKey": RK})
    assert r.status_code == 409 and refused.status_code == 409 and bad.status_code == 404
    pb._plays.clear()
    pb._loaded = False
    _start_route(plan(delivery="original_http", protocol="http_progressive", url=f"/api/v2/stream/{SID}?st=x"))
    route = respx.get(f"http://silo.test/api/v2/stream/{SID}")
    route.mock(return_value=httpx.Response(410, text="ended"))
    async with client_for(pb.router) as ac:
        gone = await ac.get("/silo/library/parts/42/file.mkv", params={"X-Plex-Token": TOKEN, "ratingKey": RK})
        route.mock(side_effect=httpx.ConnectError("x"))
        down = await ac.get("/silo/library/parts/42/file.mkv", params={"X-Plex-Token": TOKEN})
    assert gone.status_code == 410 and gone.json()["error"] == "playback_session_ended"
    assert down.status_code == 502


# ---------- timeline, ping, stop ----------

async def _play(ac, **kw):
    return await ac.get("/silo/video/:/transcode/universal/decision", params=_q(**kw))


@respx.mock
async def test_timeline_progress_and_stop():
    _item()
    _start_route(plan())
    prog = respx.post(f"{SILO}/playback/{SID}/progress").mock(return_value=httpx.Response(200, json={"outcome": "applied"}))
    stop = respx.delete(f"{SILO}/playback/{SID}").mock(return_value=httpx.Response(200, json={"outcome": "stopped"}))
    async with client_for(pb.router) as ac:
        await _play(ac)
        tl = {"ratingKey": RK, "key": f"/library/metadata/{RK}", "duration": 9300000, "X-Plex-Token": TOKEN}
        a = await ac.get("/silo/:/timeline", params=dict(tl, state="playing", time=605000))
        b = await ac.get("/silo/:/timeline", params=dict(tl, state="paused", time=606500, ratingKey=None,
                                                         **{"X-Plex-Session-Identifier": "s1"}))
        await ac.get("/silo/video/:/transcode/universal/ping", params={"session": "s1", "X-Plex-Token": TOKEN})
        c = await ac.get("/silo/:/timeline", params=dict(tl, state="stopped", time=607000))
        none = await ac.get("/silo/:/timeline", params=dict(tl, state="playing", time=1000))
    assert a.json() == b.json() == c.json() == none.json() == {"MediaContainer": {"size": 0}}
    samples = [json.loads(x.request.content) for x in prog.calls]
    assert [(x["sequence"], x["position"], x["is_paused"]) for x in samples] == \
        [(1, 605.0, False), (2, 606.5, True), (3, 606.5, True)]
    final = json.loads(stop.calls[0].request.content)
    assert final["sequence"] == 4 and final["position"] == 607.0 and final["stop_id"]
    assert prog.call_count == 3  # nothing after the stop


@respx.mock
async def test_timeline_reports_server_side_end():
    _item()
    _start_route(plan(), plan(), plan())
    route = respx.post(f"{SILO}/playback/{SID}/progress")
    async with client_for(pb.router) as ac:
        await _play(ac)
        route.mock(return_value=httpx.Response(410, json={"detail": "ended", "reason": "admin"}))
        ended = await ac.get("/silo/:/timeline", params={"ratingKey": RK, "state": "playing", "time": 1000,
                                                          "X-Plex-Token": TOKEN})
        await _play(ac, session="s2")
        route.mock(return_value=httpx.Response(404))
        expired = await ac.get("/silo/:/timeline", params={"ratingKey": RK, "state": "playing", "time": 1000,
                                                            "X-Plex-Token": TOKEN})
        await _play(ac, session="s3", offset=1)
        route.mock(return_value=httpx.Response(409, json={"detail": "conflict"}))
        conflict = await ac.get("/silo/:/timeline", params={"ratingKey": RK, "state": "playing", "time": 1000,
                                                             "X-Plex-Token": TOKEN})
    assert ended.json()["MediaContainer"]["terminationCode"] == 2006
    assert expired.json()["MediaContainer"]["terminationCode"] == 2004
    assert conflict.status_code == 409


@respx.mock
async def test_transcode_stop_sends_last_position_and_tolerates_errors():
    _item()
    _start_route(plan(), plan())
    respx.post(f"{SILO}/playback/{SID}/progress").mock(return_value=httpx.Response(200, json={}))
    stop = respx.delete(f"{SILO}/playback/{SID}").mock(return_value=httpx.Response(200, json={}))
    async with client_for(pb.router) as ac:
        await _play(ac)
        await ac.get("/silo/:/timeline", params={"ratingKey": RK, "state": "playing", "time": 700000, "X-Plex-Token": TOKEN})
        await ac.get("/silo/video/:/transcode/universal/stop", params={"session": "s1", "X-Plex-Token": TOKEN})
        await ac.get("/silo/video/:/transcode/universal/stop", params={"session": "s1", "X-Plex-Token": TOKEN})
        await ac.get("/silo/video/:/transcode/universal/stop", params={"session": "zz", "X-Plex-Token": TOKEN})
        await _play(ac, session="s2")
        stop.mock(return_value=httpx.Response(403, json={"detail": "nope"}))
        r = await ac.get("/silo/video/:/transcode/universal/stop", params={"session": "s2", "X-Plex-Token": TOKEN})
    body = json.loads(stop.calls[0].request.content)
    assert body["position"] == 700.0 and body["is_paused"] is True
    assert stop.call_count == 2 and r.status_code == 200
    second = json.loads(stop.calls[1].request.content)
    assert "sequence" not in second and "position" not in second


async def test_timeline_without_time_or_play():
    async with client_for(pb.router) as ac:
        r = await ac.get("/silo/:/timeline", params={"key": "/library/metadata/x", "X-Plex-Token": TOKEN})
        p = await ac.get("/silo/video/:/transcode/universal/ping", params={"session": "x", "X-Plex-Token": TOKEN})
    assert r.json() == {"MediaContainer": {"size": 0}} and p.status_code == 200


# ---------- subtitles ----------

@respx.mock
async def test_subtitle_stream_from_a_temporary_session():
    _item()
    start = respx.post(f"{SILO}/playback/start").mock(return_value=httpx.Response(201, json=plan(
        delivery="original_http", protocol="http_progressive", url=f"/api/v2/stream/{SID}?st=x")))
    vtt = respx.get(f"http://silo.test/api/v2/stream/{SID}/subtitles/2.vtt").mock(
        return_value=httpx.Response(200, text="WEBVTT\n", headers={"content-type": "text/vtt"}))
    srt = respx.get(f"http://silo.test/api/v2/stream/{SID}/subtitles/0.srt").mock(
        return_value=httpx.Response(200, text="1\n", headers={"content-type": "application/x-subrip"}))
    stop = respx.delete(f"{SILO}/playback/{SID}").mock(return_value=httpx.Response(200, json={}))
    async with client_for(pb.router) as ac:  # no item lookup needed
        a = await ac.get("/silo/library/streams/42202", params={"format": "webvtt", "X-Plex-Token": TOKEN})
        b = await ac.get("/silo/library/streams/42200.srt", params={"encoding": "utf-8", "X-Plex-Token": TOKEN})
        burn = await ac.get("/silo/library/streams/42201", params={"X-Plex-Token": TOKEN})
        ass = await ac.get("/silo/library/streams/42202", params={"format": "ass", "X-Plex-Token": TOKEN})
        audio = await ac.get("/silo/library/streams/42010", params={"X-Plex-Token": TOKEN})
    assert a.text == "WEBVTT\n" and a.headers["content-type"].startswith("text/vtt")
    assert vtt.calls[0].request.url.params["embedded_stream_index"] == "4"
    assert b.text == "1\n" and srt.called
    assert burn.status_code == 415 and ass.status_code == 415 and audio.status_code == 404
    # Each standalone fetch opens a short session and ends it at once (Silo limits sessions).
    assert start.call_count == stop.call_count == 5 - 1  # the audio stream id never starts one
    assert pb._latest(f"silo:7:{PROFILE}", file_id="42") is None


@respx.mock
async def test_subtitle_upstream_busy_and_errors():
    _item()
    _start_route(plan())
    route = respx.get(f"http://silo.test/api/v2/stream/{SID}/subtitles/2.vtt")
    async with client_for(pb.router) as ac:
        await _play(ac)
        route.mock(return_value=httpx.Response(503, headers={"retry-after": "5"}))
        busy = await ac.get("/silo/library/streams/42202", params={"X-Plex-Token": TOKEN})
        route.mock(return_value=httpx.Response(503))
        busy2 = await ac.get("/silo/library/streams/42202", params={"X-Plex-Token": TOKEN})
        route.mock(return_value=httpx.Response(500))
        broken = await ac.get("/silo/library/streams/42202", params={"X-Plex-Token": TOKEN})
    assert busy.status_code == 503 and busy.headers["retry-after"] == "5"
    assert busy2.headers["retry-after"] == "2"
    assert broken.status_code == 502


# ---------- play queues ----------

@respx.mock
async def test_play_queue_with_following_episodes():
    respx.get(f"{SILO}/catalog/items/episode-tvdb-9-1-2").mock(return_value=httpx.Response(200, json=EPISODE))
    respx.get(f"{SILO}/catalog/series/series-tvdb-9/seasons").mock(return_value=httpx.Response(200, json={"items": [
        {"content_id": "s0", "season_number": 0}, {"content_id": "s1", "season_number": 1},
        {"content_id": "s2", "season_number": 2}]}))
    respx.get(f"{SILO}/catalog/items/s1/episodes").mock(return_value=httpx.Response(200, json={"items": [
        {"content_id": f"e1{n}", "episode_number": n, "season_number": 1} for n in (3, 1, 2)]}))
    respx.get(f"{SILO}/catalog/items/s2/episodes").mock(return_value=httpx.Response(200, json={"items": [
        {"content_id": "e21", "episode_number": 1, "season_number": 2}]}))
    uri = "server://srv-1/com.plexapp.plugins.library/library/metadata/episode-tvdb-9-1-2"
    async with client_for(pb.router) as ac:
        r = await ac.post("/silo/playQueues", params={"type": "video", "uri": uri, "continuous": 1,
                                                      "X-Plex-Token": TOKEN})
        qid = r.json()["MediaContainer"]["playQueueID"]
        g = await ac.get(f"/silo/playQueues/{qid}", params={"own": 1, "X-Plex-Token": TOKEN})
        other = await make_session(token="psg_b", profile_id="p2")
        hidden = await ac.get(f"/silo/playQueues/{qid}", params={"X-Plex-Token": "psg_b"})
        bad = await ac.get("/silo/playQueues/abc", params={"X-Plex-Token": TOKEN})
        no_uri = await ac.post("/silo/playQueues", params={"X-Plex-Token": TOKEN})
    mc = g.json()["MediaContainer"]
    assert isinstance(qid, int) and qid < 2**31
    assert [m["ratingKey"] for m in mc["Metadata"]] == ["episode-tvdb-9-1-2", "e13", "e21"]
    ids = [m["playQueueItemID"] for m in mc["Metadata"]]
    assert all(isinstance(i, int) and i < 2**31 for i in ids) and len(set(ids)) == 3
    assert mc["playQueueSelectedItemID"] == ids[0]
    assert mc["Metadata"][1]["parentRatingKey"] == "s1" and mc["Metadata"][2]["parentRatingKey"] == "s2"
    assert other and hidden.status_code == 404 and bad.status_code == 404 and no_uri.status_code == 400


@respx.mock
async def test_play_queue_for_a_movie_and_failed_next_episodes():
    _item()
    async with client_for(pb.router) as ac:
        r = await ac.post("/silo/playQueues", params={"uri": f"library://x/item/%2Flibrary%2Fmetadata%2F{RK}",
                                                      "continuous": 1, "X-Plex-Token": TOKEN})
    assert [m["ratingKey"] for m in r.json()["MediaContainer"]["Metadata"]] == [RK]
    respx.get(f"{SILO}/catalog/items/episode-tvdb-9-1-2").mock(return_value=httpx.Response(200, json=EPISODE))
    respx.get(f"{SILO}/catalog/series/series-tvdb-9/seasons").mock(return_value=httpx.Response(500))
    async with client_for(pb.router) as ac:
        e = await ac.post("/silo/playQueues", params={"uri": "/library/metadata/episode-tvdb-9-1-2",
                                                      "continuous": 1, "X-Plex-Token": TOKEN})
    assert e.json()["MediaContainer"]["size"] == 1


@respx.mock
async def test_new_decision_replaces_same_playback_session_and_idle_reaper():
    _item()
    _start_route(plan(), plan(), plan())
    stop = respx.delete(f"{SILO}/playback/{SID}").mock(return_value=httpx.Response(200, json={}))
    async with client_for(pb.router) as ac:
        await _play(ac, session="a", **{"X-Plex-Session-Identifier": "load-1"})
        await _play(ac, session="b", **{"X-Plex-Session-Identifier": "load-1"})
        assert stop.call_count == 1 and pb._plays["a"].stopped is True
        await _play(ac, session="c")
    import time as _t
    assert await pb.reap_idle(_t.time() + 10) == 0
    pb._plays["c"].token_hash = "gone"  # its owner signed out meanwhile
    assert await pb.reap_idle(_t.time() + pb.IDLE_STOP + 5) == 2
    assert stop.call_count == 2 and pb._plays == {}


@respx.mock
async def test_play_queue_and_picks_persist_and_expire():
    """Both live in SQLite: nothing in process memory is needed after a restart,
    and old rows are dropped."""
    _item()
    s = await silo.session_for(TOKEN)
    async with client_for(pb.router) as ac:
        r = await ac.post("/silo/playQueues", params={"uri": f"/library/metadata/{RK}", "X-Plex-Token": TOKEN})
        qid = r.json()["MediaContainer"]["playQueueID"]
        item_id = r.json()["MediaContainer"]["Metadata"][0]["playQueueItemID"]
        assert item_id == qid * 1000 + 1
        db = await gw.get_db()
        try:
            await db.execute("UPDATE silo_play_queues SET created_at = 0 WHERE id = ?", (qid,))
            await db.commit()
        finally:
            await db.close()
        gone = await ac.get(f"/silo/playQueues/{qid}", params={"X-Plex-Token": TOKEN})
    assert gone.status_code == 404
    await gw.set_pick(s, "1", {"audio": 2})
    db = await gw.get_db()
    try:
        await db.execute("UPDATE silo_picks SET updated_at = 0")
        await db.commit()
    finally:
        await db.close()
    await gw.set_pick(s, "2", {"subtitle": -1})
    assert await gw.picks_for(s) == {"2": (None, -1)}



def test_platform_derivation():
    from starlette.requests import Request

    def req(query="", headers=()):
        return Request({"type": "http", "query_string": query.encode(),
                        "headers": [(k.lower().encode(), v.encode()) for k, v in headers]})
    assert pb._platform(req("X-Plex-Platform=Generic")) == "generic"
    assert pb._platform(req("X-Plex-Platform=Generic", [("X-Plex-Platform", "Android")])) == "android"
    assert pb._platform(req("X-Plex-Platform=Generic", [("X-Plex-Platform", "iOS")])) == "ios"
    assert pb._platform(req("X-Plex-Product=Poptonium%20Cast")) == "chromecast"
    caps, plat = pb.client_capabilities(req("X-Plex-Platform=Generic"))
    assert caps["codecs_video"] == ["h264"] and caps["codecs_audio"] == ["aac"]
    assert caps["containers"] == ["mp4", "ts", "hls"] and caps["hdr"] is False


@respx.mock
async def test_refused_client_capabilities_fall_back_to_derived():
    _item()
    start = respx.post(f"{SILO}/playback/start").mock(side_effect=[
        httpx.Response(422, json={"detail": "validation failed"}), httpx.Response(201, json=plan())])
    caps = {"codecs_video": ["h264"], "bogus": True}
    async with client_for(pb.router) as ac:
        r = await ac.get("/silo/video/:/transcode/universal/decision",
                         params=_q(clientCapabilities=json.dumps(caps), **{"X-Plex-Platform": "Android"}))
    assert r.status_code == 200 and start.call_count == 2
    assert _body(start, 0)["client_capabilities"] == caps
    assert _body(start, 1)["client_capabilities"]["video_evidence"] == "declared"
    respx.post(f"{SILO}/playback/start").mock(return_value=httpx.Response(422, json={"detail": "bad body"}))
    async with client_for(pb.router) as ac:
        plain = await ac.get("/silo/video/:/transcode/universal/decision", params=_q(session="s2"))
    assert plain.status_code == 422  # not ours to fix without client capabilities


def test_vtt_to_srt():
    vtt = ("WEBVTT\n\nNOTE hi\n\n1\n00:00.718 --> 00:02.637 align:start\n<c.x>Hello</c> <i>there</i>\n\n"
           "01:02:03.5 --> 01:02:04.250\nBye\n")
    assert pb.vtt_to_srt(vtt) == ("1\n00:00:00,718 --> 00:00:02,637\nHello <i>there</i>\n\n"
                                   "2\n01:02:03,500 --> 01:02:04,250\nBye\n")


@respx.mock
async def test_srt_requests_get_srt_labelled_correctly():
    _item()
    _start_route(plan())
    srt = respx.get(f"http://silo.test/api/v2/stream/{SID}/subtitles/0.srt").mock(
        return_value=httpx.Response(200, text="WEBVTT\n\n00:01.000 --> 00:02.000\nHi\n", headers={"content-type": "text/vtt"}))
    real = respx.get(f"http://silo.test/api/v2/stream/{SID}/subtitles/2.srt").mock(
        return_value=httpx.Response(200, text="1\n00:00:01,000 --> 00:00:02,000\nHi\n"))
    ass = respx.get(f"http://silo.test/api/v2/stream/{SID}/subtitles/2.vtt").mock(
        return_value=httpx.Response(200, text="[Script Info]\nTitle: x\n"))
    async with client_for(pb.router) as ac:
        await _play(ac)
        a = await ac.get("/silo/library/streams/42200.srt", params={"X-Plex-Token": TOKEN})
        b = await ac.get("/silo/library/streams/42202", params={"format": "srt", "X-Plex-Token": TOKEN})
        c = await ac.get("/silo/library/streams/42202", params={"X-Plex-Token": TOKEN})
    assert a.headers["content-type"].startswith("application/x-subrip") and a.text.startswith("1\n00:00:01,000")
    assert b.headers["content-type"].startswith("application/x-subrip") and real.called and srt.called
    assert c.headers["content-type"].startswith("text/x-ssa") and ass.called


@respx.mock
async def test_live_plays_survive_a_restart():
    """The play map is in SQLite: after a restart (memory gone) segments still
    flow, timeline still reports, and the reaper still knows the owner."""
    _item()
    _start_route(plan())
    base = f"http://silo.test/api/v2/playback/transcode/{SID}/st/TOKEN"
    respx.get(f"{base}/segment/seg_00176.ts").mock(return_value=httpx.Response(200, content=b"ts"))
    prog = respx.post(f"{SILO}/playback/{SID}/progress").mock(return_value=httpx.Response(200, json={}))
    async with client_for(pb.router) as ac:
        await _play(ac)
        pb._plays.clear()
        pb._loaded = False  # a fresh process
        seg = await ac.get(f"/silo/hls/s1/playback/transcode/{SID}/st/TOKEN/segment/seg_00176.ts",
                           params={"X-Plex-Token": TOKEN})
        await ac.get("/silo/:/timeline", params={"ratingKey": RK, "state": "playing", "time": 700000,
                                                 "X-Plex-Token": TOKEN})
        pb._plays.clear()
        pb._loaded = False
        await ac.get("/silo/:/timeline", params={"ratingKey": RK, "state": "playing", "time": 710000,
                                                 "X-Plex-Token": TOKEN})
    assert seg.content == b"ts"
    assert [json.loads(c.request.content)["sequence"] for c in prog.calls] == [1, 2]  # sequence kept
    assert pb._plays["s1"].token_hash == silo._digest(TOKEN)



@respx.mock
async def test_direct_stream_audio_off_spares_direct_play():
    """directStreamAudio=0 converts audio only on converted deliveries."""
    _item()
    start = _start_route(plan(delivery="original_http", protocol="http_progressive", url=f"/api/v2/stream/{SID}?st=x"))
    async with client_for(pb.router) as ac:
        r = await ac.get("/silo/video/:/transcode/universal/decision",
                         params=_q(protocol="http", directPlay=1, directStream=1, directStreamAudio=0),
                         headers={"X-Plex-Platform": "iOS"})
    d = _body(start)["client_playback_context"]["deliveries"]
    assert "eac3" in d["original_http"]["audio_decode_codecs"]
    assert d["hls"]["audio_decode_codecs"] == ["aac"]
    assert r.json()["MediaContainer"]["generalDecisionCode"] == 1000


async def test_play_queue_ids_are_integers_even_from_old_rows():
    s = await silo.session_for(TOKEN)
    qid = await pb._save_queue(s.identity, "/library/metadata/x", [{"ratingKey": "x"}])
    db = await gw.get_db()
    try:
        await db.execute("UPDATE silo_play_queues SET items = ? WHERE id = ?",
                         (json.dumps([{"ratingKey": "x", "playQueueItemID": "86226004"}]), qid))
        await db.commit()
    finally:
        await db.close()
    async with client_for(pb.router) as ac:
        r = await ac.get(f"/silo/playQueues/{qid}", params={"X-Plex-Token": TOKEN})
    mc = r.json()["MediaContainer"]
    assert mc["Metadata"][0]["playQueueItemID"] == 86226004 and mc["playQueueSelectedItemID"] == 86226004
    assert isinstance(mc["playQueueID"], int)


@respx.mock
async def test_slow_subtitle_extraction_answers_503_then_serves_from_cache(monkeypatch):
    """Silo takes long to extract an embedded track: the client gets 503 with
    Retry-After quickly, the fetch continues, and the retry is served at once."""
    import asyncio
    monkeypatch.setattr(pb, "SUB_WAIT", 0.05)
    _item()
    _start_route(plan())
    release = asyncio.Event()

    async def slow(request):
        await release.wait()
        return httpx.Response(200, text="1\n00:00:01,000 --> 00:00:02,000\nHi\n")
    upstream = respx.get(f"http://silo.test/api/v2/stream/{SID}/subtitles/2.srt").mock(side_effect=slow)
    async with client_for(pb.router) as ac:
        await _play(ac)
        first = await ac.get("/silo/library/streams/42202.srt", params={"X-Plex-Token": TOKEN})
        second = await ac.get("/silo/library/streams/42202.srt", params={"X-Plex-Token": TOKEN})
        release.set()
        for _ in range(100):
            if not any(not j.done() for j in pb._sub_jobs.values()):
                break
            await asyncio.sleep(0.01)
        done = await ac.get("/silo/library/streams/42202.srt", params={"X-Plex-Token": TOKEN})
        cached = await ac.get("/silo/library/streams/42202.srt", params={"X-Plex-Token": TOKEN})
    assert first.status_code == 503 and first.headers["retry-after"] == "3"
    assert second.status_code == 503  # still the same fetch, not a second one
    assert done.status_code == 200 and done.text.startswith("1\n00:00:01,000")
    assert cached.status_code == 200
    assert upstream.call_count == 1


CAST_CAPS = json.dumps({
    "video_evidence": "declared", "audio_evidence": "declared", "codecs_video": ["h264", "hevc", "vp9", "vp8"],
    "codecs_video_hardware": ["h264", "hevc", "vp9", "vp8"],
    "codecs_audio": ["aac", "mp3", "ac3", "eac3", "opus", "vorbis", "flac"],
    "containers": ["mp4", "mov", "mkv", "matroska", "webm", "hls", "mpegts"], "hdr": False, "max_resolution": "1080p"})


async def _cast_body(version=None, headers=None, **params):
    """The playback/start body for a receiver request (or another platform's)."""
    from fastapi import Request
    from urllib.parse import urlencode as enc
    q = enc({"clientCapabilities": CAST_CAPS, "directPlay": 0, **params})
    request = Request({"type": "http", "method": "GET", "path": "/", "query_string": q.encode(), "headers": [
        (k.lower().encode(), v.encode()) for k, v in (headers or {"X-Plex-Platform": "Chromecast"}).items()]})
    s = await silo.session_for(TOKEN)
    return pb.start_body(request, s, "inst-1", {"file_id": "42", **(version or {})}, {}, pb._platform(request))


async def test_chromecast_channel_limits_on_every_delivery():
    """A Chromecast plays AAC in stereo only and Dolby up to 5.1. Without the limit Silo
    copied 5.1 AAC, which the device refuses at once."""
    b = await _cast_body(directPlay=1)
    d = b["client_playback_context"]["deliveries"]
    assert set(d) == {"original_http", "hls", "progressive"}
    for delivery in d.values():
        assert delivery["max_channels_by_codec"] == {"aac": 2, "mp3": 2, "opus": 2, "vorbis": 2, "flac": 2,
                                                     "ac3": 6, "eac3": 6}
        # Only the audio needs converting: HEVC stays allowed, Dolby still passes.
        assert "hevc" in delivery["video_codecs"] and "eac3" in delivery["audio_decode_codecs"]
    assert "max_channels_by_codec" not in b["client_capabilities"]  # Silo refuses unknown fields there


async def test_chromecast_fallbacks_leave_nothing_to_copy():
    b = await _cast_body(directStream=0)
    d = b["client_playback_context"]["deliveries"]
    assert "progressive" not in d and d["original_http"]["enabled"] is False
    assert d["hls"]["video_codecs"] == ["h264"] and d["hls"]["audio_decode_codecs"] == ["aac"]
    assert "h264_8bit_only_v1" in d["hls"]["features"] and "bandwidth_cap_kbps" not in b
    only_audio = (await _cast_body(directStreamAudio=0))["client_playback_context"]["deliveries"]
    assert only_audio["progressive"]["audio_decode_codecs"] == ["aac"]
    assert "hevc" in only_audio["progressive"]["video_codecs"]


@pytest.mark.parametrize("version,params,cap", [
    ({"codec_video": "h264", "bitrate": 5000}, {}, 4000),
    ({"codec_video": "h264", "bitrate": 5000}, {"maxVideoBitrate": 2000}, 2000),
    ({"codec_video": "h264", "bitrate": 5000}, {"maxVideoBitrate": 9000}, 4000),
    ({"codec_video": "hevc", "bitrate": 5000}, {}, None),   # re-encoded anyway, at full quality
    ({"codec_video": "h264"}, {}, None),
])
async def test_chromecast_last_try_reencodes_h264_too(version, params, cap):
    b = await _cast_body(version, directStream=0, directStreamAudio=0, **params)
    assert b.get("bandwidth_cap_kbps") == cap


@pytest.mark.parametrize("platform", ["iOS", "Android", "Generic"])
async def test_other_platforms_keep_their_deliveries(platform):
    b = await _cast_body({"codec_video": "h264", "bitrate": 5000}, headers={"X-Plex-Platform": platform},
                         directStream=0, directStreamAudio=0)
    d = b["client_playback_context"]["deliveries"]
    assert all("max_channels_by_codec" not in x for x in d.values())
    assert "hevc" in d["hls"]["video_codecs"] and "bandwidth_cap_kbps" not in b
