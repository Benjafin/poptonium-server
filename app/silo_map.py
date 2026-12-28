"""Silo catalog objects in Plex Media Server shapes.

Pure functions, no I/O: the gateway (``silo_gateway``) fetches from Silo and
hands the JSON here. The shapes follow what the iOS, Android and Cast clients
decode (see their PlexModels): ``ratingKey`` is a string (Silo content id),
``Media.id``/``Part.id``/``Stream.id`` are integers, booleans are JSON booleans.

Ids: a Silo media file id is the Plex Media and Part id. Stream ids pack the
file id and the track: ``file_id * 1000 + offset``, with video at offset 0,
audio at 10 + audio ordinal and subtitles at 200 + Silo's combined subtitle
ordinal (externals first, then embedded in container order), so a stream id
the client sends back decodes without any lookup. The apps hold ids in 32-bit
Ints, so once that packing would pass 2^30 the id is folded into 31 bits by hash
and resolved through a lookup the gateway persists.
"""

import re
import time
from datetime import datetime
from typing import Optional
from urllib.parse import parse_qs, quote, urlsplit

ART_PREFIX = "/api/v2/artwork/"

PLEX_TYPE = {"movie": "movie", "series": "show", "season": "season", "episode": "episode"}
SILO_TYPE = {"movie": "movie", "show": "series", "season": "season", "episode": "episode"}
PLEX_TYPE_NUM = {"movie": 1, "show": 2, "season": 3, "episode": 4}

_VIDEO, _AUDIO, _SUB = 0, 10, 200


_KIND_OFF = {"video": _VIDEO, "audio": _AUDIO, "subtitle": _SUB}
_INT31 = 2**31 - 1
_FOLD_BASE = 2**30
# Folded ids (file ids too large for the packed form) and what they stand for.
# Filled while mapping; the gateway persists new entries (``pending_folds``) so a
# stream id stays resolvable after a restart.
folded: dict[int, tuple[str, str, int]] = {}
pending_folds: dict[int, tuple[str, str, int]] = {}


def stream_id(file_id, kind: str, ordinal: int) -> int:
    """A 31-bit stream id (the apps decode ids into 32-bit Ints)."""
    packed = int(file_id) * 1000 + _KIND_OFF[kind] + int(ordinal)
    if packed < _FOLD_BASE:
        return packed
    import hashlib
    h = hashlib.sha256(f"{file_id}:{kind}:{ordinal}".encode()).digest()
    n = _FOLD_BASE + int.from_bytes(h[:4], "big") % (_INT31 - _FOLD_BASE)
    ref = (str(file_id), kind, int(ordinal))
    while folded.get(n, ref) != ref:  # collision: probe the next free id
        n = _FOLD_BASE + (n - _FOLD_BASE + 1) % (_INT31 - _FOLD_BASE)
    if n not in folded:
        folded[n] = ref
        pending_folds[n] = ref
    return n


def decode_stream_id(sid) -> Optional[tuple[str, str, int]]:
    """(file_id, kind, ordinal) for a gateway stream id, or None. Folded ids are
    looked up in ``folded`` (the gateway loads persisted ones on a miss)."""
    try:
        n = int(sid)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    if n >= _FOLD_BASE:
        return folded.get(n)
    fid, rem = divmod(n, 1000)
    if rem >= _SUB:
        return str(fid), "subtitle", rem - _SUB
    if rem >= _AUDIO:
        return str(fid), "audio", rem - _AUDIO
    return str(fid), "video", rem


def art_path(url: Optional[str]) -> Optional[str]:
    """A Silo artwork URL as a gateway-relative path (``/art/...``). Silo signs these
    URLs, so they work without a token; the gateway proxies them."""
    if not url:
        return None
    if url.startswith(ART_PREFIX):
        return "/art/" + url[len(ART_PREFIX):]
    if url.startswith("/api/v2/"):
        return "/silo-api/" + url[len("/api/v2/"):]
    return url


