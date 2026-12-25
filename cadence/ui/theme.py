"""Dynamic artwork palette extraction and GTK4/Libadwaita theme management."""

from __future__ import annotations

import colorsys
from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Any
import weakref

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, Gtk

logger = logging.getLogger(__name__)

# Standard GNOME Adwaita blue fallback accent
DEFAULT_ACCENT_RGB: tuple[int, int, int] = (28, 113, 216)  # #1c71d8 (WCAG >= 4.5 with #ffffff)
MIN_CONTRAST_RATIO = 4.5
_SAMPLE_SIZE = 48

UI_SCALE_LEVELS: tuple[int, ...] = (85, 100, 115, 125, 140)
UI_DENSITY_LEVELS: tuple[str, ...] = ("compact", "default")


@dataclass(slots=True)
class ThemePalette:
    """Extracted dynamic theme palette derived from track artwork."""

    accent_hex: str
    accent_fg_hex: str
    tint_rgba_dark: str
    tint_rgba_light: str


def _srgb_channel_to_linear(channel: int) -> float:
    s = max(0.0, min(1.0, channel / 255.0))
    if s <= 0.04045:
        return s / 12.92
    return ((s + 0.055) / 1.055) ** 2.4


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = rgb
    return (
        0.2126 * _srgb_channel_to_linear(r)
        + 0.7152 * _srgb_channel_to_linear(g)
        + 0.0722 * _srgb_channel_to_linear(b)
    )


def contrast_ratio(rgb1: tuple[int, int, int], rgb2: tuple[int, int, int]) -> float:
    """Compute WCAG 2.x contrast ratio between two 8-bit sRGB colors."""
    lum1 = _relative_luminance(rgb1)
    lum2 = _relative_luminance(rgb2)
    lighter = max(lum1, lum2)
    darker = min(lum1, lum2)
    return (lighter + 0.05) / (darker + 0.05)


def _rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        return DEFAULT_ACCENT_RGB
    return (
        int(cleaned[0:2], 16),
        int(cleaned[2:4], 16),
        int(cleaned[4:6], 16),
    )


def _palette_from_rgb(rgb: tuple[int, int, int]) -> ThemePalette:
    """Clamp luminance/saturation and guarantee >= 4.5:1 WCAG contrast with accent_fg."""
    r_f, g_f, b_f = (max(0, min(255, c)) / 255.0 for c in rgb)
    h, l, s = colorsys.rgb_to_hls(r_f, g_f, b_f)

    # Keep accent reasonably saturated and neither muddy-black nor blown-out white
    s = max(0.30, min(0.88, s))
    l = max(0.24, min(0.68, l))
    adj_r, adj_g, adj_b = colorsys.hls_to_rgb(h, l, s)
    accent_rgb = (round(adj_r * 255), round(adj_g * 255), round(adj_b * 255))

    white = (255, 255, 255)
    near_black = (18, 18, 22)

    c_white = contrast_ratio(accent_rgb, white)
    c_black = contrast_ratio(accent_rgb, near_black)

    # Prefer white foreground when both pass or white is close to passing
    if c_white >= MIN_CONTRAST_RATIO:
        fg_rgb = white
    elif c_black >= MIN_CONTRAST_RATIO:
        fg_rgb = near_black
    else:
        # Adjust lightness away from the higher-contrast foreground until >= 4.5:1
        fg_rgb = white if c_white >= c_black else near_black
        step = -0.02 if fg_rgb == white else 0.02
        cur_l = l
        for _ in range(40):
            cur_l = max(0.05, min(0.95, cur_l + step))
            cand = colorsys.hls_to_rgb(h, cur_l, s)
            cand_rgb = (round(cand[0] * 255), round(cand[1] * 255), round(cand[2] * 255))
            if contrast_ratio(cand_rgb, fg_rgb) >= MIN_CONTRAST_RATIO:
                accent_rgb = cand_rgb
                break

    # Final safety guard
    if contrast_ratio(accent_rgb, fg_rgb) < MIN_CONTRAST_RATIO:
        fg_rgb = (0, 0, 0) if contrast_ratio(accent_rgb, (0, 0, 0)) >= contrast_ratio(accent_rgb, white) else white

    ar, ag, ab = accent_rgb
    return ThemePalette(
        accent_hex=_rgb_to_hex(accent_rgb),
        accent_fg_hex=_rgb_to_hex(fg_rgb),
        tint_rgba_dark=f"rgba({ar}, {ag}, {ab}, 0.18)",
        tint_rgba_light=f"rgba({ar}, {ag}, {ab}, 0.12)",
    )


