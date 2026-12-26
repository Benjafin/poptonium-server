"""Silo gateway playback: Plex's universal transcoder, timeline and play queues
answered with Silo playback protocol v3.

Flow, as the Plex clients drive it:

* ``GET /video/:/transcode/universal/decision`` starts a Silo playback session
  (``POST /api/v2/playback/start``) for the item in ``path`` and answers a Plex
  decision: direct play (``original_http``), or a conversion played from
  ``start`` (progressive remux) or ``start.m3u8`` (HLS remux or transcode).
  ``Media.protocol`` says which. The Plex ``session`` id names the Silo session
  from then on; a ``start`` with the same session reuses it.
* Media bytes always flow through the gateway: Silo URLs are internal, and the
  HLS playlists are rewritten so every segment URL points back here with the
  caller's token.
* ``/:/timeline`` reports sequenced progress to the item's live session and stops
  it on ``state=stopped``; ``.../stop`` stops it too.

Client capabilities come from the ``clientCapabilities`` query parameter (Silo's
ClientCodecCapabilitiesV3 JSON, passed through) or are derived from the Plex
profile parameters (``X-Plex-Client-Profile-Extra``, ``X-Plex-Platform``,
``directPlay``/``directStream``/``directStreamAudio``, ``maxVideoBitrate``).
"""

import asyncio
import json
import re
import time
import uuid
from typing import Optional
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from . import silo
from . import silo_gateway as gw
from . import silo_map as sm
from .config import log
from .http_client import http_client

router = APIRouter(prefix="/silo")

_PLAY_TTL = 6 * 3600
# Silo limits concurrent transcodes, so sessions nobody touches (no segment,
# byte range, timeline or ping) for this long are stopped.
IDLE_STOP = 300
_reaper: Optional[asyncio.Task] = None


class Play:
    """One Silo playback session, as a Plex transcode session id names it."""

    def __init__(self, key: str, s: silo.SiloSession, token: str, rating_key: str,
                 file_id: str, decision: dict, params_digest: str):
        self.key = key
        self.identity = s.identity
        self.token = token
        self.rating_key = rating_key
        self.file_id = str(file_id)
        self.silo_sid = decision.get("session_id")
        plan = decision.get("playback_plan") or {}
        self.plan = plan
        self.delivery = plan.get("delivery")
        self.stream_url = (plan.get("stream") or {}).get("url") or ""
        self.sequence = 0
        self.position = float((plan.get("timeline") or {}).get("source_start_seconds") or 0)
        self.paused = False
        self.created = time.time()
        self.params_digest = params_digest
        self.plex_decision: Optional[dict] = None
        self.stopped = False
        self.psid: Optional[str] = None
        self.last_seen = time.time()

    def touch(self) -> None:
        self.last_seen = time.time()

    @property
    def is_hls(self) -> bool:
        return (self.plan.get("stream") or {}).get("protocol") == "hls"


_plays: dict[str, Play] = {}


def _prune():
    cutoff = time.time() - _PLAY_TTL
    for k in [k for k, p in _plays.items() if p.created < cutoff or p.stopped]:
        _plays.pop(k, None)


async def reap_idle(now: Optional[float] = None) -> int:
    """Stop plays idle for IDLE_STOP seconds. Returns how many were stopped."""
    now = now or time.time()
    stopped = 0
    for play in [p for p in _plays.values() if not p.stopped and now - p.last_seen > IDLE_STOP]:
        s = await silo.session_for(play.token)
        if s is None:
            play.stopped = True
        else:
            await stop_play(s, play)
        stopped += 1
        log.info("Silo play %s stopped after %ds idle", play.key, int(now - play.last_seen))
    _prune()
    return stopped


async def _reap_loop():  # pragma: no cover - timing loop around reap_idle
    while True:
        await asyncio.sleep(60)
        try:
            await reap_idle()
        except Exception as e:
            log.warning("Silo idle reaper: %s", e)


def _ensure_reaper():
    global _reaper
    if _reaper is None or _reaper.done():
        try:
            _reaper = asyncio.get_running_loop().create_task(_reap_loop())
        except RuntimeError:  # pragma: no cover
            pass


def _latest(identity: str, *, rating_key: str = None, file_id: str = None,
            delivery: str = None) -> Optional[Play]:
    best = None
    for p in _plays.values():
        if p.identity != identity or p.stopped:
            continue
        if rating_key is not None and p.rating_key != rating_key:
            continue
        if file_id is not None and p.file_id != str(file_id):
            continue
        if delivery is not None and p.delivery != delivery:
            continue
        if best is None or p.created > best.created:
            best = p
    return best


# ---------- client capabilities ----------