# Signed Silo artwork URLs seen while mapping: (ratingKey, field) -> {width: (url, exp)}.
# The gateway serves stable /library/metadata/{rk}/{field}/{rev} paths from these
# and asks Silo again only for a bigger size or once a signature runs out.
art_seen: dict[tuple[str, str], dict[int, tuple[str, float]]] = {}
_W_RE = re.compile(r"/(w(\d+)|original)\.([0-9a-f]{6,})")


def art_width(url: str) -> int:
    m = _W_RE.search(url or "")
    if not m:
        return 0
    return 100000 if m.group(1) == "original" else int(m.group(2))


def art_ref(url: Optional[str], rating_key, field: str) -> Optional[str]:
    """A stable gateway path for one artwork slot of an item, remembering the
    signed Silo URL it currently stands for."""
    if not url:
        return None
    if not rating_key or not (url.startswith(ART_PREFIX)):
        return art_path(url)
    rk = str(rating_key)
    return f"/library/metadata/{quote(rk, safe='')}/{field}/{_remember(url, rk, field)}"


def person_ref(url: Optional[str], person_id) -> Optional[str]:
    """A stable path for a person's photo, or None without one. ``silo_people`` turns
    it into a full address in every answer. Photos on public hosts stay as they are."""
    if not url or url.startswith("https://"):
        return url or None
    if not person_id or not url.startswith(ART_PREFIX):
        return None
    return f"/people/{quote(str(person_id), safe='')}/{_remember(url, f'person:{person_id}', 'photo_url')}"


def _remember(url: str, rk: str, field: str) -> str:
    """Keep a signed artwork URL for its slot; returns the image's revision."""
    m = _W_RE.search(url)
    rev = m.group(3)[:12] if m else "0"
    try:
        exp = float(parse_qs(urlsplit(url).query).get("exp", ["0"])[0])
    except ValueError:
        exp = 0.0
    if len(art_seen) > 50000:
        art_seen.clear()
    art_seen.setdefault((rk, field), {})[art_width(url)] = (url, exp or time.time() + 3600)
    return rev


def epoch(ts: Optional[str]) -> Optional[int]:
    if not ts:
        return None
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _resolution(res: Optional[str]) -> Optional[str]:
    if not res:
        return None
    r = res.lower().rstrip("p")
    return {"2160": "4k", "4k": "4k", "1440": "1440", "1080": "1080", "720": "720",
            "576": "576", "480": "480"}.get(r, "sd")


# ISO 639-1 -> (ISO 639-2/B, English name). Plex sends the 3-letter code as
# languageCode and the 2-letter one as languageTag.
LANGS = {
    "en": ("eng", "English"), "nl": ("nld", "Dutch"), "de": ("deu", "German"),
    "fr": ("fra", "French"), "es": ("spa", "Spanish"), "it": ("ita", "Italian"),
    "pt": ("por", "Portuguese"), "sv": ("swe", "Swedish"), "da": ("dan", "Danish"),
    "no": ("nor", "Norwegian"), "nb": ("nob", "Norwegian Bokmal"), "nn": ("nno", "Norwegian Nynorsk"),
    "fi": ("fin", "Finnish"), "is": ("isl", "Icelandic"), "pl": ("pol", "Polish"),
    "cs": ("ces", "Czech"), "sk": ("slk", "Slovak"), "hu": ("hun", "Hungarian"),
    "ro": ("ron", "Romanian"), "bg": ("bul", "Bulgarian"), "el": ("ell", "Greek"),
    "tr": ("tur", "Turkish"), "ru": ("rus", "Russian"), "uk": ("ukr", "Ukrainian"),
    "hr": ("hrv", "Croatian"), "sr": ("srp", "Serbian"), "sl": ("slv", "Slovenian"),
    "et": ("est", "Estonian"), "lv": ("lav", "Latvian"), "lt": ("lit", "Lithuanian"),
    "ar": ("ara", "Arabic"), "he": ("heb", "Hebrew"), "fa": ("fas", "Persian"),
    "hi": ("hin", "Hindi"), "ta": ("tam", "Tamil"), "te": ("tel", "Telugu"),
    "th": ("tha", "Thai"), "vi": ("vie", "Vietnamese"), "id": ("ind", "Indonesian"),
    "ms": ("msa", "Malay"), "zh": ("zho", "Chinese"), "ja": ("jpn", "Japanese"),
    "ko": ("kor", "Korean"), "ca": ("cat", "Catalan"), "eu": ("eus", "Basque"),
    "gl": ("glg", "Galician"), "fil": ("fil", "Filipino"),
}
_LANG3 = {v[0]: k for k, v in LANGS.items()}
_LANG3.update({"dut": "nl", "ger": "de", "fre": "fr", "cze": "cs", "slo": "sk", "rum": "ro",
               "gre": "el", "chi": "zh", "ice": "is", "may": "ms", "per": "fa", "baq": "eu"})