DEFAULT_PALETTE = _palette_from_rgb(DEFAULT_ACCENT_RGB)


def _sample_pixels_pil(image_path: Path) -> list[tuple[int, int, int]]:
    from PIL import Image  # type: ignore[import-not-found]

    with Image.open(image_path) as img:
        rgba = img.convert("RGBA")
        rgba.thumbnail((_SAMPLE_SIZE, _SAMPLE_SIZE))
        raw_pixels = (
            rgba.get_flattened_data()
            if hasattr(rgba, "get_flattened_data")
            else rgba.getdata()
        )
        pixels: list[tuple[int, int, int]] = []
        for r, g, b, a in raw_pixels:
            if a >= 128:
                pixels.append((int(r), int(g), int(b)))
        return pixels


def _sample_pixels_gdk(image_path: Path) -> list[tuple[int, int, int]]:
    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
        str(image_path), _SAMPLE_SIZE, _SAMPLE_SIZE, True
    )
    if pixbuf is None:
        return []

    width = pixbuf.get_width()
    height = pixbuf.get_height()
    n_channels = pixbuf.get_n_channels()
    rowstride = pixbuf.get_rowstride()
    has_alpha = pixbuf.get_has_alpha()
    data = pixbuf.get_pixels()

    pixels: list[tuple[int, int, int]] = []
    for y in range(height):
        row_start = y * rowstride
        for x in range(width):
            idx = row_start + x * n_channels
            if idx + 2 >= len(data):
                break
            if has_alpha and n_channels >= 4 and data[idx + 3] < 128:
                continue
            pixels.append((data[idx], data[idx + 1], data[idx + 2]))
    return pixels


def _pick_vibrant_color(pixels: list[tuple[int, int, int]]) -> tuple[int, int, int] | None:
    """Quantize sampled pixels into 4-bit buckets and select the best vibrant color."""
    if not pixels:
        return None

    bins: dict[tuple[int, int, int], list[tuple[int, int, int]]] = {}
    for r, g, b in pixels:
        # Ignore near-achromatic pixels (black, white, neutral gray)
        if max(r, g, b) - min(r, g, b) < 12:
            continue
        _, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
        if l < 0.06 or l > 0.94 or s < 0.08:
            continue
        key = (r >> 4, g >> 4, b >> 4)
        bins.setdefault(key, []).append((r, g, b))

    if not bins:
        return None

    best_score = -1.0
    best_rgb: tuple[int, int, int] | None = None
    for bucket in bins.values():
        count = len(bucket)
        avg_r = sum(p[0] for p in bucket) / count
        avg_g = sum(p[1] for p in bucket) / count
        avg_b = sum(p[2] for p in bucket) / count
        _, l, s = colorsys.rgb_to_hls(avg_r / 255.0, avg_g / 255.0, avg_b / 255.0)
        # Favor frequent + saturated mid-tone buckets
        mid_weight = 1.0 - abs(l - 0.5) * 0.6
        score = count * (0.35 + 0.65 * s) * mid_weight
        if score > best_score:
            best_score = score
            best_rgb = (round(avg_r), round(avg_g), round(avg_b))

    return best_rgb


def extract_palette_from_file(image_path: Path) -> ThemePalette:
    """Extract a WCAG-compliant dynamic ThemePalette from an image file.

    Uses Pillow when available and falls back to GdkPixbuf when Pillow is absent.
    Returns DEFAULT_PALETTE if the file is missing, unreadable, or uniform neutral.
    """
    path = Path(image_path)
    if not path.is_file():
        return DEFAULT_PALETTE

    pixels: list[tuple[int, int, int]] = []
    try:
        pixels = _sample_pixels_pil(path)
    except ImportError:
        try:
            pixels = _sample_pixels_gdk(path)
        except Exception as exc:
            logger.debug("GdkPixbuf palette extraction failed for %s: %s", path, exc)
            return DEFAULT_PALETTE
    except Exception as exc:
        logger.debug("PIL palette extraction failed for %s: %s", path, exc)
        try:
            pixels = _sample_pixels_gdk(path)
        except Exception:
            return DEFAULT_PALETTE

    vibrant = _pick_vibrant_color(pixels)
    if vibrant is None:
        return DEFAULT_PALETTE

    return _palette_from_rgb(vibrant)


