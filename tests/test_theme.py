"""Tests for cadence.ui.theme, cadence.ui.artwork, and data/style.css."""

from __future__ import annotations

import builtins
import hashlib
import os
from pathlib import Path
import stat
import sys
import threading
from types import SimpleNamespace

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GdkPixbuf, Gtk
import pytest

from cadence.core.workers import WorkerPool
from cadence.ui.artwork import ArtworkCache
from cadence.ui.theme import (
    DEFAULT_PALETTE,
    ThemeManager,
    ThemePalette,
    build_dynamic_css,
    contrast_ratio,
    extract_palette_from_file,
)


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.lstrip("#")
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def _write_synthetic_png(
    path: Path,
    rgb: tuple[int, int, int],
    width: int = 24,
    height: int = 24,
    accent_stripe: tuple[int, int, int] | None = None,
) -> Path:
    buf = bytearray()
    for y in range(height):
        for x in range(width):
            color = accent_stripe if (accent_stripe is not None and x < width // 2) else rgb
            buf.extend(color)
    pixbuf = GdkPixbuf.Pixbuf.new_from_data(
        bytes(buf),
        GdkPixbuf.Colorspace.RGB,
        False,
        8,
        width,
        height,
        width * 3,
    )
    pixbuf.savev(str(path), "png", [], [])
    return path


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


def test_contrast_ratio_wcag_reference_values() -> None:
    assert contrast_ratio((0, 0, 0), (255, 255, 255)) == pytest.approx(21.0, rel=1e-3)
    assert contrast_ratio((255, 255, 255), (0, 0, 0)) == pytest.approx(21.0, rel=1e-3)
    assert contrast_ratio((120, 45, 200), (120, 45, 200)) == pytest.approx(1.0, rel=1e-6)


@pytest.mark.parametrize(
    "name,rgb,stripe",
    [
        ("dark_navy", (12, 26, 74), (24, 52, 130)),
        ("bright_yellow", (250, 235, 30), None),
        ("bright_cyan", (60, 240, 230), None),
        ("muted_sage", (118, 138, 122), None),
        ("vivid_crimson", (215, 35, 65), None),
    ],
)
def test_extract_palette_pil_and_gdk_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    rgb: tuple[int, int, int],
    stripe: tuple[int, int, int] | None,
) -> None:
    img_path = _write_synthetic_png(tmp_path / f"{name}.png", rgb, accent_stripe=stripe)

    # 1. Default path (uses PIL if available, else GdkPixbuf)
    palette_default = extract_palette_from_file(img_path)
    assert palette_default.accent_hex.startswith("#")
    assert len(palette_default.accent_hex) == 7
    ratio_default = contrast_ratio(
        _hex_to_rgb(palette_default.accent_hex),
        _hex_to_rgb(palette_default.accent_fg_hex),
    )
    assert ratio_default >= 4.5

    # 2. Force GdkPixbuf fallback by blocking PIL import
    real_import = builtins.__import__

    def _no_pil_import(mod_name: str, *args: object, **kwargs: object):
        if mod_name == "PIL" or mod_name.startswith("PIL."):
            raise ImportError("Simulated missing Pillow")
        return real_import(mod_name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_pil_import)
    palette_gdk = extract_palette_from_file(img_path)
    ratio_gdk = contrast_ratio(
        _hex_to_rgb(palette_gdk.accent_hex),
        _hex_to_rgb(palette_gdk.accent_fg_hex),
    )
    assert ratio_gdk >= 4.5
    assert palette_gdk.accent_hex == palette_default.accent_hex
    assert palette_gdk.accent_fg_hex == palette_default.accent_fg_hex


def test_extract_palette_fallbacks_on_missing_corrupt_and_uniform(tmp_path: Path) -> None:
    # Missing file
    assert extract_palette_from_file(tmp_path / "does_not_exist.png") == DEFAULT_PALETTE

    # Unreadable / corrupt file
    bad_file = tmp_path / "corrupt.png"
    bad_file.write_bytes(b"not a png at all")
    assert extract_palette_from_file(bad_file) == DEFAULT_PALETTE

    # Uniform neutral gray / white / black
    for tag, neutral in [("gray", (128, 128, 128)), ("white", (255, 255, 255)), ("black", (0, 0, 0))]:
        uniform_path = _write_synthetic_png(tmp_path / f"uniform_{tag}.png", neutral)
        assert extract_palette_from_file(uniform_path) == DEFAULT_PALETTE


