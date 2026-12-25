"""Regression tests for CPU spin prevention, clean GLib loop drain, artwork LRU/async decode, and UI perf."""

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
gi.require_version("GLib", "2.0")
from gi.repository import GdkPixbuf, GLib

from cadence.core.models import Track
from cadence.core.storage import Storage
from cadence.core.workers import WorkerPool
from cadence.ui.artwork import ArtworkCache
from cadence.ui.theme import DEFAULT_PALETTE, ThemeManager
from cadence.ui.views.search import SearchView


def _write_png(path: Path, width: int, height: int, rgb: tuple[int, int, int] = (40, 120, 210)) -> Path:
    r, g, b = rgb
    buf = bytes([r, g, b] * (width * height))
    pb = GdkPixbuf.Pixbuf.new_from_data(
        buf, GdkPixbuf.Colorspace.RGB, False, 8, width, height, width * 3
    )
    pb.savev(str(path), "png", [], [])
    return path


def test_search_focus_entry_idle_is_one_shot_and_never_spins(monkeypatch: pytest.MonkeyPatch) -> None:
    """SearchView.focus_entry must return GLib.SOURCE_REMOVE (False) so g_application_run never hangs."""
    scheduled: list[tuple[int, Any]] = []
    removed: list[int] = []
    next_id = 100

    def fake_idle_add(fn: Any, *args: Any) -> int:
        nonlocal next_id
        next_id += 1
        scheduled.append((next_id, lambda: fn(*args)))
        return next_id

    def fake_source_remove(src_id: int) -> bool:
        removed.append(src_id)
        return True

    monkeypatch.setattr(GLib, "idle_add", fake_idle_add)
    monkeypatch.setattr(GLib, "source_remove", fake_source_remove)

    grab_calls = 0

    class _FakeEntry:
        def get_root(self) -> object:
            return object()

        def is_visible(self) -> bool:
            return True

        def grab_focus(self) -> bool:
            nonlocal grab_calls
            grab_calls += 1
            # Real Gtk.Widget.grab_focus returns True, which previously caused an infinite GLib idle loop!
            return True

    fake_view = SimpleNamespace(
        _focus_idle_id=None,
        _search_entry=_FakeEntry(),
    )

    # Deduplicates multiple focus_entry calls before idle runs
    SearchView.focus_entry(fake_view)  # type: ignore[arg-type]
    SearchView.focus_entry(fake_view)  # type: ignore[arg-type]
    assert len(scheduled) == 1
    assert fake_view._focus_idle_id == scheduled[0][0]

    # Running the scheduled callback grabs focus once and returns False (SOURCE_REMOVE)
    ret = scheduled[0][1]()
    assert ret is False
    assert grab_calls == 1
    assert fake_view._focus_idle_id is None

    # Unmap cancels a pending focus idle cleanly
    SearchView.focus_entry(fake_view)  # type: ignore[arg-type]
    pending_id = fake_view._focus_idle_id
    assert pending_id is not None
    SearchView._on_unmap(fake_view, None)  # type: ignore[arg-type]
    assert pending_id in removed
    assert fake_view._focus_idle_id is None


def test_artwork_cache_lru_reuse_crop_and_async_decode(tmp_path: Path) -> None:
    ArtworkCache.clear_memory_cache()

    sq_path = _write_png(tmp_path / "square.png", 600, 600, (180, 60, 90))
    wide_path = _write_png(tmp_path / "wide.png", 640, 360, (30, 150, 220))

    # First call decodes and caches; second call returns identical texture object from LRU
    tex1 = ArtworkCache.load_scaled_texture(sq_path, 42, scale_factor=2)
    tex2 = ArtworkCache.load_scaled_texture(sq_path, 42, scale_factor=2)
    assert tex1 is not None
    assert tex1 is tex2
    assert tex1.get_width() == 84
    assert tex1.get_height() == 84

    # Non-square 16:9 image center-crops cleanly to exact square target dimensions
    wide_tex = ArtworkCache.load_scaled_texture(wide_path, 42, scale_factor=2)
    assert wide_tex is not None
    assert wide_tex.get_width() == 84
    assert wide_tex.get_height() == 84

    # Blurred texture is also cached and shared across NowPlaying & QueueLyricsPane
    blur1 = ArtworkCache.load_blurred_texture(sq_path)
    blur2 = ArtworkCache.load_blurred_texture(sq_path)
    assert blur1 is not None
    assert blur1 is blur2

    # Async decode hits memory cache synchronously and decodes misses on worker pool
    pool = WorkerPool(max_workers=2, dispatcher=lambda fn: fn())
    try:
        cache = ArtworkCache(cache_dir=tmp_path / "art", worker_pool=pool)

        sync_hits: list[Any] = []
        cache.load_crisp_paintable_async(sq_path, 42, sync_hits.append, scale_factor=2)
        assert len(sync_hits) == 1
        assert sync_hits[0] is not None
        assert sync_hits[0].get_intrinsic_width() == 42

        done_ev = threading.Event()
        async_hits: list[Any] = []

        def _on_async(paintable: Any) -> None:
            async_hits.append(paintable)
            done_ev.set()

        # Uncached size (120) decodes on worker pool
        cache.load_crisp_paintable_async(sq_path, 120, _on_async, scale_factor=2)
        assert done_ev.wait(timeout=3.0)
        assert len(async_hits) == 1
        assert async_hits[0] is not None
        assert async_hits[0].get_intrinsic_width() == 120
    finally:
        pool.shutdown(wait=True)