_ALL_VIDEO = ["h264", "hevc", "vp9", "av1", "mpeg2video", "mpeg4", "vc1"]
_ALL_AUDIO = ["aac", "ac3", "eac3", "mp3", "opus", "vorbis", "flac", "alac", "pcm", "truehd", "dts"]
_PLATFORM_DEFAULTS = {
    # The Cast receiver normally sends clientCapabilities; this is the fallback.
    "chromecast": {"video": ["h264"], "audio": ["aac", "mp3", "opus"],
                   "containers": ["mp4", "webm"], "hdr": False, "form": "tv", "ass": False},
    # The iOS player is mpv: it decodes and tone-maps nearly everything.
    "ios": {"video": _ALL_VIDEO, "audio": _ALL_AUDIO,
            "containers": ["mkv", "mp4", "mov", "webm", "avi", "ts"], "hdr": True, "form": "mobile", "ass": True},
    "android": {"video": ["h264", "hevc", "vp9", "av1"], "audio": ["aac", "mp3", "opus", "vorbis", "flac", "ac3", "eac3"],
                "containers": ["mkv", "mp4", "webm", "ts"], "hdr": False, "form": "mobile", "ass": True},
}
_CODEC_ALIASES = {"h265": "hevc", "x264": "h264", "avc": "h264", "mpeg2": "mpeg2video",
                  "dca": "dts", "dts-hd": "dts", "pcm_s16le": "pcm", "mp4a": "aac"}


def _platform(request: Request) -> str:
    q, h = request.query_params, request.headers
    raw = (q.get("X-Plex-Platform") or h.get("X-Plex-Platform") or "").lower()
    product = (q.get("X-Plex-Product") or h.get("X-Plex-Product") or "").lower()
    if "chromecast" in raw or "cast" in product:
        return "chromecast"
    if "android" in raw:
        return "android"
    return "ios"  # iOS sends "Generic" on transcode requests


def _profile_codecs(extra: str) -> dict:
    """Codec and container lists named in an X-Plex-Client-Profile-Extra value."""
    out = {"video": [], "audio": [], "containers": []}
    for directive in re.findall(r"(add-[a-z-]+|append-[a-z-]+)\(([^)]*)\)", extra or ""):
        name, args = directive
        if "limitation" in name or "settings" in name:
            continue
        params = dict(parse_qsl(args.replace("&amp;", "&")))
        for key, bucket in (("videoCodec", "video"), ("audioCodec", "audio"), ("container", "containers")):
            for c in (params.get(key) or "").split(","):
                c = _CODEC_ALIASES.get(c.strip().lower(), c.strip().lower())
                if c and c != "*" and c not in out[bucket] and params.get("type", "videoProfile") != "subtitleProfile":
                    out[bucket].append(c)
    return out


def _max_resolution(request: Request) -> Optional[str]:
    v = request.query_params.get("videoResolution") or ""
    m = re.fullmatch(r"\d+x(\d+)", v)
    return f"{m.group(1)}p" if m else None


def client_capabilities(request: Request) -> tuple[dict, dict]:
    """(client_capabilities, platform defaults) for a Plex transcode request."""
    plat = _PLATFORM_DEFAULTS[_platform(request)]
    raw = request.query_params.get("clientCapabilities")
    if raw:
        try:
            caps = json.loads(raw)
            if isinstance(caps, dict) and caps.get("codecs_video") is not None:
                return caps, plat
        except ValueError:
            log.info("Silo gateway: unreadable clientCapabilities, deriving from the Plex profile")
    named = _profile_codecs(unquote(request.query_params.get("X-Plex-Client-Profile-Extra") or
                                    request.headers.get("X-Plex-Client-Profile-Extra") or ""))
    video = named["video"] or plat["video"]
    audio = named["audio"] or plat["audio"]
    containers = named["containers"] or plat["containers"]
    caps = {"video_evidence": "declared", "audio_evidence": "declared",
            "codecs_video": video, "codecs_video_hardware": [c for c in video if c in ("h264", "hevc")],
            "codecs_audio": audio, "containers": containers, "hdr": plat["hdr"]}
    mr = _max_resolution(request)
    if mr:
        caps["max_resolution"] = mr
    return caps, plat


def _delivery(enabled: bool, containers, video, audio, plat: dict, embedded_text: bool, claims=(),
              h264_8bit_only: bool = False) -> dict:
    features = ["explicit_codec_lists_v1"] + (["h264_8bit_only_v1"] if h264_8bit_only else [])
    return {
        "enabled": enabled, "supported_on_device": True,
        "containers": list(containers), "video_codecs": list(video), "audio_decode_codecs": list(audio),
        "audio_passthrough_codecs": [],
        "subtitles": {"sidecar_text": True, "ass_styling": plat["ass"], "embedded_bitmap": False,
                      "sidecar_bitmap": False, "font_attachments": False, "embedded_text": embedded_text},
        "features": features, "auth_header_refresh": False, "validated_claims": list(claims),
        "transformations": [],
    }