def _readable_accent_fg(accent_hex: str, is_dark: bool) -> str:
    """Adjust accent color for text/icon legibility on dark or light surfaces."""
    r, g, b = _hex_to_rgb(accent_hex)
    h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    bg_rgb = (18, 18, 22) if is_dark else (250, 250, 250)
    if contrast_ratio((r, g, b), bg_rgb) >= MIN_CONTRAST_RATIO:
        return accent_hex

    step = 0.03 if is_dark else -0.03
    cur_l = l
    for _ in range(30):
        cur_l = max(0.10, min(0.90, cur_l + step))
        nr, ng, nb = colorsys.hls_to_rgb(h, cur_l, s)
        cand = (round(nr * 255), round(ng * 255), round(nb * 255))
        if contrast_ratio(cand, bg_rgb) >= MIN_CONTRAST_RATIO:
            return _rgb_to_hex(cand)
    return accent_hex


def build_dynamic_css(palette: ThemePalette, is_dark: bool, is_oled: bool) -> str:
    """Build GTK4 CSS overriding Libadwaita accent and ambient tint variables."""
    tint = palette.tint_rgba_dark if is_dark else palette.tint_rgba_light
    accent_text_hex = _readable_accent_fg(palette.accent_hex, is_dark=is_dark)

    lines = [
        ":root {",
        f"  --accent-bg-color: {palette.accent_hex};",
        f"  --accent-color: {accent_text_hex};",
        f"  --accent-fg-color: {palette.accent_fg_hex};",
        f"  --cadence-ambient-tint: {tint};",
        "}",
        "",
        ".cadence-ambient {",
        f"  background-color: {tint};",
        "}",
    ]

    if is_oled:
        lines.extend(
            [
                "",
                ".oled-mode {",
                "  --window-bg-color: #000000;",
                "  --view-bg-color: #000000;",
                "  --headerbar-bg-color: rgba(10, 10, 14, 0.88);",
                "  --sidebar-bg-color: #09090c;",
                "  --card-bg-color: #0f0f12;",
                "  --popover-bg-color: #121216;",
                "  background-color: #000000;",
                "}",
            ]
        )

    return "\n".join(lines) + "\n"


def build_scale_css(scale_pct: int, density: str = "default") -> str:
    """Build valid GTK4 CSS for live in-app UI scaling and layout density."""
    pct = scale_pct if scale_pct in UI_SCALE_LEVELS else 100
    factor = pct / 100.0
    base_pt = round(10.5 * factor, 2)
    title1_pt = round(20.0 * factor, 2)
    title2_pt = round(15.0 * factor, 2)
    title3_pt = round(13.0 * factor, 2)
    caption_pt = round(9.0 * factor, 2)
    hero_title_pt = round(30.0 * factor, 2)
    lyric_pt = round(13.5 * factor, 2)
    lyric_np_pt = round(21.0 * factor, 2)

    lines: list[str] = []
    if pct != 100:
        lines.extend(
            [
                ".cadence-window {",
                f"  font-size: {base_pt}pt;",
                "}",
                ".cadence-window .title-1 {",
                f"  font-size: {title1_pt}pt;",
                "}",
                ".cadence-window .title-2 {",
                f"  font-size: {title2_pt}pt;",
                "}",
                ".cadence-window .title-3 {",
                f"  font-size: {title3_pt}pt;",
                "}",
                ".cadence-window .caption {",
                f"  font-size: {caption_pt}pt;",
                "}",
                ".cadence-window .cadence-artist-hero-title {",
                f"  font-size: {hero_title_pt}pt;",
                "}",
                ".cadence-window .lyric-line {",
                f"  font-size: {lyric_pt}pt;",
                "}",
                ".cadence-window .cadence-pane-embedded .lyric-line {",
                f"  font-size: {lyric_np_pt}pt;",
                "}",
            ]
        )

    if density == "compact":
        lines.extend(
            [
                ".cadence-density-compact .cadence-track-list > row {",
                "  padding: 2px 4px;",
                "  margin-bottom: 1px;",
                "}",
                ".cadence-density-compact .cadence-player-bar {",
                "  padding: 5px 12px;",
                "  min-height: 52px;",
                "}",
                ".cadence-density-compact .album-card {",
                "  padding: 5px;",
                "}",
            ]
        )

    return ("\n".join(lines) + "\n") if lines else ""


