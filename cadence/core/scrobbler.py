"""Opt-in ListenBrainz scrobbler with offline queue persistence (zero GTK/Adw imports)."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

import requests

from cadence.core.logging_utils import register_secret_for_redaction
from cadence.core.models import Track
from cadence.core.storage import Storage

logger = logging.getLogger("cadence.scrobbler")

LISTENBRAINZ_SUBMIT_URL = "https://api.listenbrainz.org/1/submit-listens"


def _default_http_post(
    url: str,
    json: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> requests.Response:
    return requests.post(url, json=json, headers=headers, timeout=timeout)


class ListenBrainzScrobbler:
    """Submits ListenBrainz playing-now & scrobbles only when explicitly enabled."""

    def __init__(
        self,
        storage: Storage,
        token_provider: Callable[[], str | None],
        enabled_provider: bool | Callable[[], bool] = False,
        http_post: Callable[..., Any] | None = None,
    ) -> None:
        self._storage = storage
        self._token_provider = token_provider
        self._enabled_provider = enabled_provider
        self._http_post = http_post or _default_http_post

    def _is_enabled(self) -> bool:
        if callable(self._enabled_provider):
            return bool(self._enabled_provider())
        return bool(self._enabled_provider)

    def _get_token(self) -> str | None:
        raw = self._token_provider()
        if not isinstance(raw, str):
            return None
        token = raw.strip()
        if not token:
            return None
        register_secret_for_redaction(token)
        return token

    def should_scrobble(self, duration_sec: int, elapsed_sec: float) -> bool:
        """Return True when playback meets ListenBrainz 50% or 4-minute threshold."""
        if duration_sec <= 0 or elapsed_sec <= 0:
            return False
        threshold = min(duration_sec * 0.5, 240.0)
        return elapsed_sec >= threshold

    @staticmethod
    def _build_track_metadata(
        title: str,
        artist: str,
        album: str | None,
        video_id: str,
        duration_sec: int = 0,
    ) -> dict[str, Any]:
        additional_info: dict[str, Any] = {
            "media_player": "Cadence",
            "origin_url": f"https://music.youtube.com/watch?v={video_id}",
        }
        if duration_sec > 0:
            additional_info["duration"] = int(duration_sec)

        metadata: dict[str, Any] = {
            "artist_name": artist,
            "track_name": title,
            "additional_info": additional_info,
        }
        if album:
            metadata["release_name"] = album
        return metadata

    def _post_listen(self, token: str, payload: dict[str, Any]) -> bool:
        headers = {
            "Authorization": f"Token {token}",
            "Content-Type": "application/json",
        }
        try:
            response = self._http_post(
                LISTENBRAINZ_SUBMIT_URL,
                json=payload,
                headers=headers,
                timeout=10.0,
            )
        except Exception as exc:
            logger.debug("ListenBrainz POST failed: %s", exc)
            return False

        status_code = getattr(response, "status_code", 200)
        if 200 <= status_code < 300:
            return True

        logger.debug("ListenBrainz API returned HTTP %s", status_code)
        return False

    def notify_playing_now(self, track: Track) -> bool:
        """Submit ephemeral playing_now notification if enabled and token is set."""
        if not self._is_enabled():
            return False
        token = self._get_token()
        if not token:
            return False

        payload = {
            "listen_type": "playing_now",
            "payload": [
                {
                    "track_metadata": self._build_track_metadata(
                        title=track.title,
                        artist=track.artist_display,
                        album=track.album,
                        video_id=track.video_id,
                        duration_sec=track.duration_sec,
                    )
                }
            ],
        }
        return self._post_listen(token, payload)

    def maybe_scrobble(
        self,
        track: Track,
        elapsed_sec: float,
        listened_at: int | None = None,
    ) -> bool:
        """Submit scrobble if enabled, token present, and threshold met; queue on failure."""
        if not self._is_enabled():
            return False
        token = self._get_token()
        if not token:
            return False
        if not self.should_scrobble(track.duration_sec, elapsed_sec):
            return False

        ts = int(time.time() if listened_at is None else listened_at)
        payload = {
            "listen_type": "single",
            "payload": [
                {
                    "listened_at": ts,
                    "track_metadata": self._build_track_metadata(
                        title=track.title,
                        artist=track.artist_display,
                        album=track.album,
                        video_id=track.video_id,
                        duration_sec=track.duration_sec,
                    ),
                }
            ],
        }

        if self._post_listen(token, payload):
            return True

        self._storage.enqueue_scrobble(
            video_id=track.video_id,
            title=track.title,
            artist=track.artist_display,
            album=track.album,
            listened_at=ts,
        )
        return False

    def flush_pending(self) -> int:
        """Attempt to submit queued offline scrobbles; returns count successfully sent."""
        if not self._is_enabled():
            return 0
        token = self._get_token()
        if not token:
            return 0

        pending = self._storage.list_pending_scrobbles(limit=50)
        sent_count = 0
        for item in pending:
            payload = {
                "listen_type": "single",
                "payload": [
                    {
                        "listened_at": int(item["listened_at"]),
                        "track_metadata": self._build_track_metadata(
                            title=item["title"],
                            artist=item["artist"],
                            album=item["album"],
                            video_id=item["video_id"],
                        ),
                    }
                ],
            }
            if self._post_listen(token, payload):
                self._storage.mark_scrobble_sent(int(item["id"]))
                sent_count += 1
            else:
                self._storage.mark_scrobble_failed(int(item["id"]))

        return sent_count
