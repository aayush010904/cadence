"""Unit tests for cadence.core.lyrics."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from cadence.core.lyrics import (
    LRCLIB_API_URL,
    LyricsService,
    active_line_index,
    parse_lrc,
)
from cadence.core.models import LyricLine, Lyrics, Track


def _make_track(video_id: str = "vid_1") -> Track:
    return Track(
        video_id=video_id,
        title="Midnight City",
        artists=["M83"],
        album="Hurry Up, We're Dreaming",
        duration_sec=243,
    )


def test_lyrics_module_has_zero_gtk_imports() -> None:
    src = Path(__file__).resolve().parents[1] / "cadence" / "core" / "lyrics.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    forbidden = {"Gtk", "Adw", "Gdk", "Gsk", "Pango", "Graphene"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not any(f in alias.name for f in forbidden)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not any(f in mod for f in forbidden)
            for alias in node.names:
                assert alias.name not in forbidden


def test_parse_lrc_formats_multi_timestamps_and_ignores_metadata() -> None:
    raw = """
    [ar:M83]
    [ti:Midnight City]
    [length:04:03]
    not a timestamp line
    [01:65.00]Invalid seconds ignored
    [00:12.34]First line
    [00:25.125][01:10.5]Chorus line
    [00:45]Whole second line
    [00:50.00]
    """
    parsed = parse_lrc(raw)
    assert parsed == [
        LyricLine(12.34, "First line"),
        LyricLine(25.125, "Chorus line"),
        LyricLine(45.0, "Whole second line"),
        LyricLine(50.0, ""),
        LyricLine(70.5, "Chorus line"),
    ]
    assert parse_lrc("") == []
    assert parse_lrc("   \n  ") == []


def test_active_line_index() -> None:
    assert active_line_index([], 10.0) == -1

    lines = [
        LyricLine(5.0, "Line 0"),
        LyricLine(10.0, "Line 1"),
        LyricLine(10.0, "Line 2"),
        LyricLine(20.0, "Line 3"),
    ]
    assert active_line_index(lines, 0.0) == -1
    assert active_line_index(lines, 4.99) == -1
    assert active_line_index(lines, 5.0) == 0
    assert active_line_index(lines, 9.5) == 0
    assert active_line_index(lines, 10.0) == 2
    assert active_line_index(lines, 19.9) == 2
    assert active_line_index(lines, 20.0) == 3
    assert active_line_index(lines, 500.0) == 3


def test_privacy_invariant_zero_lrclib_calls_when_disabled() -> None:
    http_calls: list[tuple[str, dict[str, object] | None]] = []

    def forbidden_http_get(url: str, params=None, **_kwargs):
        http_calls.append((url, params))
        raise AssertionError("LRCLIB HTTP call must not happen when disabled")

    ytm_calls: list[str] = []

    class FakeYTM:
        def get_lyrics(self, video_id: str) -> Lyrics | None:
            ytm_calls.append(video_id)
            return Lyrics(plain_text="YTM plain lyrics", source="ytm")

    service = LyricsService(
        ytm_client=FakeYTM(),
        lrclib_enabled=False,
        http_get=forbidden_http_get,
    )
    track = _make_track()
    res1 = service.get_lyrics(track)
    res2 = service.get_lyrics(track)  # hits cache

    assert http_calls == []
    assert ytm_calls == ["vid_1"]
    assert res1 is not None and res1.plain_text == "YTM plain lyrics"
    assert res1.source == "ytm"
    assert res2 == res1


def test_lrclib_enabled_fetches_synced_and_falls_back_on_errors() -> None:
    http_calls: list[tuple[str, dict[str, object] | None]] = []
    next_response = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "syncedLyrics": "[00:05.00]Waiting in a car\n[00:10.50]Waiting for a ride",
            "plainLyrics": "Waiting in a car\nWaiting for a ride",
        },
    )

    def fake_get(url: str, params=None, **_kwargs):
        http_calls.append((url, params))
        if isinstance(next_response, Exception):
            raise next_response
        return next_response

    ytm_calls: list[str] = []

    class FakeYTM:
        def get_lyrics(self, video_id: str) -> Lyrics | None:
            ytm_calls.append(video_id)
            return Lyrics(plain_text=f"Fallback {video_id}", source="ytm")

    enabled = True
    service = LyricsService(
        ytm_client=FakeYTM(),
        lrclib_enabled=lambda: enabled,
        http_get=fake_get,
    )

    # 1. Valid LRCLIB synced response
    t1 = _make_track("v1")
    res = service.get_lyrics(t1)
    assert res is not None
    assert res.source == "lrclib"
    assert res.is_synced is True
    assert len(res.synced_lines) == 2
    assert http_calls[0][0] == LRCLIB_API_URL
    assert http_calls[0][1] == {
        "track_name": "Midnight City",
        "artist_name": "M83",
        "album_name": "Hurry Up, We're Dreaming",
        "duration": 243,
    }
    assert ytm_calls == []

    # 2. 404 falls back to YTM
    next_response = SimpleNamespace(status_code=404, json=lambda: {})
    res_404 = service.get_lyrics(_make_track("v2"))
    assert res_404 is not None and res_404.source == "ytm"
    assert ytm_calls == ["v2"]

    # 3. Malformed LRC without plainLyrics falls back to YTM
    next_response = SimpleNamespace(
        status_code=200,
        json=lambda: {"syncedLyrics": "completely malformed", "plainLyrics": ""},
    )
    res_bad = service.get_lyrics(_make_track("v3"))
    assert res_bad is not None and res_bad.source == "ytm"
    assert ytm_calls == ["v2", "v3"]

    # 4. Network error falls back to YTM
    next_response = RuntimeError("connection timeout")
    res_err = service.get_lyrics(_make_track("v4"))
    assert res_err is not None and res_err.source == "ytm"
    assert ytm_calls == ["v2", "v3", "v4"]


def test_lrclib_toggle_does_not_serve_stale_non_lrclib_cache() -> None:
    enabled = False
    http_calls = 0

    def fake_get(_url: str, params=None, **_kwargs):
        nonlocal http_calls
        http_calls += 1
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"syncedLyrics": "[00:01.00]Synced now"},
        )

    class FakeYTM:
        def get_lyrics(self, _video_id: str) -> Lyrics | None:
            return Lyrics(plain_text="YTM plain", source="ytm")

    service = LyricsService(
        ytm_client=FakeYTM(),
        lrclib_enabled=lambda: enabled,
        http_get=fake_get,
    )
    track = _make_track("toggle_vid")

    r_off = service.get_lyrics(track)
    assert r_off is not None and r_off.source == "ytm"
    assert http_calls == 0

    enabled = True
    r_on = service.get_lyrics(track)
    assert r_on is not None and r_on.source == "lrclib"
    assert r_on.is_synced is True
    assert http_calls == 1

    # Cache hit for enabled=True, then cleared via clear_cache()
    _ = service.get_lyrics(track)
    assert http_calls == 1
    service.clear_cache()
    _ = service.get_lyrics(track)
    assert http_calls == 2


def test_should_auto_scroll_respects_toggle_and_manual_pause() -> None:
    from cadence.ui.queue_lyrics_pane import lyric_distance_class, should_auto_scroll

    assert should_auto_scroll(True, 0.0, 100.0) is True
    assert should_auto_scroll(True, 105.0, 102.0) is False
    assert should_auto_scroll(True, 105.0, 105.0) is True
    assert should_auto_scroll(False, 0.0, 100.0) is False

    assert lyric_distance_class(3, -1) is None
    assert lyric_distance_class(3, 3) is None
    assert lyric_distance_class(2, 3) == "lyric-dist-1"
    assert lyric_distance_class(4, 3) == "lyric-dist-1"
    assert lyric_distance_class(1, 3) == "lyric-dist-2"
    assert lyric_distance_class(0, 3) == "lyric-dist-far"
    assert lyric_distance_class(7, 3) == "lyric-dist-far"


def test_lyrics_service_coalesces_concurrent_requests() -> None:
    import threading

    calls = 0
    started = threading.Event()
    release = threading.Event()

    class SlowYTM:
        def get_lyrics(self, video_id: str) -> Lyrics | None:
            nonlocal calls
            calls += 1
            started.set()
            release.wait(timeout=2.0)
            return Lyrics(plain_text=f"Lyrics for {video_id}", source="ytm")

    service = LyricsService(ytm_client=SlowYTM(), lrclib_enabled=False)
    track = _make_track("coalesce_vid")

    results: list[Lyrics | None] = []
    t1 = threading.Thread(target=lambda: results.append(service.get_lyrics(track)))
    t2 = threading.Thread(target=lambda: results.append(service.get_lyrics(track)))
    t1.start()
    assert started.wait(timeout=2.0)
    t2.start()
    release.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert calls == 1
    assert len(results) == 2
    assert all(r is not None and r.plain_text == "Lyrics for coalesce_vid" for r in results)
