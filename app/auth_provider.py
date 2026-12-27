"""Which sign-in the apps may use: Plex, Silo or both (``AUTH_PROVIDER``).

The admin picks it in the admin page (Integrations, Silo card). With ``silo``,
calls carrying a Plex token are refused; with ``plex``, calls carrying a Silo
gateway token (and Silo sign-in) are refused. Both answer 403
``{"error": "auth_provider_mismatch", "required": "<provider>"}`` so the apps
can ask the person to sign in with the right account. Open endpoints and the
admin page are never affected.
"""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import log, settings

PROVIDERS = ("plex", "silo", "both")


def stored() -> str:
    """The configured value, normalised (empty or unknown means both)."""
    v = (settings.AUTH_PROVIDER or "").strip().lower()
    return v if v in PROVIDERS else "both"


def current() -> str:
    """The provider in force. "silo" without a Silo server would lock everyone out,
    so it counts as "both" until SILO_URL is set (saving that pair is refused)."""
    v = stored()
    if v == "silo" and not settings.SILO_URL.strip():
        log.warning("AUTH_PROVIDER=silo but SILO_URL is empty: accepting Plex and Silo")
        return "both"
    return v


class Mismatch(Exception):
    def __init__(self, required: str):
        super().__init__(required)
        self.required = required


def require_plex_allowed() -> None:
    if current() == "silo":
        raise Mismatch("silo")


def require_silo_allowed() -> None:
    if current() == "plex":
        raise Mismatch("plex")


async def _mismatch(request: Request, exc: Mismatch) -> JSONResponse:
    return JSONResponse({"error": "auth_provider_mismatch", "required": exc.required}, status_code=403)


def install(app: FastAPI) -> None:
    app.add_exception_handler(Mismatch, _mismatch)


def validate(values: dict) -> str | None:
    """Why a config with these values can't be saved, or None."""
    v = (values.get("AUTH_PROVIDER") or "").strip().lower()
    if v and v not in PROVIDERS:
        return "Sign-in must be plex, silo or both"
    if v == "silo" and not (values.get("SILO_URL") or "").strip():
        return "Set the Silo URL before making Silo the only sign-in"
    return None