def lang_fields(code: Optional[str]) -> dict:
    """Plex language fields for a BCP 47 / ISO code ("en", "en-US", "eng")."""
    if not code or code == "und":
        return {}
    primary = code.split("-")[0].lower()
    if len(primary) == 3 and primary in _LANG3:
        primary = _LANG3[primary]
    three, name = LANGS.get(primary, (primary, primary))
    return {"language": name, "languageCode": three, "languageTag": code}


def to_iso1(code: Optional[str]) -> Optional[str]:
    """Any language code (eng, en, en-US) as the ISO 639-1 Silo stores."""
    if not code:
        return None
    primary = code.split("-")[0].lower()
    return _LANG3.get(primary, primary)


def plex_lang(code: Optional[str]) -> Optional[str]:
    """A stored language preference in the form streams carry (dut or nl -> nld);
    anything that is no known code is kept as it is."""
    iso1 = to_iso1(code)
    return LANGS[iso1][0] if iso1 in LANGS else code


_SUB_CODEC = {"subrip": "srt", "webvtt": "vtt", "hdmv_pgs_subtitle": "pgs",
              "dvd_subtitle": "vobsub", "mov_text": "mov_text"}
TEXT_SUB_CODECS = {"srt", "subrip", "vtt", "webvtt", "ass", "ssa", "mov_text"}


def subtitle_ordering(version: dict) -> list[dict]:
    """A version's subtitle tracks in Silo's combined ordinal order (externals in
    catalog order, then embedded by stream index), each with its ``ordinal``."""
    tracks = version.get("subtitle_tracks") or []
    ext = [t for t in tracks if t.get("external")]
    emb = sorted((t for t in tracks if not t.get("external")), key=lambda t: t.get("index") or 0)
    return [dict(t, ordinal=i) for i, t in enumerate(ext + emb)]


def _audio_title(t: dict) -> str:
    parts = [lang_fields(t.get("language")).get("language") or "Unknown"]
    codec = (t.get("codec") or "").upper()
    layout = t.get("layout") or ""
    ch = t.get("channels")
    chs = {1: "Mono", 2: "Stereo", 6: "5.1", 8: "7.1"}.get(ch, layout or "")
    parts.append(f"({' '.join(x for x in (codec, chs) if x)})")
    return " ".join(parts)


def audio_index(version: dict, pick: Optional[int] = None) -> int:
    """The audio ordinal that plays: the viewer's pick, else Silo's choice for their
    profile, else the file's default."""
    audio = version.get("audio_tracks") or []
    eff = pick if pick is not None else version.get("effective_audio_track_index")
    if eff is None or not (0 <= eff < len(audio)):
        eff = next((i for i, t in enumerate(audio) if t.get("default")), 0)
    return eff


def in_file_order(version: dict) -> list[dict]:
    """Subtitle tracks as Plex lists them: those in the file first, then sidecar files."""
    return sorted(subtitle_ordering(version), key=lambda t: bool(t.get("external")))


