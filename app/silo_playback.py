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

from . import silo, silo_people
from . import silo_gateway as gw
from . import silo_map as sm
from .config import log
from .http_client import http_client

router = APIRouter(prefix="/silo")

_PLAY_TTL = 6 * 3600
# Silo limits concurrent transcodes, so sessions nobody touches (no segment,
# byte range, timeline or ping) for this long are stopped (reap_idle, run every
# minute by the scheduler, see server.startup).
IDLE_STOP = 300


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
        self.token_hash = silo._digest(token) if token else None
        self.decision = decision

    def touch(self) -> None:
        self.last_seen = time.time()

    @classmethod
    def restore(cls, row) -> "Play":
        p = cls.__new__(cls)
        decision = json.loads(row["decision"])
        plan = decision.get("playback_plan") or {}
        p.key, p.identity, p.token, p.token_hash = row["key"], row["identity"], "", row["token_hash"]
        p.rating_key, p.file_id, p.decision = row["rating_key"], row["file_id"], decision
        p.silo_sid, p.plan, p.delivery = decision.get("session_id"), plan, plan.get("delivery")
        p.stream_url = (plan.get("stream") or {}).get("url") or ""
        p.sequence, p.position, p.paused = row["sequence"], row["position"], False
        p.created, p.last_seen = row["created_at"], time.time()
        p.params_digest, p.psid, p.stopped = row["params_digest"], row["psid"], False
        p.plex_decision = json.loads(row["plex_decision"]) if row["plex_decision"] else None
        return p

    @property
    def is_hls(self) -> bool:
        return (self.plan.get("stream") or {}).get("protocol") == "hls"


_plays: dict[str, Play] = {}
# Live plays are also kept in SQLite (silo_plays), so a backend restart doesn't
# lose the mapping to Silo sessions that are still running.
_loaded = False


async def _plays_db():
    db = await gw.get_db()
    await db.execute("CREATE TABLE IF NOT EXISTS silo_plays (key TEXT PRIMARY KEY, identity TEXT NOT NULL, "
                     "token_hash TEXT, rating_key TEXT, file_id TEXT, decision TEXT NOT NULL, "
                     "params_digest TEXT, plex_decision TEXT, psid TEXT, sequence INTEGER NOT NULL DEFAULT 0, "
                     "position REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL)")
    return db


async def _persist(play: Play) -> None:
    db = await _plays_db()
    try:
        await db.execute(
            "INSERT OR REPLACE INTO silo_plays (key, identity, token_hash, rating_key, file_id, decision, "
            "params_digest, plex_decision, psid, sequence, position, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (play.key, play.identity, play.token_hash, play.rating_key, play.file_id, json.dumps(play.decision),
             play.params_digest, json.dumps(play.plex_decision) if play.plex_decision else None, play.psid,
             play.sequence, play.position, play.created))
        await db.commit()
    finally:
        await db.close()


async def _save_progress(play: Play) -> None:
    db = await _plays_db()
    try:
        await db.execute("UPDATE silo_plays SET sequence = ?, position = ? WHERE key = ?",
                         (play.sequence, play.position, play.key))
        await db.commit()
    finally:
        await db.close()


async def _forget(*keys: str) -> None:
    """Drop ended plays, remembering their keys: a start URL of an ended session must
    not quietly open a new one (that takes a new decision at the current offset)."""
    if not keys:
        return
    now = time.time()
    db = await _plays_db()
    try:
        await db.execute("CREATE TABLE IF NOT EXISTS silo_ended (key TEXT PRIMARY KEY, ended_at REAL NOT NULL)")
        await db.executemany("DELETE FROM silo_plays WHERE key = ?", [(k,) for k in keys])
        await db.executemany("INSERT OR REPLACE INTO silo_ended (key, ended_at) VALUES (?, ?)",
                             [(k, now) for k in keys])
        await db.execute("DELETE FROM silo_plays WHERE created_at < ?", (now - _PLAY_TTL,))
        await db.execute("DELETE FROM silo_ended WHERE ended_at < ?", (now - _PLAY_TTL,))
        await db.commit()
    finally:
        await db.close()