def test_storage_get_downloaded_video_ids_batch_lookup(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        f1 = tmp_path / "t1.opus"
        f2 = tmp_path / "t2.opus"
        f1.write_bytes(b"audio-1")
        f2.write_bytes(b"audio-2")

        storage.save_downloaded_track(
            Track(video_id="v1", title="One", artists=["A"]),
            file_path=f1,
            codec="opus",
            bitrate=128,
            explicit=True,
        )
        storage.save_downloaded_track(
            Track(video_id="v2", title="Two", artists=["B"]),
            file_path=f2,
            codec="opus",
            bitrate=128,
            explicit=False,
        )

        ids = storage.get_downloaded_video_ids()
        assert ids == {"v1", "v2"}

        # Removing file from disk excludes it cleanly
        f2.unlink()
        assert storage.get_downloaded_video_ids() == {"v1"}
    finally:
        storage.close()


def test_theme_manager_skips_redundant_css_reloads() -> None:
    loaded: list[str] = []

    class _FakeProvider:
        def load_from_string(self, css: str) -> None:
            loaded.append(css)

    class _FakeSettings:
        def connect(self, *_args: Any) -> int:
            return 1

        def get_string(self, key: str) -> str:
            if key == "theme-mode":
                return "dark"
            if key == "ui-scale":
                return "100"
            if key == "ui-density":
                return "default"
            return ""

        def get_boolean(self, _key: str) -> bool:
            return True

    manager = ThemeManager(settings=_FakeSettings())  # type: ignore[arg-type]
    manager._provider = _FakeProvider()  # type: ignore[assignment]

    manager.apply_palette(DEFAULT_PALETTE)
    manager.apply_palette(DEFAULT_PALETTE)
    manager.apply_palette(DEFAULT_PALETTE)
    assert len(loaded) == 1

    manager.apply_palette(None)
    manager.apply_palette(None)
    assert len(loaded) == 2


def test_stream_resolver_pooled_fast_client_fallback_and_cache_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat
    from cadence.audio.player import _is_http_403_error
    from cadence.core import stream_resolver as sr_mod
    from cadence.core.auth import parse_raw_headers
    from cadence.core.models import AudioQuality

    created_instances: list[Any] = []

    class FakePooledYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = opts
            self.closed = False
            self.calls = 0
            created_instances.append(self)

        def close(self) -> None:
            self.closed = True

        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            self.calls += 1
            yt_args = (self.opts.get("extractor_args") or {}).get("youtube") or {}
            clients = yt_args.get("player_client") or []
            cachedir = self.opts.get("cachedir")
            if cachedir:
                sample = Path(str(cachedir)) / "youtube-nsig" / "player.json"
                sample.parent.mkdir(parents=True, exist_ok=True)
                sample.write_text("{}", encoding="utf-8")
            if "vid_needs_full" in url and clients == ["tv_downgraded"]:
                raise RuntimeError("Requested format is not available")
            return {
                "url": f"https://cdn.example/{url.split('=')[-1]}.opus",
                "acodec": "opus",
                "abr": 272,
                "http_headers": {"User-Agent": "YDL/2026", "Accept-Language": "en-US"},
            }

    monkeypatch.setattr(sr_mod, "_default_ydl_factory", FakePooledYDL)

    creds = parse_raw_headers("Cookie: SAPISID=pool_sapisid; SID=pool_sid")
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    try:
        resolver = sr_mod.StreamResolver(
            storage=storage,
            creds_provider=lambda: creds,
        )
        r1 = resolver.resolve("vid_fast_1", AudioQuality.BEST)
        r2 = resolver.resolve("vid_fast_2", AudioQuality.BEST)
        assert r1.bitrate == 272
        assert r2.bitrate == 272
        # Both fast tracks reused the exact same pooled YoutubeDL instance!
        assert len(created_instances) == 1
        assert created_instances[0].calls == 2

        # yt-dlp player JS cache dir and files are hardened to 0o700 / 0o600
        yt_cache = storage.cache_dir / "yt-dlp"
        assert stat.S_IMODE(yt_cache.stat().st_mode) == 0o700
        assert stat.S_IMODE((yt_cache / "youtube-nsig" / "player.json").stat().st_mode) == 0o600

        # Track where tv_downgraded fails transparently falls back to full client
        r3 = resolver.resolve("vid_needs_full", AudioQuality.BEST)
        assert r3.uri.endswith("vid_needs_full.opus")

        # clear_cache closes pooled YDL sessions
        resolver.clear_cache()
        assert all(inst.closed for inst in created_instances)
    finally:
        storage.close()

    # Transient CDN 410/416/connection drops are recognized as retryable stream errors
    assert _is_http_403_error("HTTP 410 Gone", None) is True
    assert _is_http_403_error("Server error", "status 416") is True
    assert _is_http_403_error("Connection terminated unexpectedly", None) is True


def test_player_warm_track_yields_to_active_buffering_and_applies_extra_headers(
    tmp_path: Path,
) -> None:
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    from cadence.audio.player import AudioPlayer, PlaybackState
    from cadence.core.queue import QueueManager
    from cadence.core.stream_resolver import ResolvedStream
    from tests.test_player_and_mpris import FakePlaybin

    storage = Storage(tmp_path / "data", tmp_path / "cache")
    pool = WorkerPool(max_workers=2, dispatcher=lambda fn: fn())
    playbin = FakePlaybin()
    resolve_calls: list[str] = []

    class FakeResolver:
        def get_cached(self, _vid: str, quality: Any = None) -> None:
            return None

        def resolve(self, vid: str, quality: Any = None, force_refresh: bool = False) -> ResolvedStream:
            resolve_calls.append(vid)
            return ResolvedStream(
                video_id=vid,
                uri=f"https://cdn.example/{vid}.opus",
                is_local=False,
                codec="opus",
                bitrate=256,
                http_headers={
                    "User-Agent": "TestUA/1.0",
                    "Accept": "*/*",
                    "Referer": "https://music.youtube.com/",
                },
            )

    player = AudioPlayer(
        queue=QueueManager(),
        resolver=FakeResolver(),  # type: ignore[arg-type]
        storage=storage,
        worker_pool=pool,
        playbin_factory=lambda: playbin,
    )
    try:
        # While actively buffering clicked track 'active_1', hover warm on 'other_2' is skipped
        with player._lock:
            player._state = PlaybackState.BUFFERING
            player._active_track = Track(video_id="active_1", title="Active", artists=["A"])
        player.warm_track(Track(video_id="other_2", title="Hover", artists=["B"]))
        time.sleep(0.05)
        assert "other_2" not in resolve_calls

        # Verify extra-headers Gst.Structure forwarding on source-setup
        with player._lock:
            player._state = PlaybackState.STOPPED
        player.play_track(Track(video_id="hdr_vid", title="Hdr", artists=["A"]))
        deadline = time.time() + 2.0
        while player.state != PlaybackState.PLAYING and time.time() < deadline:
            time.sleep(0.01)

        class FullSoupSource:
            def __init__(self) -> None:
                self.props: dict[str, Any] = {}

            def find_property(self, name: str) -> object:
                return object()

            def set_property(self, name: str, val: Any) -> None:
                self.props[name] = val

        src = FullSoupSource()
        playbin.emit_signal("source-setup", src)
        assert src.props["user-agent"] == "TestUA/1.0"
        assert isinstance(src.props["extra-headers"], Gst.Structure)
        assert src.props["extra-headers"].get_string("Referer") == "https://music.youtube.com/"
    finally:
        player.shutdown()
        pool.shutdown(wait=True)
        storage.close()