def start_body(request: Request, s: silo.SiloSession, installation_id: str, version: dict,
               pick: dict, platform: str) -> dict:
    q = request.query_params
    caps, plat = client_capabilities(request)
    video, audio = caps.get("codecs_video") or [], caps.get("codecs_audio") or []
    if q.get("directStreamAudio") == "0":
        audio = ["aac"]  # Plex's "convert the audio": only AAC passes unconverted
    protocol = (q.get("protocol") or "http").lower()
    direct_play = q.get("directPlay", "1") != "0"
    direct_stream = q.get("directStream", "1") != "0"
    deliveries = {
        "original_http": _delivery(direct_play, caps.get("containers") or [], video, audio, plat,
                                   embedded_text=True,
                                   claims=() if platform == "chromecast" else ("client_selected_audio_track_v1",)),
        # Always offered: Silo converts audio and re-encodes video only into HLS.
        "hls": _delivery(True, ["hls"], video, audio, plat, embedded_text=False,
                         h264_8bit_only=platform == "chromecast"),
    }
    # Progressive remux only for clients that play `start` itself (Android, the
    # receiver). The iOS player opens start.m3u8 after a protocol=http decision.
    if protocol != "hls" and direct_stream and platform != "ios":
        deliveries["progressive"] = _delivery(True, ["mkv", "mp4"], video, audio, plat, embedded_text=False)
    try:
        offset = max(0.0, float(q.get("offset") or 0))
    except ValueError:
        offset = 0.0
    body = {
        "installation_id": installation_id, "protocol_version": 3,
        "client_features": ["playback_plan_v3"], "file_id": str(version["file_id"]),
        "profile_id": s.profile_id, "playback_attempt_id": str(uuid.uuid4()),
        "quality_preference": "auto", "subtitle_fidelity_preference": "preserve",
        "start_position": offset, "client_capabilities": caps,
        "client_playback_context": {
            "protocol_version": 3, "form_factor": plat["form"], "app_version": "poptonium-gateway",
            "device": {"platform": platform},
            "output": {"sink_type": "cast"} if platform == "chromecast" else {},
            "deliveries": deliveries,
        },
    }
    try:
        cap = int(q.get("maxVideoBitrate") or 0)
    except ValueError:
        cap = 0
    if cap > 0:
        body["bandwidth_cap_kbps"] = cap
    audio_pick = pick.get("audio")
    if q.get("audioStreamID"):
        d = sm.decode_stream_id(q["audioStreamID"])
        if d and d[1] == "audio":
            audio_pick = d[2]
    if audio_pick is not None:
        body["audio_track_index"] = int(audio_pick)
    sub = pick.get("subtitle", -1)
    if q.get("subtitleStreamID"):
        d = sm.decode_stream_id(q["subtitleStreamID"])
        sub = d[2] if d and d[1] == "subtitle" else -1
    if sub is not None and sub >= 0 and (q.get("subtitles") or "auto") != "none":
        body["subtitle_track_index"] = int(sub)
    return body


# ---------- decision ----------

def _path_key(request: Request) -> str:
    path = request.query_params.get("path") or ""
    m = re.match(r"^/library/metadata/([^/?]+)", unquote(path))
    if not m:
        raise HTTPException(400, "path must name /library/metadata/{ratingKey}")
    return unquote(m.group(1))


def _session_key(request: Request) -> str:
    q = request.query_params
    return q.get("session") or q.get("X-Plex-Session-Identifier") or str(uuid.uuid4())


def _digest(request: Request) -> str:
    # Not `protocol`: iOS decides with protocol=http and opens start.m3u8 with
    # protocol=hls, and that pair must map to one Silo session.
    keep = ("path", "mediaIndex", "partIndex", "offset", "directPlay", "directStream",
            "directStreamAudio", "maxVideoBitrate", "subtitles", "audioStreamID",
            "subtitleStreamID", "videoResolution")
    return json.dumps([request.query_params.get(k) for k in keep])


_TRANSFORM_VIDEO = ("video_to_", "tone_map", "burn_in")