async def _ended(key: str) -> bool:
    db = await _plays_db()
    try:
        await db.execute("CREATE TABLE IF NOT EXISTS silo_ended (key TEXT PRIMARY KEY, ended_at REAL NOT NULL)")
        cur = await db.execute("SELECT 1 FROM silo_ended WHERE key = ?", (key,))
        return await cur.fetchone() is not None
    finally:
        await db.close()


async def _revive(key: str) -> None:
    """A new decision reuses an ended session id: it is live again."""
    db = await _plays_db()
    try:
        await db.execute("CREATE TABLE IF NOT EXISTS silo_ended (key TEXT PRIMARY KEY, ended_at REAL NOT NULL)")
        await db.execute("DELETE FROM silo_ended WHERE key = ?", (key,))
        await db.commit()
    finally:
        await db.close()


async def _ensure_loaded() -> None:
    """Load persisted live plays once per process (after a restart)."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    db = await _plays_db()
    try:
        cur = await db.execute("SELECT * FROM silo_plays WHERE created_at > ?", (time.time() - _PLAY_TTL,))
        rows = await cur.fetchall()
    finally:
        await db.close()
    for row in rows:
        if row["key"] not in _plays:
            _plays[row["key"]] = Play.restore(row)
    if rows:
        log.info("Silo gateway: picked up %d live playback sessions", len(rows))
    

def _prune():
    cutoff = time.time() - _PLAY_TTL
    for k in [k for k, p in _plays.items() if p.created < cutoff or p.stopped]:
        _plays.pop(k, None)


async def reap_idle(now: Optional[float] = None) -> int:
    """Stop plays idle for IDLE_STOP seconds. Returns how many were stopped."""
    await _ensure_loaded()
    now = now or time.time()
    stopped = 0
    for play in [p for p in _plays.values() if not p.stopped and now - p.last_seen > IDLE_STOP]:
        s = await silo.session_by_hash(play.token_hash) if play.token_hash else None
        if s is None:
            play.stopped = True
            await _forget(play.key)
        else:
            await stop_play(s, play)
        stopped += 1
        log.info("Silo play %s stopped after %ds idle", play.key, int(now - play.last_seen))
    _prune()
    return stopped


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
    # A platform we can't tell ("Generic" alone): only what every player handles.
    "generic": {"video": ["h264"], "audio": ["aac"], "containers": ["mp4", "ts", "hls"],
                "hdr": False, "form": "mobile", "ass": False},
}
# What a Chromecast decodes per codec: it plays AAC and the like in stereo only and
# passes Dolby through up to 5.1. ClientCodecCapabilitiesV3 can't say this, so it goes
# on each delivery; Silo then converts the audio and leaves the video alone.
_CAST_MAX_CHANNELS = {"aac": 2, "mp3": 2, "opus": 2, "vorbis": 2, "flac": 2, "ac3": 6, "eac3": 6}
_CODEC_ALIASES = {"h265": "hevc", "x264": "h264", "avc": "h264", "mpeg2": "mpeg2video",
                  "dca": "dts", "dts-hd": "dts", "pcm_s16le": "pcm", "mp4a": "aac"}


def _platform(request: Request) -> str:
    """chromecast, android, ios or generic, from the query and the headers together:
    the apps send X-Plex-Platform=Generic in transcode queries and their real
    platform in the header."""
    q, h = request.query_params, request.headers
    said = " ".join(v.lower() for v in (q.get("X-Plex-Platform"), h.get("X-Plex-Platform"),
                                         q.get("X-Plex-Device"), h.get("X-Plex-Device")) if v)
    product = " ".join(v.lower() for v in (q.get("X-Plex-Product"), h.get("X-Plex-Product")) if v)
    if "chromecast" in said or "cast" in product:
        return "chromecast"
    if "android" in said:
        return "android"
    if re.search(r"\b(ios|ipados|tvos|iphone|ipad)\b", said):
        return "ios"
    return "generic"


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


def client_capabilities(request: Request, derive: bool = False) -> tuple[dict, dict]:
    """(client_capabilities, platform defaults) for a Plex transcode request.
    `derive` ignores a clientCapabilities parameter (Silo refused it)."""
    plat = _PLATFORM_DEFAULTS[_platform(request)]
    raw = None if derive else request.query_params.get("clientCapabilities")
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
               pick: dict, platform: str, derive: bool = False, prefs: Optional[dict] = None) -> dict:
    q = request.query_params
    caps, plat = client_capabilities(request, derive)
    video, audio = caps.get("codecs_video") or [], caps.get("codecs_audio") or []
    # Plex's directStreamAudio=0 ("convert the audio") applies to converted streams
    # only; direct play of the original stays as the device allows.
    converted_audio = ["aac"] if q.get("directStreamAudio") == "0" else audio
    protocol = (q.get("protocol") or "http").lower()
    direct_play = q.get("directPlay", "1") != "0"
    direct_stream = q.get("directStream", "1") != "0"
    deliveries = {
        "original_http": _delivery(direct_play, caps.get("containers") or [], video, audio, plat,
                                   embedded_text=True,
                                   claims=("client_selected_audio_track_v1",) if platform in ("ios", "android") else ()),
        # Always offered: Silo converts audio and re-encodes video only into HLS.
        "hls": _delivery(True, ["hls"], video, converted_audio, plat, embedded_text=False,
                         h264_8bit_only=platform == "chromecast"),
    }
    # Progressive remux only for clients that play `start` itself (Android, the
    # receiver). The iOS player opens start.m3u8 after a protocol=http decision.
    if protocol != "hls" and direct_stream and platform != "ios":
        deliveries["progressive"] = _delivery(True, ["mkv", "mp4"], video, converted_audio, plat,
                                              embedded_text=False)
    if platform == "chromecast":
        for d in deliveries.values():
            d["max_channels_by_codec"] = dict(_CAST_MAX_CHANNELS)
        if not direct_stream:
            # The receiver's last resort after a stream it could not play: H.264 and
            # stereo AAC, so nothing else is copied into it.
            deliveries["hls"].update(video_codecs=["h264"], audio_decode_codecs=["aac"])
    try:
        offset = max(0.0, float(q.get("offset") or 0))
    except ValueError:
        offset = 0.0
    body = {
        "installation_id": installation_id, "protocol_version": 3,
        "client_features": ["playback_plan_v3", "subrip_sidecar_v1"], "file_id": str(version["file_id"]),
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
    if (platform == "chromecast" and not direct_stream and q.get("directStreamAudio") == "0"
            and version.get("codec_video") == "h264" and version.get("bitrate")):
        # The receiver's very last try. H.264 with stereo AAC would be copied again; Silo
        # re-encodes only for a reason, so ask for clearly less than the source.
        under = int(version["bitrate"] * 0.8)
        cap = min(cap, under) if cap > 0 else under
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
    elif "subtitle" not in pick and q.get("subtitles") == "burn":
        # Nothing chosen: burn in what the metadata showed as selected.
        sub = sm.default_subtitle(version, sm.audio_index(version, audio_pick), prefs)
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
            if selected_sub.get("index") is not None:
                st["selected"] = is_sel  # otherwise the client draws the selected one itself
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


async def _silo_start(request: Request, s: silo.SiloSession, body_for) -> dict:
    """POST playback/start with body_for(derive); when Silo refuses a client-sent
    clientCapabilities (422), log it and start again with derived capabilities."""
    try:
        r = await silo.call(s, "POST", "playback/start", json_body=body_for(False), timeout=60)
    except HTTPException as e:
        if e.status_code != 422 or not request.query_params.get("clientCapabilities"):
            raise
        log.info("Silo refused the client's clientCapabilities (%s); using derived ones", e.detail)
        r = await silo.call(s, "POST", "playback/start", json_body=body_for(True), timeout=60)
    return r.json()


async def _start(request: Request, s: silo.SiloSession, platform: Optional[str] = None,
                 deliveries_only: Optional[str] = None) -> Play:
    """Start (or reuse, for the same session and query) a Silo session for `path`."""
    await _ensure_loaded()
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
    inst, choice = await silo.installation_id(s), await gw.pick(s, version["file_id"])
    prefs = await gw.prefs_for(s)

    def body_for(derive: bool) -> dict:
        body = start_body(request, s, inst, version, choice, platform, derive, prefs)
        if deliveries_only:
            d = body["client_playback_context"]["deliveries"]
            body["client_playback_context"]["deliveries"] = {deliveries_only: dict(d[deliveries_only], enabled=True)}
        return body
    decision = await _silo_start(request, s, body_for)
    play = Play(key, s, silo.token_from(request) or "", rk, version["file_id"], decision, digest)
    play.psid = psid
    meta = sm.metadata(item, detail=True, picks=await gw.picks_for(s), prefs=prefs)
    gw.remember_files([meta])
    play.plex_decision = plex_decision(meta, mi, decision)
    await gw.save_folds()
    if decision.get("outcome") == "playable":
        _plays[key] = play
        await _revive(key)
        await _persist(play)
        log.info("Silo play %s: %s %s -> %s (%s)", key, rk, version["file_id"], play.delivery,
                 (play.plan.get("decision_reason") or ""))
    else:
        log.info("Silo play %s: %s not playable: %s", key, rk, decision.get("terminal"))
    return play


@router.get("/video/:/transcode/universal/decision")
async def decision(request: Request):
    s = await silo.require_session(request)
    play = await _start(request, s)
    return JSONResponse(await silo_people.for_request(play.plex_decision, s, request))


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
    await _ensure_loaded()
    key = _session_key(request)
    live = _plays.get(key)
    if (live is not None and live.stopped) or (live is None and await _ended(key)):
        return _session_ended()  # restarting takes a new decision at the current offset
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


def _session_ended() -> Response:
    """The answer for media of a playback session that no longer runs: 410 with
    ``{"error": "playback_session_ended"}``. Clients start a new decision at the
    current position."""
    return JSONResponse({"error": "playback_session_ended",
                         "detail": "Start playback again from the current position"}, status_code=410)


async def _pipe(url: str, request: Request, headers: dict) -> Response:
    up = await _open(url, request, headers)
    out = {k: v for k, v in up.headers.items() if k.lower() in _PASS_HEADERS}
    if up.status_code >= 400:
        body = await up.aread()
        await up.aclose()
        if up.status_code == 410:
            return _session_ended()
        keep = {k: v for k, v in out.items() if k.lower() == "content-type"}
        if up.headers.get("retry-after"):
            keep["Retry-After"] = up.headers["retry-after"]
        return Response(content=body, status_code=up.status_code, headers=keep)
    return StreamingResponse(up.aiter_raw(), status_code=up.status_code, headers=out,
                             background=BackgroundTask(up.aclose))


async def _bytes(request: Request, s: silo.SiloSession, play: Play) -> Response:
    """The session's stream (original file or progressive remux). Silo answers 404
    for this URL only once the session is gone, so that is an ended session too."""
    play.touch()
    resp = await _pipe(silo.api_url(play.stream_url), request, s.headers())
    if resp.status_code in (404, 410):
        if not play.stopped:
            play.stopped = True
            await _forget(play.key)
        return _session_ended()
    return resp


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
    if r.status_code in (404, 410):
        # Silo ended the session (stopped, expired, or ended by an admin).
        if not play.stopped:
            play.stopped = True
            await _forget(play.key)
        return _session_ended()
    if r.status_code != 200:
        raise HTTPException(r.status_code if r.status_code < 500 else 502, "Playlist unavailable")
    body = _rewrite_playlist(r.text, url, request, play)
    return Response(content=body, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-cache"})


@router.api_route("/hls/{play_key}/{rest:path}", methods=["GET", "HEAD"])
async def hls(play_key: str, rest: str, request: Request):
    s = await silo.require_session(request)
    await _ensure_loaded()
    play = _plays.get(unquote(play_key))
    if play is None or play.identity != s.identity or play.stopped:
        return _session_ended()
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
    await _ensure_loaded()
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
    inst, choice = await silo.installation_id(s), await gw.pick(s, file_id)
    # The client already chose to play this file as is (or only wants its subtitles),
    # so declare every codec: only the original's bytes are served.
    platform = "chromecast" if _platform(request) == "chromecast" else "ios"

    def body_for(derive: bool) -> dict:
        body = start_body(request, s, inst, {"file_id": str(file_id)}, choice, platform, derive)
        if platform == "ios" and not request.query_params.get("clientCapabilities"):
            p = _PLATFORM_DEFAULTS["ios"]
            body["client_capabilities"].update(codecs_video=p["video"], codecs_audio=p["audio"],
                                               containers=p["containers"],
                                               codecs_video_hardware=["h264", "hevc"])
            o = body["client_playback_context"]["deliveries"]["original_http"]
            o.update(video_codecs=p["video"], audio_decode_codecs=p["audio"], containers=p["containers"])
        body["start_position"] = 0.0
        body.pop("subtitle_track_index", None)
        d = body["client_playback_context"]["deliveries"]
        body["client_playback_context"]["deliveries"] = {"original_http": dict(d["original_http"], enabled=True)}
        return body
    decision = await _silo_start(request, s, body_for)
    if decision.get("outcome") != "playable":
        term = decision.get("terminal") or {}
        raise HTTPException(409, term.get("message") or "Silo will not serve this file directly")
    key = f"direct-{file_id}-{uuid.uuid4().hex[:8]}"
    play = Play(key, s, silo.token_from(request) or "", gw.file_items.get(str(file_id), ""),
                file_id, decision, "")
    _plays[key] = play
    await _persist(play)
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
        await _save_progress(play)
        return r.json()
    except HTTPException as e:
        if e.status_code in (404, 410):
            play.stopped = True
            await _forget(play.key)
            return {"ended": True, "status": e.status_code, "detail": e.detail}
        raise


async def stop_play(s: silo.SiloSession, play: Play, position: Optional[float] = None) -> None:
    if play.stopped or not play.silo_sid:
        play.stopped = True
        return
    play.stopped = True
    await _forget(play.key)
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
    await _ensure_loaded()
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
    await _ensure_loaded()
    play = _plays.get(request.query_params.get("session") or "")
    if play and play.identity == s.identity and not play.stopped:
        await _progress(s, play, play.position, paused=True)
    return Response(status_code=200)


@router.get("/video/:/transcode/universal/stop")
async def stop(request: Request):
    s = await silo.require_session(request)
    await _ensure_loaded()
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


_SUB_TYPES = {"srt": "application/x-subrip; charset=utf-8", "vtt": "text/vtt; charset=utf-8",
              "ass": "text/x-ssa; charset=utf-8"}


def vtt_to_srt(text: str) -> str:
    """A WebVTT document as SubRip: numbered cues, comma decimals, no header,
    styles or notes, cue tags stripped."""
    cues = []
    for block in re.split(r"\r?\n\r?\n+", text.replace("\ufeff", "")):
        lines = [ln for ln in block.strip().splitlines()]
        idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if idx is None:
            continue
        start, _, end = lines[idx].partition("-->")
        end = end.strip().split(" ")[0]

        def ts(t: str) -> str:
            t = t.strip()
            if t.count(":") == 1:
                t = "00:" + t
            hms, _, ms = t.partition(".")
            return f"{hms},{(ms + '000')[:3]}"
        body = [re.sub(r"</?(c|v|i|b|u|ruby|rt|lang)[^>]*>", lambda m: m.group(0) if m.group(1) in "ibu" else "", ln)
                for ln in lines[idx + 1:]]
        cues.append(f"{len(cues) + 1}\n{ts(start)} --> {ts(end)}\n" + "\n".join(body))
    return "\n\n".join(cues) + "\n"


def _subtitle_response(content: bytes, ext: Optional[str]) -> Response:
    """Answer in the asked format, labelled for what it is."""
    text = content.decode("utf-8", "replace")
    is_vtt = text.lstrip("\ufeff").startswith("WEBVTT")
    if ext == "srt" and is_vtt:
        text, kind = vtt_to_srt(text), "srt"
    elif is_vtt:
        kind = "vtt"
    elif re.search(r"^\[Script Info\]", text, re.M):
        kind = "ass"
    else:
        kind = "srt"
    return Response(content=text.encode("utf-8"), media_type=_SUB_TYPES[kind])


@router.get("/library/streams/{stream}")
async def subtitle_stream(stream: str, request: Request):
    """A whole subtitle track (sidecar or embedded), times from the file start.
    ``.srt``/``.vtt``/``.ass`` on the path or ``format=webvtt|ass|srt`` picks the format."""
    s = await silo.require_session(request)
    await _ensure_loaded()
    sid, _, ext = stream.partition(".")
    d = await gw.decode_stream(sid)
    if not d or d[1] != "subtitle":
        raise HTTPException(404, "No such subtitle stream")
    file_id, _, ordinal = d
    fmt = (request.query_params.get("format") or ext or "").lower()
    ext = {"webvtt": "vtt", "vtt": "vtt", "ass": "ass", "ssa": "ass", "srt": "srt", "subrip": "srt"}.get(fmt)
    key = (s.identity, file_id, ordinal, ext or "")
    now = time.time()
    hit = _sub_cache.get(key)
    if hit and hit[0] > now:
        return _subtitle_response(hit[1], ext)
    job = _sub_jobs.get(key)
    if job is None or job.done() and job.exception() is not None:
        job = asyncio.get_running_loop().create_task(_fetch_subtitle(request, s, file_id, ordinal, ext))
        _sub_jobs[key] = job
    try:
        content = await asyncio.wait_for(asyncio.shield(job), SUB_WAIT)
    except asyncio.TimeoutError:
        # Silo is still extracting: the fetch goes on, and the retry gets it from cache.
        return Response("Subtitle is being prepared; retry shortly", status_code=503,
                        headers={"Retry-After": str(SUB_RETRY_AFTER)})
    except _Busy as busy:
        _sub_jobs.pop(key, None)
        return Response("Subtitle is being prepared; retry shortly", status_code=503,
                        headers={"Retry-After": busy.retry_after})
    except Exception:
        _sub_jobs.pop(key, None)
        raise
    _sub_jobs.pop(key, None)
    if len(_sub_cache) > 200:
        for k in sorted(_sub_cache, key=lambda k: _sub_cache[k][0])[:100]:
            _sub_cache.pop(k, None)
    _sub_cache[key] = (now + SUB_CACHE_TTL, content)
    return _subtitle_response(content, ext)


# Whole-track subtitle fetches. Silo extracts an embedded track the first time it is
# asked for, which can take longer than a player waits, so a fetch runs in the
# background: the request waits SUB_WAIT seconds, then answers 503 with Retry-After,
# and the finished track is kept for SUB_CACHE_TTL so the retry is instant.
SUB_WAIT = 4.0
SUB_RETRY_AFTER = 3
SUB_CACHE_TTL = 600
_sub_jobs: dict[tuple, asyncio.Task] = {}
_sub_cache: dict[tuple, tuple[float, bytes]] = {}


class _Busy(Exception):
    def __init__(self, retry_after: str):
        super().__init__(retry_after)
        self.retry_after = retry_after


async def _fetch_subtitle(request: Request, s: silo.SiloSession, file_id: str, ordinal: int,
                          ext: Optional[str]) -> bytes:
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
        r = await http_client().get(silo.api_url(url), headers=s.headers(), timeout=300)
        if r.status_code == 503:
            raise _Busy(r.headers.get("retry-after") or "2")
        if r.status_code != 200:
            raise HTTPException(502 if r.status_code >= 500 else r.status_code, "Subtitle unavailable")
        return r.content
    finally:
        if temp is not None:
            await stop_play(s, temp)  # Silo limits concurrent sessions: end it now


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
    for it in qd["items"]:
        it["playQueueItemID"] = int(it["playQueueItemID"])  # the clients decode Ints
    qid = int(qid)
    return {"MediaContainer": {
        "size": len(qd["items"]), "playQueueID": qid, "playQueueVersion": 1,
        "playQueueSelectedItemID": int(qd["items"][0]["playQueueItemID"]) if qd["items"] else 0,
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
    return await silo_people.for_request(_queue_container(qid, {"uri": uri, "items": items}), s, request)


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
    return await silo_people.for_request(_queue_container(qid, qd), s, request)
