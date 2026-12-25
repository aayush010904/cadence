"""Regression and feature tests for fast loading, high-res art, track reset, artist/album nav, and UI scaling."""

from __future__ import annotations

from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

import gi
import pytest

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "4.0")
from gi.repository import GdkPixbuf, Gst, Gtk

from cadence.audio.player import AudioPlayer, PlaybackState
from cadence.core.models import AudioQuality, Track
from cadence.core.queue import QueueManager
from cadence.core.storage import Storage
from cadence.core.stream_resolver import ResolvedStream, StreamResolver
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import YTMClient, upgrade_thumbnail_url
from cadence.ui.artwork import ArtworkCache
from cadence.ui.theme import UI_SCALE_LEVELS, ThemeManager, build_scale_css
from tests.test_player_and_mpris import FakeMessage, FakePlaybin
from tests.test_ytm_client import FakeYTMusic


def _parse_gtk_css(css: str) -> list[str]:
    provider = Gtk.CssProvider()
    errors: list[str] = []
    provider.connect(
        "parsing-error",
        lambda _prov, section, err: errors.append(
            f"line {section.get_start_location().lines + 1}: {err.message}"
        ),
    )
    provider.load_from_string(css)
    return errors


def test_stream_resolver_sync_cache_and_in_flight_coalescing(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        extract_calls = 0
        gate = threading.Event()

        class SlowYDL:
            def __init__(self, opts: dict[str, Any]) -> None:
                self.opts = opts

            def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
                nonlocal extract_calls
                extract_calls += 1
                gate.wait(timeout=2.0)
                return {
                    "url": "https://cdn.example/fast.opus",
                    "acodec": "opus",
                    "abr": 160,
                }

        resolver = StreamResolver(storage=storage, ydl_factory=SlowYDL)
        assert resolver.get_cached("fast_1", AudioQuality.BEST) is None

        results: list[ResolvedStream] = []

        def _worker() -> None:
            results.append(resolver.resolve("fast_1", AudioQuality.BEST))

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        time.sleep(0.05)
        gate.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)

        assert len(results) == 2
        assert extract_calls == 1
        assert results[0].uri == "https://cdn.example/fast.opus"

        # Synchronous millisecond lookup hits cache without touching ydl
        t0 = time.perf_counter()
        cached = resolver.get_cached("fast_1", AudioQuality.BEST)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert cached is not None
        assert cached.uri == "https://cdn.example/fast.opus"
        assert elapsed_ms < 50.0
    finally:
        storage.close()