def plex_decision(item_meta: dict, media_index: int, decision: dict) -> dict:
    """A Silo v3 decision as a Plex transcode decision MediaContainer."""
    if decision.get("outcome") != "playable":
        term = decision.get("terminal") or {}
        text = term.get("message") or term.get("reason") or "Silo cannot play this file"
        return {"MediaContainer": {"size": 0, "generalDecisionCode": 3000, "generalDecisionText": text,
                                   "directPlayDecisionCode": 3000, "directPlayDecisionText": text,
                                   "transcodeDecisionCode": 3000, "transcodeDecisionText": text,
                                   "siloTerminalReason": term.get("reason")}}
    plan = decision.get("playback_plan") or {}
    delivery = plan.get("delivery")
    stream = plan.get("stream") or {}
    recipe = plan.get("effective_recipe") or {}
    names = [t.get("name") or "" for t in plan.get("transformations") or []]
    video_copy = not any(n.startswith(_TRANSFORM_VIDEO) for n in names)
    audio_copy = not any(n.startswith("audio_") for n in names)
    sub = plan.get("subtitle") or {}
    burn = sub.get("mode") == "burn_in"
    direct = delivery == "original_http"

    media = json.loads(json.dumps((item_meta.get("Media") or [{}])[min(media_index, len(item_meta.get("Media") or [1]) - 1)]))
    part = (media.get("Part") or [{}])[0]
    selected_audio = (plan.get("selected_tracks") or {}).get("audio") or {}
    selected_sub = (plan.get("selected_tracks") or {}).get("subtitle") or {}
    for st in part.get("Stream") or []:
        d = sm.decode_stream_id(st.get("id"))
        if st.get("streamType") == 1:
            st["decision"] = "copy" if video_copy else "transcode"
            if not direct and not video_copy:
                st.update({k: v for k, v in (("codec", recipe.get("video_codec")), ("width", recipe.get("width")),
                                             ("height", recipe.get("height")), ("bitrate", recipe.get("bitrate_kbps"))) if v})
        elif st.get("streamType") == 2:
            is_sel = d is not None and selected_audio.get("index") is not None and d[2] == selected_audio["index"]
            if selected_audio.get("index") is not None:
                st["selected"] = is_sel
            if st.get("selected"):
                st["decision"] = "copy" if audio_copy else "transcode"
                if not audio_copy and recipe.get("audio_codec"):
                    st["codec"], st["channels"] = recipe["audio_codec"], recipe.get("audio_channels") or st.get("channels")
        elif st.get("streamType") == 3:
            is_sel = d is not None and selected_sub.get("index") is not None and d[2] == selected_sub["index"]
            st["selected"] = is_sel
            if is_sel:
                st["decision"] = "burn" if burn else "copy"
    if direct:
        part["decision"] = media["decision"] = "directplay"
        media["protocol"] = "http"
        general, dp, tc = 1000, 1000, 1000
        text = "Direct play OK."
    else:
        part["decision"] = media["decision"] = "transcode"
        media["protocol"] = "hls" if stream.get("protocol") == "hls" else "http"  # http_progressive
        media["container"] = part["container"] = stream.get("container") or ("mpegts" if media["protocol"] == "hls" else "mkv")
        if not video_copy and recipe.get("video_codec"):
            media["videoCodec"] = recipe["video_codec"]
        if not audio_copy and recipe.get("audio_codec"):
            media["audioCodec"] = recipe["audio_codec"]
        if recipe.get("bitrate_kbps"):
            media["bitrate"] = recipe["bitrate_kbps"]
        general, dp, tc = 1001, 3000, 1000
        text = "Direct stream" if video_copy and audio_copy else "Transcode"
    media["selected"] = True
    part["selected"] = True
    timeline = plan.get("timeline") or {}
    # Where the delivered stream sits on the media timeline: media time = player
    # time + timelineOffset; playerStart is where the player should begin.
    media["timelineOffset"] = timeline.get("timeline_offset_seconds") or 0
    media["playerStart"] = timeline.get("player_start_seconds") or 0
    meta = {k: v for k, v in item_meta.items() if k != "Media"}
    meta["Media"] = [media]
    return {"MediaContainer": {
        "size": 1, "allowSync": "0",
        "generalDecisionCode": general, "generalDecisionText": text,
        "directPlayDecisionCode": dp, "directPlayDecisionText": "Direct play OK." if direct else
        f"Direct play not available: {plan.get('decision_reason') or 'conversion needed'}",
        "transcodeDecisionCode": tc, "transcodeDecisionText": text,
        "siloDelivery": delivery, "siloDecisionReason": plan.get("decision_reason"),
        "siloTimelineOffset": timeline.get("timeline_offset_seconds"),
        "siloStreamOriginSeconds": timeline.get("stream_origin_seconds"),
        "Metadata": [meta],
    }}


