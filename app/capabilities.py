"""Client capability discovery (`/capabilities`).

The app probes a Plex connection for this endpoint to learn which backend
features are available (sections, ratings, proxy, plugins) before building UI.
"""

import asyncio

from fastapi import APIRouter

from .config import (
    SECTION_SCHEMA_VERSION,
    SERVICE_VERSION,
    settings,
)
from .opensubtitles import opensubtitles_configured
from .overseerr import requests_backend, requests_configured
from .plex import plex_configured
from .plugins import all_plugins, probe_plugin
from .share import sharing_enabled

from .cast_subtitles import ffmpeg_path
from . import auth_provider, silo

router = APIRouter()


@router.get("/capabilities")
async def capabilities():
    # Advertise registered plugins so clients can gate plugin-specific UI on the
    # plugin being present + enabled + reachable (healthy).
    plugins = await all_plugins()

    async def status_for(p):
        if not p["enabled"]:
            return None
        return await probe_plugin(p["base_url"])

    statuses = await asyncio.gather(*[status_for(p) for p in plugins]) if plugins else []
    plugin_caps = [
        {"id": p["id"], "name": p["name"], "enabled": p["enabled"],
         "healthy": bool(st and st.get("healthy")),
         # From the cached manifest, so the client can build chips without a round-trip.
         "interface": p["manifest"].get("interface"),
         "chip": p["manifest"].get("chip")}
        for p, st in zip(plugins, statuses)
    ]
    return {
        "service": "poptonium",
        "version": SERVICE_VERSION,
        # Section-rendering contract version. Clients compare each section's
        # `min_app_version` against their own schema version and skip newer ones.
        "section_schema_version": SECTION_SCHEMA_VERSION,
        "features": ["sections", "ratings", "popular", "overseerr", "opensubtitles", "plugins", "subtitle_prefs", "share", "cast_screen"] + (["cast_subtitles", "cast_audio"] if ffmpeg_path() else []),
        "sections": True,
        "ratings": bool(settings.MDBLIST_API_KEY),
        # Per-series subtitle preference store (Plex has no per-show subtitle setting).
        "subtitle_prefs": True,
        # Public share links with social previews (POST /share, GET /s/<slug>); off
        # until the admin sets the server's public URL.
        "share": sharing_enabled(),
        # The Plex reverse-proxy (backend mode) is only usable if we can reach Plex.
        "plex_proxy": plex_configured(),
        # In-app requests work (the apps read this name whichever backend serves them).
        "overseerr_configured": requests_configured(),
        "requests_backend": requests_backend(),
        "plex_configured": plex_configured(),
        # Online subtitle search needs both OpenSubtitles creds and Plex (to upload).
        "opensubtitles_configured": opensubtitles_configured() and plex_configured(),
        "plugins": plugin_caps,
        "silo": await _silo_caps(),
        # Which sign-in the apps may offer: "plex", "silo" or "both".
        "auth_provider": auth_provider.current(),
    }


async def _silo_caps() -> dict:
    """What a Silo client needs to know about the gateway at /silo. Backend features
    that only exist for Plex are listed under `unsupported` so the apps can hide them."""
    if not silo.configured():
        return {"configured": False}
    info = await silo.server_info()
    return {
        "configured": True,
        "server_id": info.get("server_id"),
        "server_name": info.get("server_name"),
        "gateway_path": "/silo",
        "unsupported": ["cast_audio", "cast_subtitles", "opensubtitles", "poster_upload", "collections_edit",
                        "plex_home_users"],
    }