def test_build_dynamic_css_and_stylesheet_valid_gtk4_css() -> None:
    palette = ThemePalette(
        accent_hex="#e01b24",
        accent_fg_hex="#ffffff",
        tint_rgba_dark="rgba(224, 27, 36, 0.18)",
        tint_rgba_light="rgba(224, 27, 36, 0.12)",
    )

    css_dark = build_dynamic_css(palette, is_dark=True, is_oled=False)
    assert "--accent-bg-color: #e01b24;" in css_dark
    assert "--accent-fg-color: #ffffff;" in css_dark
    assert "--accent-color:" in css_dark
    assert ".cadence-ambient" in css_dark
    assert "rgba(224, 27, 36, 0.18)" in css_dark
    assert ".oled-mode" not in css_dark
    assert _parse_gtk_css(css_dark) == []

    css_oled = build_dynamic_css(palette, is_dark=True, is_oled=True)
    assert ".oled-mode" in css_oled
    assert "#000000" in css_oled
    assert _parse_gtk_css(css_oled) == []

    css_light = build_dynamic_css(palette, is_dark=False, is_oled=False)
    assert "rgba(224, 27, 36, 0.12)" in css_light
    assert _parse_gtk_css(css_light) == []

    # Verify data/style.css itself parses cleanly with zero errors
    style_path = Path(__file__).resolve().parent.parent / "data" / "style.css"
    style_css = style_path.read_text(encoding="utf-8")
    for expected_class in (
        ".cadence-player-bar",
        ".cadence-frosted-header",
        ".oled-mode",
        ".cadence-ambient",
        ".album-card",
        ".cover-art",
        ".hover-play-btn",
        ".lyric-line",
        ".lyric-line-active",
        ".lyric-line-dimmed",
        ".skeleton-box",
    ):
        assert expected_class in style_css
    assert _parse_gtk_css(style_css) == []


class _FakeWindow:
    def __init__(self) -> None:
        self.classes: set[str] = set()

    def add_css_class(self, name: str) -> None:
        self.classes.add(name)

    def remove_css_class(self, name: str) -> None:
        self.classes.discard(name)


class _FakeSettings:
    def __init__(self, theme_mode: str = "system", dynamic_accent: bool = True) -> None:
        self.theme_mode = theme_mode
        self.dynamic_accent = dynamic_accent
        self._callbacks: dict[str, list] = {}

    def connect(self, signal: str, cb) -> int:
        self._callbacks.setdefault(signal, []).append(cb)
        return len(self._callbacks[signal])

    def get_string(self, key: str) -> str:
        assert key == "theme-mode"
        return self.theme_mode

    def get_boolean(self, key: str) -> bool:
        assert key == "dynamic-accent"
        return self.dynamic_accent

    def set_mode(self, mode: str) -> None:
        self.theme_mode = mode
        for cb in self._callbacks.get("changed::theme-mode", []):
            cb(self, "theme-mode")


def test_theme_manager_oled_window_class_sync() -> None:
    settings = _FakeSettings(theme_mode="oled", dynamic_accent=True)
    manager = ThemeManager(settings=settings)  # type: ignore[arg-type]
    win = _FakeWindow()

    manager.attach_window(win)  # type: ignore[arg-type]
    assert "oled-mode" in win.classes

    settings.set_mode("dark")
    assert "oled-mode" not in win.classes

    settings.set_mode("oled")
    assert "oled-mode" in win.classes


def test_artwork_cache_load_texture(tmp_path: Path) -> None:
    sample_png = _write_synthetic_png(tmp_path / "sample.png", (30, 120, 210), width=544, height=544)
    assert ArtworkCache.load_texture(sample_png) is not None
    assert ArtworkCache.load_texture(tmp_path / "missing.png") is None

    scaled = ArtworkCache.load_scaled_texture(sample_png, 44)
    assert scaled is not None
    assert scaled.get_width() == 44
    assert scaled.get_height() == 44