async def _start(request: Request, s: silo.SiloSession, platform: Optional[str] = None,
                 deliveries_only: Optional[str] = None) -> Play:
    """Start (or reuse, for the same session and query) a Silo session for `path`."""
    _prune()
    key = _session_key(request)
    digest = _digest(request)
    existing = _plays.get(key)
    if existing and not existing.stopped and existing.identity == s.identity and existing.params_digest == digest:
        existing.touch()
        return existing
    if existing and not existing.stopped:
        await stop_play(s, existing)
    psid = request.query_params.get("X-Plex-Session-Identifier")
    if psid:
        # A new decision for the same playback replaces the old Silo session.
        for other in [p for p in _plays.values() if p.psid == psid and p.identity == s.identity
                      and not p.stopped and p.key != key]:
            await stop_play(s, other)
    rk = _path_key(request)
    item = await silo.get_json(s, f"catalog/items/{quote(rk, safe='')}")
    versions = item.get("versions") or []
    if not versions:
        raise HTTPException(404, "Nothing to play for this item")
    try:
        mi = int(request.query_params.get("mediaIndex") or 0)
    except ValueError:
        mi = 0
    version = versions[min(max(mi, 0), len(versions) - 1)]
    platform = platform or _platform(request)
    body = start_body(request, s, await silo.installation_id(s), version,
                      await gw.pick(s, version["file_id"]), platform)
    if deliveries_only:
        d = body["client_playback_context"]["deliveries"]
        body["client_playback_context"]["deliveries"] = {deliveries_only: dict(d[deliveries_only], enabled=True)}
    r = await silo.call(s, "POST", "playback/start", json_body=body, timeout=60)
    decision = r.json()
    play = Play(key, s, silo.token_from(request) or "", rk, version["file_id"], decision, digest)
    play.psid = psid
    _ensure_reaper()
    meta = sm.metadata(item, detail=True, picks=await gw.picks_for(s))
    gw.remember_files([meta])
    play.plex_decision = plex_decision(meta, mi, decision)
    await gw.save_folds()
    if decision.get("outcome") == "playable":
        _plays[key] = play
        log.info("Silo play %s: %s %s -> %s (%s)", key, rk, version["file_id"], play.delivery,
                 (play.plan.get("decision_reason") or ""))
    else:
        log.info("Silo play %s: %s not playable: %s", key, rk, decision.get("terminal"))
    return play


@router.get("/video/:/transcode/universal/decision")
async def decision(request: Request):
    s = await silo.require_session(request)
    play = await _start(request, s)
    return JSONResponse(play.plex_decision)


def _prefix(request: Request) -> str:
    """The gateway's own path prefix as the client sees it (/silo or /poptonium/silo)."""
    path = request.url.path
    i = path.find("/silo/")
    return path[:i + len("/silo")] if i >= 0 else "/silo"


@router.get("/video/:/transcode/universal/start")
@router.get("/video/:/transcode/universal/start.m3u8")
@router.get("/video/:/transcode/universal/start.mkv")
async def start(request: Request):
    s = await silo.require_session(request)
    play = await _start(request, s)
    if play.silo_sid is None:
        mc = play.plex_decision["MediaContainer"]
        raise HTTPException(400, mc.get("generalDecisionText") or "Not playable")
    if request.url.path.endswith(".m3u8") and not play.is_hls:
        # A playlist asked for a session Silo planned as a file: replan as HLS.
        await stop_play(s, play)
        play = await _start(request, s, deliveries_only="hls")
    if play.is_hls:
        return await _hls(request, play, play.stream_url)
    return await _bytes(request, s, play)


# ---------- media transport ----------

_PASS_HEADERS = ("content-type", "content-length", "content-range", "accept-ranges", "etag",
                 "last-modified", "cache-control", "content-disposition")


async def _open(url: str, request: Request, headers: dict) -> httpx.Response:
    h = dict(headers)
    if request.headers.get("range"):
        h["Range"] = request.headers["range"]
    if request.headers.get("if-range"):
        h["If-Range"] = request.headers["if-range"]
    req = http_client().build_request(request.method if request.method == "HEAD" else "GET", url,
                                      headers=h, timeout=httpx.Timeout(30, read=120))
    try:
        return await http_client().send(req, stream=True)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Silo media unreachable: {e}")


async def _pipe(url: str, request: Request, headers: dict) -> Response:
    up = await _open(url, request, headers)
    out = {k: v for k, v in up.headers.items() if k.lower() in _PASS_HEADERS}
    if up.status_code >= 400:
        body = await up.aread()
        await up.aclose()
        status = 404 if up.status_code == 410 else up.status_code
        return Response(content=body, status_code=status, headers={k: v for k, v in out.items()
                                                                     if k.lower() == "content-type"})
    return StreamingResponse(up.aiter_raw(), status_code=up.status_code, headers=out,
                             background=BackgroundTask(up.aclose))


async def _bytes(request: Request, s: silo.SiloSession, play: Play) -> Response:
    play.touch()
    return await _pipe(silo.api_url(play.stream_url), request, s.headers())