def default_subtitle(version: dict, audio: int, prefs: Optional[dict]) -> int:
    """The subtitle ordinal Plex would select by itself for these profile preferences,
    or -2 for none. Plex picks the first track in the preferred language, ordinary ones
    before SDH and both before forced ("always"); with "foreign audio" it does so when
    the audio is in another language, and otherwise only shows a forced track."""
    mode = (prefs or {}).get("mode") or "auto"
    lang = to_iso1((prefs or {}).get("language"))
    if not lang or mode == "off":
        return -2
    tracks = [t for t in in_file_order(version) if to_iso1(t.get("language")) == lang]
    if mode == "default":
        tracks = [t for t in tracks if t.get("default")]
    elif mode != "always":
        spoken = version.get("audio_tracks") or []
        same = audio < len(spoken) and to_iso1(spoken[audio].get("language")) == lang
        if same or mode in ("forced", "forced_only"):
            tracks = [t for t in tracks if t.get("forced")]
    best = min(tracks, key=lambda t: (bool(t.get("forced")), bool(t.get("hearing_impaired"))), default=None)
    return best["ordinal"] if best else -2


def streams_for(version: dict, audio_pick: Optional[int] = None,
                subtitle_pick: Optional[int] = -2, prefs: Optional[dict] = None) -> list[dict]:
    """Plex Stream list for one Silo version.

    ``audio_pick``: audio ordinal the viewer chose (None = Silo's effective track).
    ``subtitle_pick``: combined ordinal, -1 = off, -2 = no choice: ``prefs`` (the
    profile's subtitle language and mode) decide, as Plex does.
    """
    fid = version.get("file_id")
    out = []
    for i, v in enumerate(version.get("video_tracks") or []):
        s = {
            "id": stream_id(fid, "video", i), "streamType": 1, "index": i,
            "codec": v.get("codec"), "width": v.get("width"), "height": v.get("height"),
            "bitDepth": v.get("bit_depth"), "profile": (v.get("profile") or "").lower() or None,
            "level": v.get("level"), "frameRate": _float(v.get("frame_rate")),
            "colorTrc": v.get("color_transfer"), "colorPrimaries": v.get("color_primaries"),
            "colorSpace": v.get("color_space"), "chromaSubsampling": _chroma(v.get("pixel_format")),
            "default": True, "selected": i == 0,
            "displayTitle": " ".join(x for x in (
                _resolution(version.get("resolution")) and f"{_resolution(version.get('resolution')).upper()}",
                (v.get("codec") or "").upper(), v.get("video_range_type")) if x),
        }
        if v.get("dv_profile") or v.get("dv_config_present"):
            s["DOVIPresent"] = True
            if v.get("dv_profile"):
                s["DOVIProfile"] = v.get("dv_profile")
        out.append({k: val for k, val in s.items() if val is not None})
    audio = version.get("audio_tracks") or []
    eff = audio_index(version, audio_pick)
    if subtitle_pick == -2:
        subtitle_pick = default_subtitle(version, eff, prefs)
    for i, t in enumerate(audio):
        s = {
            "id": stream_id(fid, "audio", i), "streamType": 2, "index": i,
            "codec": t.get("codec"), "channels": t.get("channels"),
            "audioChannelLayout": t.get("layout"), "bitrate": t.get("bitrate"),
            "samplingRate": t.get("sample_rate"), "title": t.get("title"),
            "default": bool(t.get("default")), "selected": i == eff,
            "displayTitle": _audio_title(t), "extendedDisplayTitle": _audio_title(t),
            **lang_fields(t.get("language")),
        }
        out.append({k: val for k, val in s.items() if val is not None})
    for t in in_file_order(version):
        codec = _SUB_CODEC.get(t.get("codec") or "", t.get("codec"))
        lang = lang_fields(t.get("language"))
        label = lang.get("language") or "Unknown"
        flags = [x for x, on in (("Forced", t.get("forced")), ("SDH", t.get("hearing_impaired"))) if on]
        s = {
            "id": stream_id(fid, "subtitle", t["ordinal"]), "streamType": 3,
            "codec": codec, "forced": bool(t.get("forced")), "default": bool(t.get("default")),
            "hearingImpaired": bool(t.get("hearing_impaired")),
            "selected": subtitle_pick == t["ordinal"],
            "displayTitle": f"{label} ({', '.join(flags + [(codec or '').upper()])})",
            "extendedDisplayTitle": f"{label} ({', '.join(flags + [(codec or '').upper()])})",
            **lang,
        }
        if t.get("external"):
            # Plex gives only sidecar files a key; the clients download those whole.
            s["key"] = f"/library/streams/{s['id']}"
            s["format"] = codec
        else:
            s["index"] = t.get("index")
        if t.get("title") and not t.get("external"):
            s["title"] = t["title"]
        out.append(s)
    return out