def test_next_song_always_starts_from_zero_even_when_previous_song_was_midway(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    playbin = FakePlaybin()
    pool = WorkerPool(max_workers=2, dispatcher=lambda fn: fn())

    class InstantYDL:
        def __init__(self, _opts: dict[str, Any]) -> None:
            pass

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            vid = url.split("v=")[-1]
            return {"url": f"https://stream.example/{vid}.opus", "acodec": "opus", "abr": 160}

    resolver = StreamResolver(storage=storage, ydl_factory=InstantYDL)
    player = AudioPlayer(
        queue=QueueManager(),
        resolver=resolver,
        storage=storage,
        worker_pool=pool,
        playbin_factory=lambda: playbin,
    )
    try:
        positions: list[float] = []
        player.connect("position-updated", lambda _p, pos, _dur: positions.append(pos))

        t1 = Track(video_id="song_a", title="Song A", artists=["Artist"], duration_sec=200)
        t2 = Track(video_id="song_b", title="Song B", artists=["Artist"], duration_sec=220)
        player.play_queue([t1, t2], start_index=0)

        deadline = time.monotonic() + 2.0
        while player.state != PlaybackState.PLAYING and time.monotonic() < deadline:
            time.sleep(0.01)
        assert player.state == PlaybackState.PLAYING

        # Simulate Song A playing at 1:24 (84s)
        playbin.position_ns = int(84.0 * Gst.SECOND)
        player.poll_position()
        assert player.position == pytest.approx(84.0)

        # Advance to Song B -> must reset pipeline to NULL and start at 0.0 (never 84.0)
        positions.clear()
        playbin.seek_calls.clear()
        playbin.state_history.clear()
        player.next()

        deadline = time.monotonic() + 2.0
        while (
            playbin.get_property("uri") != "https://stream.example/song_b.opus"
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)

        assert playbin.get_property("uri") == "https://stream.example/song_b.opus"
        assert Gst.State.NULL in playbin.state_history
        assert positions and positions[0] == pytest.approx(0.0)
        assert positions[-1] == pytest.approx(0.0)
        # Must NOT have seeked Song B to Song A's 84s timestamp
        assert all(ns == 0 for ns in playbin.seek_calls)

        # Smart previous(): when > 3s into Song B, restarts Song B at 0.0; when <= 3s, goes back to Song A
        playbin.position_ns = int(15.0 * Gst.SECOND)
        player.previous()
        assert player.current_track is not None
        assert player.current_track.video_id == "song_b"
        assert playbin.position_ns == 0

        player.previous()
        deadline = time.monotonic() + 2.0
        while (
            playbin.get_property("uri") != "https://stream.example/song_a.opus"
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert player.current_track is not None
        assert player.current_track.video_id == "song_a"

        # play_index jumps cleanly and emits track-liked-changed sync
        liked_events: list[tuple[str, bool]] = []
        player.connect("track-liked-changed", lambda _p, vid, lk: liked_events.append((vid, lk)))
        player.notify_track_liked("song_a", True)
        assert liked_events == [("song_a", True)]

        player.play_index(1)
        assert player.queue.current_index == 1
        assert player.current_track is not None
        assert player.current_track.video_id == "song_b"
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_high_resolution_thumbnail_upgrade_and_artwork_fallback(tmp_path: Path) -> None:
    low_google = "https://lh3.googleusercontent.com/abcXYZ=w120-h120-l90-rj"
    hi_google = upgrade_thumbnail_url(low_google)
    assert hi_google == "https://lh3.googleusercontent.com/abcXYZ=w1080-h1080-l90-rj"

    banner = upgrade_thumbnail_url(low_google, width=1600, height=900)
    assert banner == "https://lh3.googleusercontent.com/abcXYZ=w1600-h900-l90-rj"

    yt_low = "https://i.ytimg.com/vi/abc123/hqdefault.jpg"
    assert upgrade_thumbnail_url(yt_low) == "https://i.ytimg.com/vi/abc123/sddefault.jpg"

    # Non-Google URLs remain unchanged
    assert upgrade_thumbnail_url("https://img.example.com/cover.jpg") == "https://img.example.com/cover.jpg"

    # ArtworkCache falls back smoothly if upgraded URL returns 404
    pool = WorkerPool(max_workers=1, dispatcher=lambda fn: fn())
    try:
        seen_urls: list[str] = []

        def fake_get(url: str, timeout: float = 15.0) -> Any:
            seen_urls.append(url)
            if "w1080-h1080" in url:
                return SimpleNamespace(status_code=404, content=b"", raise_for_status=lambda: None)
            return SimpleNamespace(
                status_code=200,
                content=b"\xff\xd8\xff\xe0valid-bytes",
                raise_for_status=lambda: None,
            )

        cache = ArtworkCache(tmp_path / "art", pool, http_get=fake_get)
        got: list[Path] = []
        cache.fetch(hi_google, got.append)
        pool.shutdown(wait=True)
        assert len(seen_urls) == 2
        assert "w544-h544" in seen_urls[1]
        assert len(got) == 1
        assert got[0].is_file()
    finally:
        pool.shutdown(wait=True)

    # HiDPI 2x scaled texture produces 2x pixel dimensions, while CrispArtPaintable reports logical size
    img_path = tmp_path / "hi.png"
    buf = bytes([120, 40, 200] * (512 * 512))
    pb = GdkPixbuf.Pixbuf.new_from_data(buf, GdkPixbuf.Colorspace.RGB, False, 8, 512, 512, 512 * 3)
    pb.savev(str(img_path), "png", [], [])
    tex = ArtworkCache.load_scaled_texture(img_path, 160, scale_factor=2)
    assert tex is not None
    assert tex.get_width() == 320
    assert tex.get_height() == 320

    crisp = ArtworkCache.load_crisp_paintable(img_path, 160, scale_factor=2)
    assert crisp is not None
    assert crisp.get_intrinsic_width() == 160
    assert crisp.get_intrinsic_height() == 160

    aspect_loaded = ArtworkCache.load_aspect_paintable(img_path, max_pixel_size=512, logical_size=220)
    assert aspect_loaded is not None
    aspect_paintable, aspect_ratio = aspect_loaded
    assert aspect_ratio == pytest.approx(1.0)
    assert aspect_paintable.get_intrinsic_width() == 220
    assert aspect_paintable.get_intrinsic_height() == 220


def test_ytm_client_preserves_artist_ids_album_playlist_id_and_related_artists() -> None:
    fake = FakeYTMusic()
    fake.responses["get_album"] = {
        "title": "After Hours",
        "artists": [{"name": "The Weeknd", "id": "UC_weeknd"}],
        "year": "2020",
        "audioPlaylistId": "OLAK5uy_afterhours",
        "duration": "56 minutes",
        "thumbnails": [
            {"url": "https://lh3.googleusercontent.com/ah=w226-h226-l90-rj", "width": 226, "height": 226}
        ],
        "tracks": [
            {
                "videoId": "bl_1",
                "title": "Blinding Lights",
                "artists": [{"name": "The Weeknd", "id": "UC_weeknd"}],
                "duration_seconds": 200,
            }
        ],
    }
    fake.responses["get_artist"] = {
        "name": "The Weeknd",
        "channelId": "UC_weeknd",
        "subscribers": "37.4M",
        "monthlyListeners": "112M monthly audience",
        "description": "Canadian singer-songwriter.",
        "thumbnails": [
            {"url": "https://lh3.googleusercontent.com/tw=w544-h306-l90-rj", "width": 544, "height": 306}
        ],
        "songs": {"results": [{"videoId": "bl_1", "title": "Blinding Lights", "artists": [{"name": "The Weeknd", "id": "UC_weeknd"}]}]},
        "albums": {"results": [{"browseId": "MPREb_ah", "title": "After Hours", "year": "2020"}]},
        "singles": {"results": [{"browseId": "MPREb_sg", "title": "Take My Breath", "year": "2021"}]},
        "related": {"results": [{"browseId": "UC_daft", "title": "Daft Punk", "subscribers": "10M"}]},
    }

    client = YTMClient(ytmusic_factory=lambda _auth=None: fake)
    alb = client.get_album("MPREb_ah")
    assert alb.artist_ids == ["UC_weeknd"]
    assert alb.audio_playlist_id == "OLAK5uy_afterhours"
    assert alb.thumbnail_url == "https://lh3.googleusercontent.com/ah=w1080-h1080-l90-rj"
    assert alb.tracks[0].artist_pairs == [("The Weeknd", "UC_weeknd")]
    assert Track.from_dict(alb.tracks[0].to_dict()).artist_ids == ["UC_weeknd"]

    art = client.get_artist("UC_weeknd")
    assert art.monthly_audience == "112M monthly audience"
    assert art.thumbnail_url == "https://lh3.googleusercontent.com/tw=w1080-h1080-l90-rj"
    assert [a.browse_id for a in art.studio_albums] == ["MPREb_ah"]
    assert [a.browse_id for a in art.singles] == ["MPREb_sg"]
    assert [a.channel_id for a in art.related_artists] == ["UC_daft"]


def test_ui_scale_and_density_css_valid_for_all_levels() -> None:
    for lvl in UI_SCALE_LEVELS:
        for density in ("default", "compact"):
            css = build_scale_css(lvl, density)
            assert _parse_gtk_css(css) == []

    # ThemeManager works safely without settings schema keys
    mgr = ThemeManager(settings=None)
    assert mgr.get_ui_scale() == 100
    assert mgr.get_ui_density() == "default"
    assert mgr.get_scale_factor() == pytest.approx(1.0)


def test_get_mood_feed_returns_curated_playlists_and_quick_picks() -> None:
    fake = FakeYTMusic()
    fake.get_mood_categories = lambda: {  # type: ignore[attr-defined]
        "Moods & moments": [
            {"title": "Focus", "params": "ggMPOg1uX1FO"},
            {"title": "Chill", "params": "ggMPOg1uX1J4"},
        ]
    }
    fake.get_mood_playlists = lambda params: [  # type: ignore[attr-defined]
        {"playlistId": f"PL_{params}", "title": "Deep Focus Mix", "author": "YouTube Music"}
    ]
    fake.responses["search"] = [
        {"resultType": "song", "videoId": "f1", "title": "Ambient Study", "artists": [{"name": "Lofi"}]}
    ]

    client = YTMClient(ytmusic_factory=lambda _auth=None: fake)
    shelves = client.get_mood_feed("Focus")
    assert len(shelves) == 2
    assert shelves[0].title == "Quick picks • Focus"
    assert shelves[0].items[0].video_id == "f1"
    assert shelves[1].title == "Focus Mixes & Playlists"
    assert shelves[1].items[0].playlist_id == "PL_ggMPOg1uX1FO"


def test_make_card_grid_and_append_media_card_non_stretched() -> None:
    """Card grids must wrap cards in non-expanding FlowBoxChildren without GTK4 errors."""
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    from cadence.ui.views.detail import append_media_card, make_card_grid

    flow = make_card_grid()
    assert flow.has_css_class("cadence-card-grid")
    assert flow.get_selection_mode() == Gtk.SelectionMode.NONE
    assert flow.get_activate_on_single_click() is False

    dummy_card = Gtk.Box()
    append_media_card(flow, dummy_card)
    child = flow.get_child_at_index(0)
    assert child is not None
    assert child.get_halign() == Gtk.Align.START
    assert child.get_hexpand() is False
    assert child.get_focusable() is False