def _rewrite_playlist(text: str, upstream: str, request: Request, play: Play) -> str:
    """Point every URI of a Silo playlist at /silo/hls/{play}/..., carrying the token."""
    base = f"{_prefix(request)}/hls/{quote(play.key, safe='')}/"
    token = quote(silo.token_from(request) or play.token, safe="")
    api_root = urlsplit(silo.api_url("x")).path[:-1]  # "/api/v2/"

    def gateway(uri: str) -> str:
        absolute = urljoin(upstream, uri)
        parts = urlsplit(absolute)
        path = parts.path
        if not path.startswith(api_root):
            return uri
        query = "&".join(x for x in (parts.query, f"X-Plex-Token={token}") if x)
        return f"{base}{path[len(api_root):]}?{query}"

    out = []
    for line in text.splitlines():
        if line and not line.startswith("#"):
            out.append(gateway(line.strip()))
        elif 'URI="' in line:
            out.append(re.sub(r'URI="([^"]+)"', lambda m: f'URI="{gateway(m.group(1))}"', line))
        else:
            out.append(line)
    return "\n".join(out) + "\n"


async def _hls(request: Request, play: Play, silo_path: str) -> Response:
    """Fetch a Silo playlist and answer it rewritten."""
    s = await silo.require_session(request)
    url = silo.api_url(silo_path)
    r = await http_client().get(url, headers=s.headers(), timeout=60)
    if r.status_code != 200:
        raise HTTPException(404 if r.status_code == 410 else r.status_code, "Playlist unavailable")
    body = _rewrite_playlist(r.text, url, request, play)
    return Response(content=body, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-cache"})


@router.api_route("/hls/{play_key}/{rest:path}", methods=["GET", "HEAD"])
async def hls(play_key: str, rest: str, request: Request):
    s = await silo.require_session(request)
    play = _plays.get(unquote(play_key))
    if play is None or play.identity != s.identity or play.stopped:
        raise HTTPException(404, "Playback session ended")
    if not play.silo_sid or play.silo_sid not in rest:
        raise HTTPException(403, "Not part of this playback session")
    play.touch()
    query = [(k, v) for k, v in request.query_params.multi_items() if k.lower() != "x-plex-token"]
    silo_path = "/api/v2/" + rest + (f"?{urlencode(query)}" if query else "")
    if rest.endswith(".m3u8"):
        return await _hls(request, play, silo_path)
    return await _pipe(silo.api_url(silo_path), request, s.headers())


@router.api_route("/library/parts/{part_id}/{rest:path}", methods=["GET", "HEAD"])
async def part_file(part_id: str, rest: str, request: Request):
    """Direct play: the original file through the item's original_http session,
    starting one (from position 0; the player seeks) when there is none."""
    s = await silo.require_session(request)
    play = _latest(s.identity, file_id=part_id, delivery="original_http")
    if play is None:
        play = await _start_file(request, s, part_id)
        if play.delivery != "original_http":
            await stop_play(s, play)
            raise HTTPException(409, "Silo will not serve this file directly; use the transcoder")
    return await _bytes(request, s, play)


async def _start_file(request: Request, s: silo.SiloSession, file_id: str) -> Play:
    """An original_http session for a media file, from position 0. Needs no item:
    Silo starts playback by file id, so this works with no prior gateway state."""
    if not str(file_id).isdigit():
        raise HTTPException(404, "No such file")
    _prune()
    body = start_body(request, s, await silo.installation_id(s), {"file_id": str(file_id)},
                      await gw.pick(s, file_id), _platform(request))
    body["start_position"] = 0.0
    body.pop("subtitle_track_index", None)
    d = body["client_playback_context"]["deliveries"]
    body["client_playback_context"]["deliveries"] = {"original_http": dict(d["original_http"], enabled=True)}
    r = await silo.call(s, "POST", "playback/start", json_body=body, timeout=60)
    decision = r.json()
    if decision.get("outcome") != "playable":
        term = decision.get("terminal") or {}
        raise HTTPException(409, term.get("message") or "Silo will not serve this file directly")
    key = f"direct-{file_id}-{uuid.uuid4().hex[:8]}"
    play = Play(key, s, silo.token_from(request) or "", gw.file_items.get(str(file_id), ""),
                file_id, decision, "")
    _plays[key] = play
    _ensure_reaper()
    log.info("Silo play %s: file %s -> %s", key, file_id, play.delivery)
    return play


# ---------- progress ----------

async def _progress(s: silo.SiloSession, play: Play, position: float, paused: bool) -> Optional[dict]:
    play.touch()
    play.sequence += 1
    play.position, play.paused = position, paused
    try:
        r = await silo.call(s, "POST", f"playback/{play.silo_sid}/progress",
                            json_body={"installation_id": await silo.installation_id(s),
                                       "sequence": play.sequence, "position": round(position, 3),
                                       "is_paused": paused}, ok=(200,))
        return r.json()
    except HTTPException as e:
        if e.status_code in (404, 410):
            play.stopped = True
            return {"ended": True, "status": e.status_code, "detail": e.detail}
        raise


async def stop_play(s: silo.SiloSession, play: Play, position: Optional[float] = None) -> None:
    if play.stopped or not play.silo_sid:
        play.stopped = True
        return
    play.stopped = True
    body = {"installation_id": await silo.installation_id(s), "stop_id": str(uuid.uuid4())}
    pos = play.position if position is None else position
    if play.sequence or position is not None:
        play.sequence += 1
        body.update(sequence=play.sequence, position=round(pos, 3), is_paused=True)
    try:
        await silo.call(s, "DELETE", f"playback/{play.silo_sid}", json_body=body, ok=(200, 404, 410))
    except HTTPException as e:
        log.info("Silo stop for %s failed: %s", play.key, e.detail)


def _ms(v) -> Optional[float]:
    try:
        return float(v) / 1000.0
    except (TypeError, ValueError):
        return None


@router.api_route("/:/timeline", methods=["GET", "POST"])
async def timeline(request: Request):
    s = await silo.require_session(request)
    q = request.query_params
    rk = q.get("ratingKey") or ""
    if not rk and (q.get("key") or "").startswith("/library/metadata/"):
        rk = q["key"].rsplit("/", 1)[-1]
    rk = unquote(rk)
    state = (q.get("state") or "playing").lower()
    play = None
    sid = q.get("X-Plex-Session-Identifier")
    if sid and sid in _plays and _plays[sid].rating_key == rk and not _plays[sid].stopped:
        play = _plays[sid]
    play = play or _latest(s.identity, rating_key=rk)
    pos = _ms(q.get("time"))
    if play is None or pos is None:
        return {"MediaContainer": {"size": 0}}
    if state == "stopped":
        await stop_play(s, play, pos)
        gw._list_cache.clear()
        return {"MediaContainer": {"size": 0}}
    res = await _progress(s, play, pos, paused=state in ("paused", "buffering"))
    if res and res.get("ended"):
        text = "Playback was stopped on the server" if res["status"] == 410 else "Playback session expired"
        return {"MediaContainer": {"size": 0, "terminationCode": 2006 if res["status"] == 410 else 2004,
                                   "terminationText": text}}
    return {"MediaContainer": {"size": 0}}


@router.get("/video/:/transcode/universal/ping")
async def ping(request: Request):
    s = await silo.require_session(request)
    play = _plays.get(request.query_params.get("session") or "")
    if play and play.identity == s.identity and not play.stopped:
        await _progress(s, play, play.position, paused=True)
    return Response(status_code=200)


@router.get("/video/:/transcode/universal/stop")
async def stop(request: Request):
    s = await silo.require_session(request)
    play = _plays.get(request.query_params.get("session") or "")
    if play and play.identity == s.identity:
        await stop_play(s, play)
    return Response(status_code=200)


# ---------- subtitles ----------

def _sub_entry(play_plan: dict, ordinal: int) -> Optional[dict]:
    for e in (play_plan.get("subtitle") or {}).get("inventory") or []:
        if e.get("combined_index") == ordinal:
            return e
    return None


def _with_ext(url: str, ext: str) -> str:
    path, sep, query = url.partition("?")
    path = re.sub(r"\.(vtt|srt|ass|ssa|sup)$", f".{ext}", path)
    return path + sep + query


@router.get("/library/streams/{stream}")
async def subtitle_stream(stream: str, request: Request):
    """A whole subtitle track (sidecar or embedded), times from the file start.
    ``.srt``/``.vtt``/``.ass`` on the path or ``format=webvtt|ass|srt`` picks the format."""
    s = await silo.require_session(request)
    sid, _, ext = stream.partition(".")
    d = await gw.decode_stream(sid)
    if not d or d[1] != "subtitle":
        raise HTTPException(404, "No such subtitle stream")
    file_id, _, ordinal = d
    fmt = (request.query_params.get("format") or ext or "").lower()
    ext = {"webvtt": "vtt", "vtt": "vtt", "ass": "ass", "ssa": "ass", "srt": "srt", "subrip": "srt"}.get(fmt)
    temp = None
    play = _latest(s.identity, file_id=file_id)
    if play is None:
        temp = play = await _start_file(request, s, file_id)
    try:
        entry = _sub_entry(play.plan, ordinal)
        if not entry or not entry.get("url"):
            raise HTTPException(415, "This subtitle can only be burned in")
        url = entry["url"]
        if ext:
            if ext == "ass" and (entry.get("codec") or "") not in ("ass", "ssa"):
                raise HTTPException(415, "ASS output needs an ASS/SSA source")
            url = _with_ext(url, ext)
        r = await http_client().get(silo.api_url(url), headers=s.headers(), timeout=60)
        if r.status_code != 200:
            raise HTTPException(502 if r.status_code >= 500 else r.status_code, "Subtitle unavailable")
        ctype = r.headers.get("content-type") or "text/plain; charset=utf-8"
        return Response(content=r.content, media_type=ctype)
    finally:
        if temp is not None:
            asyncio.create_task(stop_play(s, temp))


# ---------- play queues ----------

# Play queues live in SQLite (silo_play_queues) so up-next survives a restart. Ids
# are the row id and row id * 1000 + position: small integers (the clients hold
# them in 32-bit Ints). Queues older than QUEUE_TTL are dropped.
QUEUE_TTL = 3 * 86400


async def _queue(qid: int) -> Optional[dict]:
    db = await gw.get_db()
    try:
        await gw.ensure_state(db)
        cur = await db.execute("SELECT * FROM silo_play_queues WHERE id = ?", (qid,))
        row = await cur.fetchone()
    finally:
        await db.close()
    if not row or row["created_at"] < time.time() - QUEUE_TTL:
        return None
    return {"identity": row["identity"], "uri": row["uri"], "items": json.loads(row["items"])}


async def _save_queue(identity: str, uri: str, items: list) -> int:
    now = time.time()
    db = await gw.get_db()
    try:
        await gw.ensure_state(db)
        await db.execute("DELETE FROM silo_play_queues WHERE created_at < ?", (now - QUEUE_TTL,))
        cur = await db.execute("INSERT INTO silo_play_queues (identity, uri, items, created_at) VALUES (?, ?, '[]', ?)",
                               (identity, uri, now))
        qid = cur.lastrowid
        for i, it in enumerate(items):
            it["playQueueItemID"] = qid * 1000 + i + 1
        await db.execute("UPDATE silo_play_queues SET items = ? WHERE id = ?", (json.dumps(items), qid))
        await db.commit()
    finally:
        await db.close()
    return qid


async def _next_episodes(s: silo.SiloSession, item: dict, limit: int = 25) -> list:
    series = item.get("series_id")
    if not series:
        return []
    seasons = (await silo.get_json(s, f"catalog/series/{quote(series, safe='')}/seasons")).get("items") or []
    out, started = [], False
    for season in sorted(seasons, key=lambda x: x.get("season_number") or 0):
        n = season.get("season_number") or 0
        if n < (item.get("season_number") or 0) or n == 0:
            continue
        eps = (await silo.get_json(s, f"catalog/items/{quote(str(season['content_id']), safe='')}/episodes",
                                   gw.IMG)).get("items") or []
        for e in sorted(eps, key=lambda x: x.get("episode_number") or 0):
            if not started:
                if n == item.get("season_number") and (e.get("episode_number") or 0) <= (item.get("episode_number") or 0):
                    continue
                started = True
            out.append(sm.metadata(dict(e, type="episode", series_id=series,
                                        series_title=item.get("series_title")),
                                   season_key=str(season["content_id"])))
            if len(out) >= limit:
                return out
    return out


def _queue_container(qid: int, qd: dict) -> dict:
    return {"MediaContainer": {
        "size": len(qd["items"]), "playQueueID": qid, "playQueueVersion": 1,
        "playQueueSelectedItemID": qd["items"][0]["playQueueItemID"] if qd["items"] else 0,
        "playQueueSelectedItemOffset": 0, "playQueueSelectedMetadataItemID": qd["items"][0]["ratingKey"] if qd["items"] else None,
        "playQueueShuffled": False, "playQueueSourceURI": qd["uri"], "playQueueTotalCount": len(qd["items"]),
        "Metadata": qd["items"],
    }}


@router.post("/playQueues")
async def create_play_queue(request: Request):
    s = await silo.require_session(request)
    uri = request.query_params.get("uri") or ""
    m = re.search(r"/library/metadata/([^/?]+)", unquote(uri))
    if not m:
        raise HTTPException(400, "uri must name /library/metadata/{ratingKey}")
    rk = unquote(m.group(1))
    item = await silo.get_json(s, f"catalog/items/{quote(rk, safe='')}")
    first = await gw.item_metadata(s, rk)
    items = [first]
    if item.get("type") == "episode" and request.query_params.get("continuous") == "1":
        try:
            items += await _next_episodes(s, item)
        except HTTPException as e:
            log.info("Silo play queue: next episodes failed: %s", e.detail)
    gw.remember_files(items)
    qid = await _save_queue(s.identity, uri, items)
    await gw.save_folds()
    return _queue_container(qid, {"uri": uri, "items": items})


@router.get("/playQueues/{queue_id}")
async def get_play_queue(queue_id: str, request: Request):
    s = await silo.require_session(request)
    try:
        qid = int(queue_id)
    except ValueError:
        raise HTTPException(404, "No such play queue")
    qd = await _queue(qid)
    if not qd or qd["identity"] != s.identity:
        raise HTTPException(404, "No such play queue")
    return _queue_container(qid, qd)