def _float(v):
    try:
        return round(float(v), 3)
    except (TypeError, ValueError):
        return None


def _chroma(pix: Optional[str]) -> Optional[str]:
    if not pix:
        return None
    for c in ("420", "422", "444"):
        if c in pix:
            return f"4:{c[1]}:{c[2]}"
    return None


def media_for(version: dict, audio_pick=None, subtitle_pick=-2, selected=False, prefs=None) -> dict:
    fid = version.get("file_id")
    vt = (version.get("video_tracks") or [{}])[0]
    at = version.get("audio_tracks") or []
    container = version.get("container")
    duration = int(float(version.get("duration") or 0) * 1000) or None
    part = {
        "id": int(fid), "key": f"/library/parts/{fid}/file.{container or 'mkv'}",
        "duration": duration, "container": container, "size": version.get("file_size"),
        "file": version.get("file_name"),
        "Stream": streams_for(version, audio_pick, subtitle_pick, prefs),
    }
    m = {
        "id": int(fid), "duration": duration, "bitrate": version.get("bitrate"),
        "width": vt.get("width"), "height": vt.get("height"),
        "aspectRatio": _aspect(vt.get("width"), vt.get("height")),
        "videoResolution": _resolution(version.get("resolution")),
        "videoCodec": version.get("codec_video") or vt.get("codec"),
        "videoProfile": (vt.get("profile") or "").lower() or None,
        "videoFrameRate": "24p" if str(vt.get("frame_rate", "")).startswith("23.9") else None,
        "audioCodec": version.get("codec_audio") or (at[0].get("codec") if at else None),
        "audioChannels": at[0].get("channels") if at else None,
        "container": container, "Part": [{k: v for k, v in part.items() if v is not None}],
    }
    if version.get("hdr"):
        m["videoDynamicRange"] = vt.get("video_range_type") or "HDR"
    if selected:
        m["selected"] = True
    return {k: v for k, v in m.items() if v is not None}


def _aspect(w, h):
    try:
        return round(w / h, 2)
    except (TypeError, ZeroDivisionError):
        return None


def guids(item: dict) -> list[dict]:
    out = []
    for key, scheme in (("imdb_id", "imdb"), ("tmdb_id", "tmdb"), ("tvdb_id", "tvdb")):
        if item.get(key):
            out.append({"id": f"{scheme}://{item[key]}"})
    return out


