"""Lyrics parsing, line synchronization, and opt-in LRCLIB service (zero GTK/Adw imports)."""

from __future__ import annotations

from bisect import bisect_right
import logging
import re
import threading
from typing import Any, Callable, Protocol

import requests

from cadence.core.models import LyricLine, Lyrics, Track

logger = logging.getLogger("cadence.lyrics")

LRCLIB_API_URL = "https://lrclib.net/api/get"

# Matches LRC timestamps like [01:23.45], [01:23.456], [01:23], or [01:23:45]
_TIMESTAMP_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
# Matches metadata tags such as [ar:Artist], [ti:Title], [offset:+500]
_METADATA_TAG_RE = re.compile(r"^\[[a-zA-Z]+:[^\]]*\]$")


def parse_lrc(raw_lrc: str) -> list[LyricLine]:
    """Parse LRC-formatted text into chronologically sorted LyricLine entries."""
    if not raw_lrc or not raw_lrc.strip():
        return []

    lines: list[LyricLine] = []
    for raw_line in raw_lrc.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if _METADATA_TAG_RE.match(stripped) and not _TIMESTAMP_RE.search(stripped):
            continue

        matches = list(_TIMESTAMP_RE.finditer(stripped))
        if not matches:
            continue

        # Ensure timestamps are leading tags (with optional whitespace between them),
        # ignoring arbitrary bracketed numbers in plain text.
        cursor = 0
        leading_matches: list[re.Match[str]] = []
        for match in matches:
            between = stripped[cursor : match.start()]
            if between.strip():
                break
            leading_matches.append(match)
            cursor = match.end()

        if not leading_matches:
            continue

        text = stripped[cursor:].strip()
        for match in leading_matches:
            minutes = int(match.group(1))
            seconds = int(match.group(2))
            if seconds >= 60:
                continue
            frac_raw = match.group(3)
            if frac_raw is None:
                frac = 0.0
            elif len(frac_raw) == 1:
                frac = int(frac_raw) / 10.0
            elif len(frac_raw) == 2:
                frac = int(frac_raw) / 100.0
            else:
                frac = int(frac_raw) / 1000.0

            time_sec = minutes * 60.0 + seconds + frac
            lines.append(LyricLine(time_sec=time_sec, text=text))

    lines.sort(key=lambda entry: entry.time_sec)
    return lines


def active_line_index(lines: list[LyricLine], position_sec: float) -> int:
    """Return index of the active lyric line for `position_sec`, or -1 before start/empty."""
    if not lines:
        return -1
    if position_sec < lines[0].time_sec:
        return -1

    times = [line.time_sec for line in lines]
    idx = bisect_right(times, position_sec) - 1
    return max(-1, idx)


class LyricsProtocol(Protocol):
    """Protocol for fallback YouTube Music lyrics lookup."""

    def get_lyrics(self, video_id: str) -> Lyrics | None: ...


def _default_http_get(
    url: str,
    params: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> requests.Response:
    return requests.get(
        url,
        params=params,
        headers={"User-Agent": "Cadence/0.1.0 (https://github.com/aayush010904/cadence)"},
        timeout=timeout,
    )


class LyricsService:
    """Fetches synced/plain lyrics with strict opt-in LRCLIB privacy control."""

    def __init__(
        self,
        ytm_client: LyricsProtocol | None = None,
        lrclib_enabled: bool | Callable[[], bool] = False,
        http_get: Callable[..., Any] | None = None,
    ) -> None:
        self._ytm_client = ytm_client
        self._lrclib_enabled = lrclib_enabled
        self._http_get = http_get or _default_http_get
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, bool], Lyrics] = {}
        self._in_flight: dict[tuple[str, bool], threading.Event] = {}
        self._in_flight_results: dict[tuple[str, bool], tuple[Lyrics | None, Exception | None]] = {}

    def _is_lrclib_enabled(self) -> bool:
        if callable(self._lrclib_enabled):
            return bool(self._lrclib_enabled())
        return bool(self._lrclib_enabled)

    def clear_cache(self) -> None:
        """Clear the in-memory session lyrics cache."""
        with self._lock:
            self._cache.clear()

    def _fetch_lrclib(self, track: Track) -> Lyrics | None:
        params: dict[str, Any] = {
            "track_name": track.title,
            "artist_name": track.artist_display,
        }
        if track.album:
            params["album_name"] = track.album
        if track.duration_sec > 0:
            params["duration"] = int(track.duration_sec)

        try:
            response = self._http_get(LRCLIB_API_URL, params=params, timeout=10.0)
        except Exception as exc:
            logger.debug("LRCLIB request failed for %s: %s", track.video_id, exc)
            return None

        status_code = getattr(response, "status_code", 200)
        if status_code != 200:
            logger.debug(
                "LRCLIB returned HTTP %s for %s; falling back to YTM",
                status_code,
                track.video_id,
            )
            return None

        try:
            payload = response.json()
        except Exception as exc:
            logger.debug("LRCLIB JSON decode failed for %s: %s", track.video_id, exc)
            return None

        if not isinstance(payload, dict):
            return None

        raw_synced = payload.get("syncedLyrics")
        raw_plain = payload.get("plainLyrics")
        plain_text = (
            raw_plain.strip()
            if isinstance(raw_plain, str) and raw_plain.strip()
            else None
        )

        if isinstance(raw_synced, str) and raw_synced.strip():
            synced_lines = parse_lrc(raw_synced)
            if synced_lines:
                return Lyrics(
                    synced_lines=synced_lines,
                    plain_text=plain_text,
                    source="lrclib",
                )
            # Malformed synced LRC without plain lyrics falls through to YTM.
            if plain_text is None:
                return None

        if plain_text is not None:
            return Lyrics(synced_lines=[], plain_text=plain_text, source="lrclib")

        return None

    def _fetch_ytm(self, video_id: str) -> Lyrics | None:
        if self._ytm_client is None:
            return None
        try:
            return self._ytm_client.get_lyrics(video_id)
        except Exception as exc:
            logger.debug("YTM lyrics lookup failed for %s: %s", video_id, exc)
            return None

    def get_lyrics(self, track: Track) -> Lyrics | None:
        """Retrieve lyrics for `track`, coalescing concurrent requests for the same track."""
        enabled = self._is_lrclib_enabled()
        cache_key = (track.video_id, enabled)

        while True:
            waiter: threading.Event | None = None
            with self._lock:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    return cached
                existing = self._in_flight.get(cache_key)
                if existing is not None:
                    waiter = existing
                else:
                    event = threading.Event()
                    self._in_flight[cache_key] = event

            if waiter is not None:
                waiter.wait(timeout=15.0)
                with self._lock:
                    cached = self._cache.get(cache_key)
                    if cached is not None:
                        return cached
                    res_tuple = self._in_flight_results.get(cache_key)
                if res_tuple is not None:
                    res, err = res_tuple
                    if err is not None:
                        raise err
                    return res
                continue

            result: Lyrics | None = None
            error: Exception | None = None
            try:
                if enabled:
                    result = self._fetch_lrclib(track)
                if result is None:
                    result = self._fetch_ytm(track.video_id)
            except Exception as exc:
                error = exc
            finally:
                with self._lock:
                    if result is not None and error is None:
                        self._cache[cache_key] = result
                    self._in_flight_results[cache_key] = (result, error)
                    ev = self._in_flight.pop(cache_key, None)
                if ev is not None:
                    ev.set()

            if error is not None:
                raise error
            return result