def _build_oled_only_css() -> str:
    return (
        ":root {\n"
        "  --cadence-ambient-tint: color-mix(in srgb, var(--accent-bg-color) 14%, transparent);\n"
        "}\n"
        ".oled-mode {\n"
        "  --window-bg-color: #000000;\n"
        "  --view-bg-color: #000000;\n"
        "  --headerbar-bg-color: rgba(10, 10, 14, 0.88);\n"
        "  --sidebar-bg-color: #09090c;\n"
        "  --card-bg-color: #0f0f12;\n"
        "  --popover-bg-color: #121216;\n"
        "  background-color: #000000;\n"
        "}\n"
    )


class ThemeManager:
    """Coordinates Adw.StyleManager color schemes, OLED mode, and dynamic accent CSS."""

    def __init__(self, settings: Gio.Settings | None = None) -> None:
        self._settings = settings
        self._current_palette: ThemePalette | None = None
        self._windows: list[weakref.ref[Gtk.Window]] = []
        self._provider: Gtk.CssProvider | None = None
        self._scale_provider: Gtk.CssProvider | None = None
        self._style_manager: Adw.StyleManager | None = None
        self._scale_listeners: list[Any] = []
        self._last_dynamic_css_state: tuple[int, str] | None = None
        self._last_scale_css_state: tuple[int, str] | None = None

        display = Gdk.Display.get_default()
        if display is not None:
            self._style_manager = Adw.StyleManager.get_for_display(display)
            self._provider = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_display(
                display,
                self._provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 10,
            )
            self._scale_provider = Gtk.CssProvider()
            Gtk.StyleContext.add_provider_for_display(
                display,
                self._scale_provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 20,
            )

        if self._settings is not None:
            self._settings.connect("changed::theme-mode", lambda *_: self.apply_mode())
            self._settings.connect(
                "changed::dynamic-accent",
                lambda *_: self.apply_palette(self._current_palette),
            )
            if self._has_setting_key("ui-scale"):
                self._settings.connect("changed::ui-scale", lambda *_: self.apply_scale())
            if self._has_setting_key("ui-density"):
                self._settings.connect("changed::ui-density", lambda *_: self.apply_scale())

        self.apply_mode()
        self.apply_scale()

    def _has_setting_key(self, key: str) -> bool:
        if self._settings is None:
            return False
        if not hasattr(self._settings, "get_property"):
            return False
        try:
            schema = self._settings.get_property("settings-schema")
            return schema is not None and bool(schema.has_key(key))
        except Exception:
            return False

    def get_ui_scale(self) -> int:
        """Return configured UI scale percentage (85..140, default 100)."""
        if self._settings is None or not self._has_setting_key("ui-scale"):
            return 100
        try:
            raw = int(str(self._settings.get_string("ui-scale")))
            return raw if raw in UI_SCALE_LEVELS else 100
        except Exception:
            return 100

    def get_scale_factor(self) -> float:
        """Return float multiplier corresponding to the active UI scale (0.85..1.40)."""
        return self.get_ui_scale() / 100.0

    def set_ui_scale(self, pct: int) -> None:
        """Persist a new UI scale percentage to GSettings if supported."""
        if pct not in UI_SCALE_LEVELS:
            pct = min(UI_SCALE_LEVELS, key=lambda x: abs(x - pct))
        if self._settings is not None and self._has_setting_key("ui-scale"):
            self._settings.set_string("ui-scale", str(pct))
        else:
            self.apply_scale()

    def step_ui_scale(self, delta: int) -> int:
        """Step UI scale up (+1) or down (-1) through UI_SCALE_LEVELS."""
        cur = self.get_ui_scale()
        idx = UI_SCALE_LEVELS.index(cur) if cur in UI_SCALE_LEVELS else 1
        nxt = UI_SCALE_LEVELS[max(0, min(len(UI_SCALE_LEVELS) - 1, idx + delta))]
        self.set_ui_scale(nxt)
        return nxt

    def get_ui_density(self) -> str:
        """Return configured layout density ('compact' or 'default')."""
        if self._settings is None or not self._has_setting_key("ui-density"):
            return "default"
        try:
            val = self._settings.get_string("ui-density")
            return val if val in UI_DENSITY_LEVELS else "default"
        except Exception:
            return "default"

    def add_scale_listener(self, callback: Any) -> None:
        """Register callback(scale_factor: float, density: str) invoked when scaling changes."""
        if callback not in self._scale_listeners:
            self._scale_listeners.append(callback)

    def apply_scale(self) -> None:
        """Apply UI scaling CSS and density classes to all attached windows."""
        pct = self.get_ui_scale()
        density = self.get_ui_density()
        if self._scale_provider is not None:
            scale_css = build_scale_css(pct, density)
            scale_state = (id(self._scale_provider), scale_css)
            if scale_state != self._last_scale_css_state:
                self._scale_provider.load_from_string(scale_css)
                self._last_scale_css_state = scale_state

        alive: list[weakref.ref[Gtk.Window]] = []
        for ref in self._windows:
            win = ref()
            if win is None:
                continue
            alive.append(ref)
            self._sync_window_scale_classes(win, pct, density)
        self._windows = alive

        factor = pct / 100.0
        for cb in list(self._scale_listeners):
            try:
                cb(factor, density)
            except Exception as exc:
                logger.debug("Scale listener failed: %s", exc)

    @staticmethod
    def _sync_window_scale_classes(window: Gtk.Window, pct: int, density: str) -> None:
        window.add_css_class("cadence-window")
        for lvl in UI_SCALE_LEVELS:
            cls = f"cadence-scale-{lvl}"
            if lvl == pct:
                window.add_css_class(cls)
            else:
                window.remove_css_class(cls)
        if density == "compact":
            window.add_css_class("cadence-density-compact")
        else:
            window.remove_css_class("cadence-density-compact")

    def _get_theme_mode(self) -> str:
        if self._settings is None:
            return "system"
        try:
            mode = self._settings.get_string("theme-mode")
            if mode in {"system", "light", "dark", "oled"}:
                return mode
        except Exception:
            pass
        return "system"

    def _is_dynamic_accent_enabled(self) -> bool:
        if self._settings is None:
            return True
        try:
            return bool(self._settings.get_boolean("dynamic-accent"))
        except Exception:
            return True

    def is_oled_mode(self) -> bool:
        return self._get_theme_mode() == "oled"

    def is_dark_mode(self) -> bool:
        mode = self._get_theme_mode()
        if mode in {"dark", "oled"}:
            return True
        if mode == "light":
            return False
        if self._style_manager is not None:
            return bool(self._style_manager.get_dark())
        return False

    def apply_mode(self) -> None:
        """Apply theme-mode (system/light/dark/oled) to Adw.StyleManager and windows."""
        mode = self._get_theme_mode()
        is_oled = mode == "oled"

        if self._style_manager is not None:
            scheme_map = {
                "system": Adw.ColorScheme.DEFAULT,
                "light": Adw.ColorScheme.FORCE_LIGHT,
                "dark": Adw.ColorScheme.FORCE_DARK,
                "oled": Adw.ColorScheme.FORCE_DARK,
            }
            self._style_manager.set_color_scheme(
                scheme_map.get(mode, Adw.ColorScheme.DEFAULT)
            )

        alive: list[weakref.ref[Gtk.Window]] = []
        for ref in self._windows:
            win = ref()
            if win is None:
                continue
            alive.append(ref)
            if is_oled:
                win.add_css_class("oled-mode")
            else:
                win.remove_css_class("oled-mode")
        self._windows = alive

        self.apply_palette(self._current_palette)

    def apply_palette(self, palette: ThemePalette | None) -> None:
        """Apply dynamic artwork CSS variables if enabled, or revert to system accent."""
        self._current_palette = palette
        if self._provider is None:
            return

        is_dark = self.is_dark_mode()
        is_oled = self.is_oled_mode()

        if not self._is_dynamic_accent_enabled() or palette is None:
            css = _build_oled_only_css() if is_oled else ""
        else:
            css = build_dynamic_css(palette, is_dark=is_dark, is_oled=is_oled)

        dynamic_state = (id(self._provider), css)
        if dynamic_state != self._last_dynamic_css_state:
            self._provider.load_from_string(css)
            self._last_dynamic_css_state = dynamic_state

    def attach_window(self, window: Gtk.Window) -> None:
        """Register a window so .oled-mode and scaling classes stay synchronized with settings."""
        if self.is_oled_mode():
            window.add_css_class("oled-mode")
        else:
            window.remove_css_class("oled-mode")
        self._sync_window_scale_classes(window, self.get_ui_scale(), self.get_ui_density())

        for ref in self._windows:
            if ref() is window:
                return
        self._windows.append(weakref.ref(window))