@pytest.mark.skipif(
    (not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"))
    or Gdk.Display.get_default() is None,
    reason="Requires live Gdk.Display (DISPLAY/WAYLAND_DISPLAY)",
)
def test_theme_manager_live_display_provider() -> None:
    settings = _FakeSettings(theme_mode="dark", dynamic_accent=True)
    manager = ThemeManager(settings=settings)  # type: ignore[arg-type]
    manager.apply_palette(DEFAULT_PALETTE)
    assert manager._provider is not None


def test_theme_manager_preserves_system_accent_when_no_palette_or_disabled() -> None:
    loaded: list[str] = []

    class _FakeProvider:
        def load_from_string(self, css: str) -> None:
            loaded.append(css)

    settings = _FakeSettings(theme_mode="system", dynamic_accent=True)
    manager = ThemeManager(settings=settings)  # type: ignore[arg-type]
    manager._provider = _FakeProvider()  # type: ignore[assignment]

    manager.apply_palette(None)
    assert loaded[-1] == ""

    settings.dynamic_accent = False
    manager.apply_palette(DEFAULT_PALETTE)
    assert loaded[-1] == ""


def test_artwork_cache_permissions_and_coalescing(tmp_path: Path) -> None:
    old_umask = os.umask(0o022)
    pool = WorkerPool(max_workers=2, dispatcher=lambda fn: fn())
    try:
        cache_dir = tmp_path / "artwork"
        calls: list[str] = []
        gate = threading.Event()

        def fake_http_get(url: str, timeout: float = 15.0):
            calls.append(url)
            gate.wait(timeout=2.0)
            return SimpleNamespace(
                content=b"\xff\xd8\xff\xe0fake-jpeg-data",
                raise_for_status=lambda: None,
            )

        cache = ArtworkCache(cache_dir=cache_dir, worker_pool=pool, http_get=fake_http_get)
        dir_mode = stat.S_IMODE(cache_dir.stat().st_mode)
        assert dir_mode == 0o700

        assert cache.get_cached_path(None) is None
        test_url = "https://lh3.googleusercontent.com/cover-art-123"
        assert cache.get_cached_path(test_url) is None

        done = threading.Event()
        received: list[Path] = []
        cb_lock = threading.Lock()

        def on_ready(path: Path) -> None:
            with cb_lock:
                received.append(path)
                if len(received) == 2:
                    done.set()

        # Concurrent requests for the same URL should coalesce to 1 HTTP fetch
        cache.fetch(test_url, on_ready)
        cache.fetch(test_url, on_ready)
        gate.set()
        assert done.wait(timeout=3.0)

        expected_name = hashlib.sha256(test_url.encode("utf-8")).hexdigest() + ".jpg"
        expected_path = cache_dir / expected_name
        assert len(calls) == 1
        assert received == [expected_path, expected_path]
        assert expected_path.is_file()
        assert stat.S_IMODE(expected_path.stat().st_mode) == 0o600
        assert cache.get_cached_path(test_url) == expected_path

        # Subsequent fetch hits disk immediately without HTTP call
        sync_hits: list[Path] = []
        cache.fetch(test_url, sync_hits.append)
        assert sync_hits == [expected_path]
        assert len(calls) == 1
    finally:
        pool.shutdown(wait=True)
        os.umask(old_umask)


def test_artwork_cache_http_failure_leaves_no_temp_files(tmp_path: Path) -> None:
    pool = WorkerPool(max_workers=1, dispatcher=lambda fn: fn())
    try:
        cache_dir = tmp_path / "artwork"

        def failing_http_get(url: str, timeout: float = 15.0):
            raise RuntimeError("network error")

        cache = ArtworkCache(cache_dir=cache_dir, worker_pool=pool, http_get=failing_http_get)
        called: list[Path] = []
        cache.fetch("https://example.com/missing.jpg", called.append)
        pool.shutdown(wait=True)

        assert called == []
        assert list(cache_dir.iterdir()) == []
    finally:
        pool.shutdown(wait=True)
