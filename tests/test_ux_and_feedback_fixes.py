"""Targeted verification tests for user feedback and UX responsiveness fixes."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import xml.etree.ElementTree as ET

import gi
import pytest

gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, Gtk

from cadence.audio.player import PlaybackState
from cadence.core.models import Album, Shelf, Track
from cadence.ui.skeletons import (
    make_card_grid_skeleton,
    make_card_skeleton,
    make_detail_skeleton,
    make_shelf_skeleton,
    make_track_list_skeleton,
)
from cadence.ui.views.home import HomeView
from cadence.ui.window import _NAV_BROWSE, _NAV_LIBRARY, _TITLE_MAP


def _has_live_display() -> bool:
    has_env = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return has_env and Gdk.Display.get_default() is not None


def _has_css_class_in_tree(widget: Gtk.Widget, css_class: str) -> bool:
    if widget.has_css_class(css_class):
        return True
    child = widget.get_first_child()
    while child is not None:
        if _has_css_class_in_tree(child, css_class):
            return True
        child = child.get_next_sibling()
    return False


def test_app_stylesheet_parses_cleanly_with_skeleton_animation_and_native_header() -> None:
    css_path = Path(__file__).resolve().parent.parent / "data" / "style.css"
    css = css_path.read_text(encoding="utf-8")

    provider = Gtk.CssProvider()
    errors: list[str] = []
    provider.connect(
        "parsing-error",
        lambda _prov, section, err: errors.append(
            f"line {section.get_start_location().lines + 1}: {err.message}"
        ),
    )
    provider.load_from_string(css)
    assert errors == [], f"GTK4 CSS parse errors: {errors}"
    assert "@keyframes cadence-skeleton-pulse" in css
    assert "animation: cadence-skeleton-pulse" in css

    # Header bar must not force background-color: transparent (keeps native libadwaita header)
    header_block = css.split(".cadence-frosted-header {")[1].split("}")[0]
    assert "background-color: transparent" not in header_block


def test_background_playback_defaults_to_false_and_notifies_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(__file__).resolve().parent.parent
    xml_path = root / "data" / "io.github.cadence_music.Cadence.gschema.xml"
    tree = ET.parse(xml_path)
    bg_key = tree.find(".//key[@name='background-playback']")
    assert bg_key is not None
    default_el = bg_key.find("default")
    assert default_el is not None and default_el.text == "false"

    # Also verify compiled schema default matches XML
    compiled = root / "build" / "data" / "gschemas.compiled"
    if compiled.is_file():
        src = Gio.SettingsSchemaSource.new_from_directory(
            str(compiled.parent), Gio.SettingsSchemaSource.get_default(), False
        )
        schema = src.lookup("io.github.cadence_music.Cadence", True)
        assert schema is not None
        key_schema = schema.get_key("background-playback")
        assert key_schema.get_default_value().get_boolean() is False

    from cadence.main import CadenceApplication

    app = CadenceApplication()
    app._settings = None
    app._player = SimpleNamespace(state=PlaybackState.PLAYING)  # type: ignore[assignment]

    hidden: list[bool] = []
    fake_win = SimpleNamespace(set_visible=lambda v: hidden.append(v))

    # Default fallback is False -> closing window quits cleanly instead of trapping user
    assert app._on_window_close_request(fake_win) is False  # type: ignore[arg-type]
    assert hidden == []

    # When explicitly enabled, hides window and triggers notification
    notified: list[bool] = []
    monkeypatch.setattr(app, "_get_bool_setting", lambda k, d=False: k == "background-playback")
    monkeypatch.setattr(app, "_request_background_portal", lambda _w: None)
    monkeypatch.setattr(app, "_ensure_background_hold", lambda: None)
    monkeypatch.setattr(app, "_notify_background_playback", lambda: notified.append(True))

    assert app._on_window_close_request(fake_win) is True  # type: ignore[arg-type]
    assert hidden == [False]
    assert notified == [True]


def test_appimage_script_does_not_set_empty_gtk_theme_and_bundles_pillow() -> None:
    build_sh = (
        Path(__file__).resolve().parent.parent / "build-aux" / "appimage" / "build.sh"
    ).read_text(encoding="utf-8")
    assert "GTK_THEME=" not in build_sh
    assert "python-pillow" in build_sh

    main_py = (
        Path(__file__).resolve().parent.parent / "cadence" / "main.py"
    ).read_text(encoding="utf-8")
    assert 'os.environ.pop("GTK_THEME", None)' in main_py


def test_search_removed_from_sidebar_constants() -> None:
    nav_keys = [k for k, _, _ in (_NAV_BROWSE + _NAV_LIBRARY)]
    assert "search" not in nav_keys
    assert "home" in nav_keys
    assert "explore" in nav_keys
    assert _TITLE_MAP["search"] == "Search"


def test_skeleton_builders_produce_animated_skeleton_widgets() -> None:
    card = make_card_skeleton(152)
    assert _has_css_class_in_tree(card, "skeleton-box")

    shelves = make_shelf_skeleton(shelves=2, cards_per_shelf=4, art_size=140)
    assert len(shelves) == 2
    assert all(_has_css_class_in_tree(s, "skeleton-box") for s in shelves)

    grid = make_card_grid_skeleton(count=6, art_size=140, circular=True)
    assert _has_css_class_in_tree(grid, "skeleton-box")
    assert _has_css_class_in_tree(grid, "skeleton-circle")

    tracks = make_track_list_skeleton(rows=5)
    assert _has_css_class_in_tree(tracks, "skeleton-box")

    detail = make_detail_skeleton()
    assert _has_css_class_in_tree(detail, "skeleton-box")
    assert _has_css_class_in_tree(detail, "skeleton-pill")


def test_home_view_set_compact_updates_in_place_without_rebuilding_shelves() -> None:
    rebuilds: list[int] = []
    margins: list[tuple[str, int]] = []
    max_cols_seen: list[int] = []

    fake_clamp = SimpleNamespace(
        set_margin_start=lambda m: margins.append(("start", m)),
        set_margin_end=lambda m: margins.append(("end", m)),
    )
    fake_flow = SimpleNamespace(
        set_max_children_per_line=lambda c: max_cols_seen.append(c),
    )
    fake_home = SimpleNamespace(
        _is_compact=False,
        _clamp=fake_clamp,
        _quick_pick_flows=[fake_flow],
        _loaded=True,
        _shelves=[Shelf(title="Featured", items=[Track(video_id="v1", title="T", artists=["A"])])],
        _render_shelves=lambda _s: rebuilds.append(1),
    )

    HomeView.set_compact(fake_home, True)  # type: ignore[arg-type]
    assert rebuilds == []
    assert ("start", 10) in margins and ("end", 10) in margins
    assert max_cols_seen == [1]

    HomeView.set_compact(fake_home, False)  # type: ignore[arg-type]
    assert rebuilds == []
    assert max_cols_seen == [1, 3]


def test_window_live_search_sidebar_single_click_and_now_playing_collapse_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not _has_live_display():
        pytest.skip("Requires live DISPLAY or WAYLAND_DISPLAY")

    build_data = Path(__file__).resolve().parent.parent / "build" / "data"
    if build_data.is_dir():
        monkeypatch.setenv("GSETTINGS_SCHEMA_DIR", str(build_data))
        gresource = build_data / "cadence.gresource"
        if gresource.is_file():
            monkeypatch.setenv("CADENCE_GRESOURCE_PATH", str(gresource))

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    from cadence.main import CadenceApplication

    app = CadenceApplication()
    app._ensure_services()
    try:
        app.do_activate()
        win = app._window
        assert win is not None

        # 1. Sidebar has no Search row and activates on single click
        assert "search" not in win._nav_rows
        assert win._nav_list.get_activate_on_single_click() is True

        # 2. Now Playing collapse button is bottom-right (matches PlayerBar expand button)
        collapse_btn = win._now_playing_view._collapse_btn
        assert collapse_btn.get_halign() == Gtk.Align.END
        assert collapse_btn.get_valign() == Gtk.Align.END

        # 3. SearchView shares top header search entry (Spotify-style unified bar)
        search_view = win._views["search"]
        assert search_view._search_entry is win._header_search

        # Typing in top search bar immediately switches to search view and shows skeletons
        win._header_search.set_text("daft punk")
        assert win._active_section == "search"
        assert win._main_stack.get_visible_child_name() == "search"
        assert win._nav_list.get_selected_row() is None
        assert _has_css_class_in_tree(search_view._results_box, "skeleton-box")

        # Clearing top search bar smoothly returns to previous section ("home")
        win._header_search.set_text("")
        assert win._active_section == "home"
        assert win._main_stack.get_visible_child_name() == "home"

        # 4. Opening a detail view unselects sidebar; single-click activating Home returns immediately
        win.open_album(Album(browse_id="MPREb_test", title="Discovery", artists=["Daft Punk"]))
        assert win._active_section == "detail"
        assert win._nav_list.get_selected_row() is None
        assert _has_css_class_in_tree(win._detail_view._root_box, "skeleton-box")

        home_row = win._nav_rows["home"]
        win._on_nav_row_activated(win._nav_list, home_row)
        assert win._active_section == "home"
        assert win._main_stack.get_visible_child_name() == "home"

        # 5. Expanding Now Playing then clicking active Home row collapses back to main
        win.expand_now_playing()
        assert win._root_stack.get_visible_child_name() == "now-playing"
        win._on_nav_row_activated(win._nav_list, home_row)
        assert win._root_stack.get_visible_child_name() == "main"
    finally:
        app.do_shutdown()