def metadata(item: dict, *, detail: bool = False, library_id: Optional[str] = None,
             season_key: Optional[str] = None, series: Optional[dict] = None,
             picks: Optional[dict] = None, prefs: Optional[dict] = None) -> dict:
    """One Silo catalog item (card or detail) as a Plex Metadata object.

    ``season_key``/``series`` fill an episode's parent fields when the caller
    knows them (episode listings carry no parent ids). ``picks`` is the viewer's
    remembered stream choice per file id: ``{file_id: (audio, subtitle)}``; ``prefs``
    their subtitle preferences, for files without a choice."""
    stype = item.get("type") or ("episode" if item.get("episode_number") is not None else "movie")
    ptype = PLEX_TYPE.get(stype, stype)
    cid = str(item.get("content_id"))
    us = item.get("user_state") or {}
    ud = item.get("user_data") or {}
    m: dict = {
        "ratingKey": cid,
        "key": f"/library/metadata/{quote(cid)}" + ("/children" if ptype in ("show", "season") else ""),
        "guid": f"silo://{ptype}/{cid}",
        "type": ptype,
        "title": item.get("title") or "",
        "summary": item.get("overview"),
        "tagline": item.get("tagline"),
        "year": item.get("year"),
        "contentRating": item.get("content_rating") or None,
        "studio": (item.get("studios") or [None])[0],
        "originallyAvailableAt": item.get("release_date") or item.get("air_date"),
        "addedAt": epoch(item.get("added_at")),
        "thumb": art_ref(item.get("poster_url"), cid, "poster_url"),
        "art": art_ref(item.get("backdrop_url"), cid, "backdrop_url"),
        "Guid": guids(item),
    }
    if library_id:
        m["librarySectionID"] = library_id
        m["librarySectionKey"] = f"/library/sections/{library_id}"
    runtime = item.get("runtime")
    versions = item.get("versions") or []
    if versions and versions[0].get("duration"):
        m["duration"] = int(float(versions[0]["duration"]) * 1000)
    elif runtime:
        m["duration"] = int(runtime) * 60000
    # Silo clears the resume point when an item completes, so a position on a played
    # item is a rewatch in progress; Plex sends both viewCount and viewOffset then.
    pos = item.get("position_seconds") or ud.get("position_seconds")
    if pos:
        m["viewOffset"] = int(float(pos) * 1000)
    played = bool(us.get("played") or ud.get("played"))
    if played:
        m["viewCount"] = 1
    if item.get("progress_updated_at"):
        m["lastViewedAt"] = epoch(item["progress_updated_at"])
    if item.get("rating_tmdb"):
        m["audienceRating"] = round(float(item["rating_tmdb"]), 1)
        m["audienceRatingImage"] = "themoviedb://image.rating"
    logo = art_ref(item.get("logo_url"), cid, "logo_url")
    images = [{"type": "coverPoster", "url": m["thumb"]}] if m["thumb"] else []
    if m["art"]:
        images.append({"type": "background", "url": m["art"]})
    if logo:
        images.append({"type": "clearLogo", "url": logo})
    if images:
        m["Image"] = images
    if item.get("genres"):
        m["Genre"] = [{"tag": g, "filter": f"genre={quote(g)}"} for g in item["genres"]]

    if ptype in ("show", "season"):
        watched = us.get("watched_count", ud.get("watched_count"))
        unplayed = us.get("unplayed_count", ud.get("unplayed_count"))
        if watched is not None or unplayed is not None:
            m["leafCount"] = (watched or 0) + (unplayed or 0)
            m["viewedLeafCount"] = watched or 0
        elif played and item.get("episode_count"):
            m["leafCount"] = m["viewedLeafCount"] = item["episode_count"]
        elif item.get("episode_count"):
            m["leafCount"] = item["episode_count"]
            m["viewedLeafCount"] = 0
    if ptype == "season":
        m["index"] = item.get("season_number")
        m["parentRatingKey"] = item.get("series_id") or (series or {}).get("content_id")
        m["parentTitle"] = item.get("series_title") or (series or {}).get("title")
        if series:
            sk = series.get("content_id")
            m["parentThumb"] = art_ref(series.get("poster_url"), sk, "poster_url")
            m["art"] = m["art"] or art_ref(series.get("backdrop_url"), sk, "backdrop_url")
        if m["parentRatingKey"]:
            m["parentKey"] = f"/library/metadata/{quote(str(m['parentRatingKey']))}"
    if ptype == "episode":
        m["index"] = item.get("episode_number")
        m["parentIndex"] = item.get("season_number")
        m["thumb"] = art_ref(item.get("still_url"), cid, "still_url") or m["thumb"]
        gp = item.get("series_id") or (series or {}).get("content_id")
        m["grandparentRatingKey"] = gp
        m["grandparentTitle"] = item.get("series_title") or (series or {}).get("title")
        m["grandparentThumb"] = (art_ref(item.get("series_poster_url"), gp, "poster_url")
                                 or art_ref((series or {}).get("poster_url"), gp, "poster_url"))
        m["grandparentArt"] = (art_ref(item.get("series_backdrop_url"), gp, "backdrop_url")
                               or art_ref((series or {}).get("backdrop_url"), gp, "backdrop_url"))
        m["parentThumb"] = (art_ref(item.get("season_poster_url"), season_key, "poster_url") if season_key
                            else art_ref(item.get("season_poster_url"), cid, "season_poster_url"))
        m["parentRatingKey"] = season_key
        m["parentTitle"] = f"Season {item.get('season_number')}" if item.get("season_number") is not None else None
        if gp:
            m["grandparentKey"] = f"/library/metadata/{quote(str(gp))}"
        if season_key:
            m["parentKey"] = f"/library/metadata/{quote(str(season_key))}"
        if m["art"] is None:
            m["art"] = m["grandparentArt"]

    if detail:
        crew = item.get("crew") or []
        m["Director"] = [_crew(c) for c in crew if c.get("job") == "Director"]
        m["Writer"] = [_crew(c) for c in crew
                       if c.get("job") in ("Writer", "Screenplay", "Story", "Novel")][:5]
        m["Role"] = [with_photo({"tag": c.get("name"), "role": c.get("character"),
                                 "id": _small_id(c.get("person_id")),
                                 "filter": f"actor={c.get('person_id')}"}, c, c.get("person_id"))
                     for c in (item.get("cast") or [])]
        m["Country"] = [{"tag": c} for c in (item.get("countries") or [])]
        if item.get("original_title") and item.get("original_title") != item.get("title"):
            m["originalTitle"] = item["original_title"]
    if versions and ptype in ("movie", "episode"):
        picks = picks or {}
        m["Media"] = []
        for i, v in enumerate(versions):
            a, s = picks.get(str(v.get("file_id")), (None, -2))
            m["Media"].append(media_for(v, a, s, selected=(i == 0), prefs=prefs))
    elif item.get("files") and ptype in ("movie", "episode"):
        # Episode listings carry a file summary without tracks.
        m["Media"] = [_media_from_file(f) for f in item["files"]]
    return {k: v for k, v in m.items() if v not in (None, [], "")}


def _media_from_file(f: dict) -> dict:
    fid = f.get("file_id")
    container = f.get("container")
    m = {
        "id": int(fid), "videoResolution": _resolution(f.get("resolution")),
        "videoCodec": f.get("codec_video"), "audioChannels": f.get("audio_channels"),
        "container": container,
        "Part": [{"id": int(fid), "key": f"/library/parts/{fid}/file.{container or 'mkv'}",
                  "container": container, "size": f.get("file_size")}],
    }
    return {k: v for k, v in m.items() if v is not None}


def with_photo(tag: dict, person: dict, person_id) -> dict:
    """``tag`` with the person's photo, or without a thumb when Silo has none."""
    thumb = person_ref(person.get("photo_url"), person_id)
    return dict(tag, thumb=thumb) if thumb else tag


def _crew(c: dict) -> dict:
    return with_photo({"tag": c["name"]}, c, c.get("person_id"))


def _small_id(v) -> int:
    """A stable 31-bit integer for an id too large for the clients' Int fields."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = abs(hash(str(v)))
    return n % 2_000_000_000 or 1


def container(metadata_list: list, **extra) -> dict:
    mc = {"size": len(metadata_list), "Metadata": metadata_list}
    mc.update(extra)
    return {"MediaContainer": mc}
