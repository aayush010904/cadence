"""Plain-English error message formatting for Cadence UI."""

from __future__ import annotations

import logging

from cadence.core.ytm_client import AuthExpiredError, NetworkOfflineError

logger = logging.getLogger("cadence.ui.errors")

_CONTEXT_FALLBACKS: dict[str, str] = {
    "home": "Couldn't load your Home feed right now. Please try again.",
    "explore": "Couldn't load Explore right now. Please try again.",
    "search": "Couldn't complete the search right now. Please try again.",
    "library": "Couldn't load this library section right now. Please try again.",
    "detail": "Couldn't load this page right now. Please try again.",
    "lyrics": "Couldn't load lyrics right now.",
    "playback": "Couldn't play this track right now.",
    "download": "Couldn't download this track right now. Please try again.",
    "playlist": "Couldn't update the playlist right now. Please try again.",
    "like": "Couldn't update your Liked Songs right now.",
    "radio": "Couldn't start radio from this track right now.",
    "auth": "Couldn't connect your YouTube Music account. Make sure you're signed in through your browser and try again.",
    "token": "Couldn't save your ListenBrainz token right now.",
    "generic": "Something went wrong. Please try again.",
}


def friendly_error_message(exc: Exception, *, context: str = "generic") -> str:
    """Return a jargon-free, user-friendly error message for any exception."""
    if isinstance(exc, NetworkOfflineError):
        return "You're offline. Check your internet connection and try again."
    if isinstance(exc, AuthExpiredError):
        return "Your YouTube Music session expired. Sign in again to continue."
    if isinstance(exc, TimeoutError):
        return "The request took too long. Please try again."

    raw = str(exc).lower()
    if any(tok in raw for tok in ("sapisid", "cookie", "auth", "401", "403", "unauthorized")):
        if context == "auth":
            return (
                "No signed-in YouTube Music session was found in your browser yet. "
                "Open YouTube Music in your browser, sign in, and try again."
            )
        return "Your YouTube Music session expired. Sign in again to continue."
    if any(tok in raw for tok in ("connection", "timeout", "timed out", "dns", "network", "name or service")):
        return "You're offline or the connection was interrupted. Please try again."

    logger.debug("Translated error in context=%s (%s): %s", context, type(exc).__name__, exc)
    return _CONTEXT_FALLBACKS.get(context, _CONTEXT_FALLBACKS["generic"])
