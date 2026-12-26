"""Main Cadence application window: minimal, fully adaptive GNOME / Libadwaita shell."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("GObject", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, Gio, GObject, Gtk

from cadence.audio.player import AudioPlayer
from cadence.core.auth import AuthCredentials
from cadence.core.lyrics import LyricsService
from cadence.core.models import Album, Artist, Playlist, Track
from cadence.core.storage import Storage
from cadence.core.stream_resolver import StreamResolver
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import YTMClient
from cadence.ui.artwork import ArtworkCache
from cadence.ui.dialogs.app_dialogs import show_about_dialog, show_shortcuts_dialog
from cadence.ui.dialogs.onboarding import OnboardingDialog
from cadence.ui.errors import friendly_error_message
from cadence.ui.now_playing import NowPlayingView
from cadence.ui.player_bar import PlayerBar
from cadence.ui.profile_button import ProfileMenuButton
from cadence.ui.queue_lyrics_pane import QueueLyricsPane
from cadence.ui.theme import ThemeManager, ThemePalette, extract_palette_from_file
from cadence.ui.views.detail import DetailView
from cadence.ui.views.home import HomeView
from cadence.ui.views.library import LibraryView
from cadence.ui.views.search import SearchView

logger = logging.getLogger("cadence.ui.window")

_NAV_BROWSE: list[tuple[str, str, str]] = [
    ("home", "Home", "go-home-symbolic"),
    ("explore", "Explore", "compass-symbolic"),
]

_NAV_LIBRARY: list[tuple[str, str, str]] = [
    ("liked", "Liked Songs", "emblem-favorite-symbolic"),
    ("playlists", "Playlists", "view-list-symbolic"),
    ("albums", "Albums", "media-optical-symbolic"),
    ("artists", "Artists", "avatar-default-symbolic"),
    ("history", "History", "document-open-recent-symbolic"),
    ("downloads", "Downloads", "folder-download-symbolic"),
]

_TITLE_MAP: dict[str, str] = {
    **{k: lbl for k, lbl, _ in (_NAV_BROWSE + _NAV_LIBRARY)},
    "search": "Search",
}


class CadenceWindow(Adw.ApplicationWindow):
    """Main Libadwaita window with adaptive breakpoints, dual overlay drawers, and Now Playing."""

    def __init__(
        self,
        *,
        application: Adw.Application,
        player: AudioPlayer,
        ytm_client: YTMClient,
        storage: Storage,
        stream_resolver: StreamResolver,
        lyrics_service: LyricsService,
        artwork_cache: ArtworkCache,
        theme_manager: ThemeManager,
        worker_pool: WorkerPool,
        settings: Gio.Settings | None,
        on_authenticated: Callable[[AuthCredentials], None],
        on_sign_out: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(application=application)
        self.set_title("Cadence")
        self.set_default_size(1240, 800)
        self.set_size_request(460, 460)

        self._player = player
        self._ytm_client = ytm_client
        self._storage = storage
        self._stream_resolver = stream_resolver
        self._lyrics_service = lyrics_service
        self._artwork_cache = artwork_cache
        self._theme_manager = theme_manager
        self._worker_pool = worker_pool
        self._settings = settings
        self._on_authenticated = on_authenticated
        self._on_sign_out_cb = on_sign_out

        self._active_section: str = "home"
        self._last_non_search_section: str = "home"
        self._nav_history: list[tuple[str, Any]] = []
        self._nav_index: int = -1
        self._nav_rows: dict[str, Gtk.ListBoxRow] = {}
        self._views: dict[str, Any] = {}
        self._syncing_nav = False
        self._current_palette_url: str | None = None
        self._is_medium = False
        self._is_compact = False
        self._user_wants_right_drawer = False
        self._syncing_right_drawer = False

        self._theme_manager.attach_window(self)
        self._build_ui()
        self._connect_signals()
        self._apply_ui_scale(
            self._theme_manager.get_scale_factor(),
            self._theme_manager.get_ui_density(),
        )
        self._select_section("home", record_history=True)

    def _build_ui(self) -> None:
        self._toast_overlay = Adw.ToastOverlay()

        # Root stack toggles smoothly between Main Browse View and Expandable Now Playing View
        self._root_stack = Gtk.Stack()
        self._root_stack.set_hhomogeneous(False)
        self._root_stack.set_vhomogeneous(False)
        self._root_stack.set_transition_type(Gtk.StackTransitionType.SLIDE_UP_DOWN)
        self._root_stack.set_transition_duration(180)

        # --- Page 1: Minimal Main Browse Layout ---
        outer_toolbar = Adw.ToolbarView()

        # Minimal single top HeaderBar (no scaling button in top bar; scaling lives in Preferences)
        top_header = Adw.HeaderBar()
        top_header.add_css_class("cadence-frosted-header")
        top_header.set_show_end_title_buttons(True)

        self._sidebar_toggle_btn = Gtk.ToggleButton()
        self._sidebar_toggle_btn.set_icon_name("sidebar-show-symbolic")
        self._sidebar_toggle_btn.set_tooltip_text("Toggle Sidebar (F9)")
        self._sidebar_toggle_btn.set_active(True)
        top_header.pack_start(self._sidebar_toggle_btn)

        nav_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        nav_box.add_css_class("linked")

        self._back_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        self._back_btn.set_tooltip_text("Back (Alt+Left)")
        self._back_btn.set_sensitive(False)
        self._back_btn.connect("clicked", lambda _b: self.navigate_back())
        nav_box.append(self._back_btn)

        self._forward_btn = Gtk.Button.new_from_icon_name("go-next-symbolic")
        self._forward_btn.set_tooltip_text("Forward (Alt+Right)")
        self._forward_btn.set_sensitive(False)
        self._forward_btn.connect("clicked", lambda _b: self.navigate_forward())
        nav_box.append(self._forward_btn)

        top_header.pack_start(nav_box)

        # Adaptive centered header title / inline Spotify-style search bar
        self._header_search = Gtk.SearchEntry()
        self._header_search.set_placeholder_text("What do you want to play?")
        self._header_search.add_css_class("cadence-header-search")
        self._header_search.set_hexpand(True)
        self._header_search.set_size_request(180, -1)
        self._header_search.connect("changed", self._on_header_search_changed)
        self._header_search.connect("activate", self._on_header_search_activate)
        self._header_search.connect("stop-search", self._on_header_search_stop)
        search_focus = Gtk.EventControllerFocus()
        search_focus.connect("enter", self._on_header_search_focus_enter)
        self._header_search.add_controller(search_focus)

        search_clamp = Adw.Clamp()
        search_clamp.set_maximum_size(420)
        search_clamp.set_tightening_threshold(240)
        search_clamp.set_child(self._header_search)

        self._content_title = Adw.WindowTitle.new("Cadence", "Home")

        self._header_center_stack = Gtk.Stack()
        self._header_center_stack.set_vhomogeneous(False)
        self._header_center_stack.set_hhomogeneous(False)
        self._header_center_stack.add_named(search_clamp, "search")
        self._header_center_stack.add_named(self._content_title, "title")
        self._header_center_stack.set_visible_child_name("search")
        top_header.set_title_widget(self._header_center_stack)

        self._profile_btn = ProfileMenuButton(
            ytm_client=self._ytm_client,
            artwork_cache=self._artwork_cache,
            worker_pool=self._worker_pool,
            on_navigate=lambda key: self._select_section(key, record_history=True),
            on_open_signin=self.show_onboarding,
            on_open_preferences=lambda: self.activate_action("app.preferences", None)
            if self.get_application() is None
            else self.get_application().activate_action("preferences", None),
            on_open_shortcuts=lambda: show_shortcuts_dialog(self),
            on_open_about=lambda: show_about_dialog(self),
            on_sign_out=self._handle_sign_out_requested,
        )
        top_header.pack_end(self._profile_btn)

        # Compact-only search shortcut button (reveals the unified top search bar)
        self._compact_search_btn = Gtk.Button.new_from_icon_name("system-search-symbolic")
        self._compact_search_btn.set_tooltip_text("Search (Ctrl+K)")
        self._compact_search_btn.set_visible(False)
        self._compact_search_btn.connect("clicked", lambda _b: self._focus_header_search())
        top_header.pack_end(self._compact_search_btn)

        outer_toolbar.add_top_bar(top_header)

        # Minimal Bottom PlayerBar with clickable Artist & Album navigation
        self._player_bar = PlayerBar(
            player=self._player,
            artwork_cache=self._artwork_cache,
            settings=self._settings,
            ytm_client=self._ytm_client,
            worker_pool=self._worker_pool,
            on_toggle_pane=self._on_player_bar_toggle_pane,
            on_open_lyrics=self._on_player_bar_open_lyrics,
            on_open_queue=self._on_player_bar_open_queue,
            on_expand_now_playing=self.expand_now_playing,
            on_open_artist_ref=self.open_artist_ref,
            on_open_album_ref=self.open_album_ref,
            on_toast=self.show_toast,
        )
        outer_toolbar.add_bottom_bar(self._player_bar)

        # --- Dual Adaptive Split Layout: Left Sidebar + Fluid Content + Right Queue/Lyrics Drawer ---
        self._split_view = Adw.OverlaySplitView()
        self._split_view.set_min_sidebar_width(176)
        self._split_view.set_max_sidebar_width(232)
        self._split_view.set_sidebar_width_fraction(0.20)
        self._sidebar_toggle_btn.bind_property(
            "active",
            self._split_view,
            "show-sidebar",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )

        # Left Navigation Sidebar
        self._sidebar_scroll = Gtk.ScrolledWindow()
        self._sidebar_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._sidebar_scroll.add_css_class("cadence-sidebar")

        self._nav_list = Gtk.ListBox()
        self._nav_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._nav_list.set_activate_on_single_click(True)
        self._nav_list.add_css_class("navigation-sidebar")
        self._nav_list.connect("row-selected", self._on_nav_row_selected)
        self._nav_list.connect("row-activated", self._on_nav_row_activated)

        for key, label, icon in _NAV_BROWSE:
            self._nav_list.append(self._make_nav_row(key, label, icon))

        lib_header = Gtk.ListBoxRow()
        lib_header.set_selectable(False)
        lib_header.set_activatable(False)
        lib_lbl = Gtk.Label(label="Library")
        lib_lbl.set_xalign(0.0)
        lib_lbl.add_css_class("dimmed")
        lib_lbl.add_css_class("caption-heading")
        lib_lbl.set_margin_top(14)
        lib_lbl.set_margin_bottom(4)
        lib_lbl.set_margin_start(12)
        lib_header.set_child(lib_lbl)
        self._nav_list.append(lib_header)

        for key, label, icon in _NAV_LIBRARY:
            self._nav_list.append(self._make_nav_row(key, label, icon))

        self._sidebar_scroll.set_child(self._nav_list)
        self._split_view.set_sidebar(self._sidebar_scroll)

        # Right Adaptive Drawer (Adw.OverlaySplitView at END — collapsed by default for minimal canvas)
        self._right_split = Adw.OverlaySplitView()
        self._right_split.set_sidebar_position(Gtk.PackType.END)
        self._right_split.set_min_sidebar_width(260)
        self._right_split.set_max_sidebar_width(360)
        self._right_split.set_sidebar_width_fraction(0.28)
        self._right_split.set_show_sidebar(False)
        self._right_split.connect("notify::show-sidebar", self._on_right_drawer_notify)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        content_box.set_size_request(260, -1)

        self._offline_banner = Adw.Banner()
        self._offline_banner.set_title("You're offline — only Downloads are available")
        self._offline_banner.set_button_label("Open Downloads")
        self._offline_banner.set_revealed(False)
        self._offline_banner.connect(
            "button-clicked", lambda _b: self._select_section("downloads")
        )
        content_box.append(self._offline_banner)

        self._auth_banner = Adw.Banner()
        self._auth_banner.set_title("YouTube Music session expired or signed out")
        self._auth_banner.set_button_label("Sign In")
        self._auth_banner.set_revealed(False)
        self._auth_banner.connect("button-clicked", lambda _b: self.show_onboarding())
        content_box.append(self._auth_banner)

        self._main_stack = Gtk.Stack()
        self._main_stack.set_hhomogeneous(False)
        self._main_stack.set_vhomogeneous(False)
        self._main_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._main_stack.set_transition_duration(120)
        self._main_stack.set_vexpand(True)
        self._populate_views()
        content_box.append(self._main_stack)

        self._right_split.set_content(content_box)

        self._queue_lyrics_pane = QueueLyricsPane(
            player=self._player,
            lyrics_service=self._lyrics_service,
            artwork_cache=self._artwork_cache,
            worker_pool=self._worker_pool,
            settings=self._settings,
            on_open_artist_ref=self.open_artist_ref,
            on_open_album_ref=self.open_album_ref,
            on_toast=self.show_toast,
        )
        self._queue_lyrics_pane.add_css_class("cadence-side-pane")
        self._right_split.set_sidebar(self._queue_lyrics_pane)

        self._split_view.set_content(self._right_split)
        outer_toolbar.set_content(self._split_view)

        self._root_stack.add_named(outer_toolbar, "main")

        # --- Page 2: Minimal Immersive Now Playing View ---
        self._now_playing_view = NowPlayingView(
            player=self._player,
            lyrics_service=self._lyrics_service,
            artwork_cache=self._artwork_cache,
            worker_pool=self._worker_pool,
            settings=self._settings,
            on_collapse=self.collapse_now_playing,
            on_toggle_fullscreen=self.toggle_fullscreen,
            on_open_artist_ref=self.open_artist_ref,
            on_open_album_ref=self.open_album_ref,
            ytm_client=self._ytm_client,
            storage=self._storage,
            stream_resolver=self._stream_resolver,
            on_toast=self.show_toast,
        )
        self._root_stack.add_named(self._now_playing_view, "now-playing")
        self._root_stack.set_visible_child_name("main")

        self._toast_overlay.set_child(self._root_stack)
        self.set_content(self._toast_overlay)

        # Window actions & keyboard shortcuts
        connect_action = Gio.SimpleAction.new("connect-account", None)
        connect_action.connect("activate", lambda _a, _p: self.show_onboarding())
        self.add_action(connect_action)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        self.connect(
            "notify::fullscreened",
            lambda _w, _p: self._now_playing_view.set_fullscreen_state(self.is_fullscreen()),
        )

        # Adaptive Multi-Tier Breakpoints for seamless dynamic resizing
        bp_medium = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 960sp"))
        bp_medium.connect("apply", self._on_medium_apply)
        bp_medium.connect("unapply", self._on_medium_unapply)
        self.add_breakpoint(bp_medium)

        bp_compact = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 780sp"))
        bp_compact.connect("apply", self._on_compact_apply)
        bp_compact.connect("unapply", self._on_compact_unapply)
        self.add_breakpoint(bp_compact)

    def _focus_header_search(self) -> None:
        self._root_stack.set_visible_child_name("main")
        self._header_center_stack.set_visible_child_name("search")
        self._header_search.grab_focus()
        if self._header_search.get_text().strip():
            self._select_section("search", record_history=True)

    def _on_header_search_focus_enter(self, _ctrl: Gtk.EventControllerFocus) -> None:
        if self._header_search.get_text().strip() and self._active_section != "search":
            self._select_section("search", record_history=True)

    def _on_header_search_changed(self, entry: Gtk.SearchEntry) -> None:
        query = entry.get_text().strip()
        if query:
            if self._active_section != "search":
                self._select_section("search", record_history=True)
        elif self._active_section == "search":
            target = self._last_non_search_section or "home"
            self._select_section(target, record_history=False)

    def _on_header_search_activate(self, entry: Gtk.SearchEntry) -> None:
        query = entry.get_text().strip()
        if not query:
            self._select_section("search", record_history=True)
            return
        self._select_section("search", record_history=True)

    def _on_header_search_stop(self, entry: Gtk.SearchEntry) -> None:
        if entry.get_text():
            entry.set_text("")
        elif self._active_section == "search":
            self._select_section(self._last_non_search_section or "home", record_history=False)
        if self._is_compact and not entry.get_text().strip():
            self._header_center_stack.set_visible_child_name("title")

    def _open_search_with_query(self, query: str) -> None:
        self._select_section("search", record_history=True)
        view = self._views.get("search")
        if isinstance(view, SearchView):
            view.set_query(query, execute=True)

    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(state & Gdk.ModifierType.ALT_MASK)

        if keyval == Gdk.KEY_F11:
            self.toggle_fullscreen()
            return True
        if keyval == Gdk.KEY_Escape:
            if self.is_fullscreen():
                self.unfullscreen()
                return True
            if self._root_stack.get_visible_child_name() == "now-playing":
                self.collapse_now_playing()
                return True
        if keyval == Gdk.KEY_Left and alt:
            self.navigate_back()
            return True
        if keyval == Gdk.KEY_Right and alt:
            self.navigate_forward()
            return True
        if keyval == Gdk.KEY_F9:
            self._split_view.set_show_sidebar(not self._split_view.get_show_sidebar())
            return True
        if ctrl and keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            pct = self._theme_manager.step_ui_scale(1)
            self.show_toast(f"Interface scale: {pct}%")
            return True
        if ctrl and keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            pct = self._theme_manager.step_ui_scale(-1)
            self.show_toast(f"Interface scale: {pct}%")
            return True
        if ctrl and keyval in (Gdk.KEY_0, Gdk.KEY_KP_0):
            self._theme_manager.set_ui_scale(100)
            self.show_toast("Interface scale: 100%")
            return True
        if ctrl and keyval in (Gdk.KEY_k, Gdk.KEY_K, Gdk.KEY_f, Gdk.KEY_F):
            self._focus_header_search()
            return True
        if ctrl and keyval in (Gdk.KEY_n, Gdk.KEY_N):
            if self._root_stack.get_visible_child_name() == "now-playing":
                self.collapse_now_playing()
            else:
                self.expand_now_playing()
            return True
        if keyval == Gdk.KEY_space and not (ctrl or alt):
            focus = self.get_focus()
            if not isinstance(focus, (Gtk.Editable, Gtk.TextView, Gtk.SearchEntry, Gtk.Text)):
                self._player.toggle_play_pause()
                return True
        return False

    def toggle_fullscreen(self) -> None:
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    def expand_now_playing(self) -> None:
        self._root_stack.set_visible_child_name("now-playing")

    def collapse_now_playing(self) -> None:
        self._root_stack.set_visible_child_name("main")

    def _make_nav_row(self, key: str, label: str, icon_name: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row._nav_key = key  # type: ignore[attr-defined]

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        box.set_margin_top(7)
        box.set_margin_bottom(7)
        box.set_margin_start(8)
        box.set_margin_end(8)

        img = Gtk.Image.new_from_icon_name(icon_name)
        box.append(img)

        lbl = Gtk.Label(label=label)
        lbl.set_xalign(0.0)
        lbl.set_hexpand(True)
        box.append(lbl)

        row.set_child(box)
        self._nav_rows[key] = row
        return row

    def _populate_views(self) -> None:
        common = dict(
            ytm_client=self._ytm_client,
            player=self._player,
            artwork_cache=self._artwork_cache,
            worker_pool=self._worker_pool,
            on_open_album=self.open_album,
            on_open_artist=self.open_artist,
            on_open_playlist=self.open_playlist,
            on_open_artist_ref=self.open_artist_ref,
            on_open_album_ref=self.open_album_ref,
            on_open_downloads=lambda: self._select_section("downloads"),
            on_auth_expired=self.notify_auth_expired,
            on_network_offline=self.notify_network_offline,
            on_toast=self.show_toast,
        )

        home_view = HomeView(
            mode="home",
            on_quick_search=self._open_search_with_query,
            **common,
        )
        explore_view = HomeView(mode="explore", **common)
        search_view = SearchView(
            storage=self._storage,
            stream_resolver=self._stream_resolver,
            settings=self._settings,
            search_entry=self._header_search,
            **common,
        )

        self._views["home"] = home_view
        self._views["explore"] = explore_view
        self._views["search"] = search_view
        self._main_stack.add_named(home_view, "home")
        self._main_stack.add_named(explore_view, "explore")
        self._main_stack.add_named(search_view, "search")

        for section, _, _ in _NAV_LIBRARY:
            lib_view = LibraryView(
                section=section,
                storage=self._storage,
                stream_resolver=self._stream_resolver,
                settings=self._settings,
                on_open_onboarding=self.show_onboarding,
                **common,
            )
            self._views[section] = lib_view
            self._main_stack.add_named(lib_view, section)

        self._detail_view = DetailView(
            ytm_client=self._ytm_client,
            storage=self._storage,
            stream_resolver=self._stream_resolver,
            player=self._player,
            artwork_cache=self._artwork_cache,
            worker_pool=self._worker_pool,
            settings=self._settings,
            on_back=self.navigate_back,
            on_open_album=self.open_album,
            on_open_artist=self.open_artist,
            on_open_artist_ref=self.open_artist_ref,
            on_open_album_ref=self.open_album_ref,
            on_open_downloads=lambda: self._select_section("downloads"),
            on_auth_expired=self.notify_auth_expired,
            on_network_offline=self.notify_network_offline,
            on_toast=self.show_toast,
            on_playlist_deleted=lambda _pid: self._views["playlists"].invalidate(),
        )
        self._views["detail"] = self._detail_view
        self._main_stack.add_named(self._detail_view, "detail")

    def _connect_signals(self) -> None:
        self._player.connect("track-changed", self._on_player_track_changed)
        self._player.connect("auth-expired", lambda _p: self.notify_auth_expired())
        self._player.connect(
            "error-occurred",
            lambda _p, msg: self.show_toast(
                friendly_error_message(RuntimeError(msg), context="playback")
            ),
        )
        self._theme_manager.add_scale_listener(self._apply_ui_scale)

    def _apply_ui_scale(self, scale_factor: float, _density: str) -> None:
        for view in self._views.values():
            if hasattr(view, "set_scale"):
                view.set_scale(scale_factor)
        self._now_playing_view.set_scale(scale_factor)

    def _on_right_drawer_notify(self, split: Adw.OverlaySplitView, _pspec: Any) -> None:
        shown = split.get_show_sidebar()
        if not self._syncing_right_drawer:
            self._user_wants_right_drawer = shown
        self._player_bar.sync_pane_state(
            shown,
            self._queue_lyrics_pane.get_visible_tab(),
        )

    def _on_player_bar_toggle_pane(self, show: bool) -> None:
        self._user_wants_right_drawer = show
        self._right_split.set_show_sidebar(show)

    def _on_player_bar_open_lyrics(self) -> None:
        self._user_wants_right_drawer = True
        self._queue_lyrics_pane.show_lyrics_tab()
        self._right_split.set_show_sidebar(True)

    def _on_player_bar_open_queue(self) -> None:
        self._user_wants_right_drawer = True
        self._queue_lyrics_pane.show_queue_tab()
        self._right_split.set_show_sidebar(True)

    def _sync_adaptive_layout(self) -> None:
        """Synchronize all views, drawers, and header chrome with current window breakpoint."""
        self._syncing_right_drawer = True
        try:
            self._right_split.set_collapsed(self._is_medium or self._is_compact)
            # Keep right drawer respecting user preference (never pop open on resize)
            self._right_split.set_show_sidebar(
                False if self._is_compact else self._user_wants_right_drawer
            )
        finally:
            self._syncing_right_drawer = False
        self._split_view.set_collapsed(self._is_compact)

        if self._is_compact:
            self._player_bar.set_width_tier("compact")
            self._header_center_stack.set_visible_child_name("title")
            self._compact_search_btn.set_visible(True)
        elif self._is_medium:
            self._player_bar.set_width_tier("medium")
            self._header_center_stack.set_visible_child_name("search")
            self._compact_search_btn.set_visible(False)
        else:
            self._player_bar.set_width_tier("wide")
            self._header_center_stack.set_visible_child_name("search")
            self._compact_search_btn.set_visible(False)

        self._now_playing_view.set_compact(self._is_compact)
        for view in self._views.values():
            if hasattr(view, "set_compact"):
                view.set_compact(self._is_compact)

    def _on_medium_apply(self, _bp: Adw.Breakpoint) -> None:
        self._is_medium = True
        self._sync_adaptive_layout()

    def _on_medium_unapply(self, _bp: Adw.Breakpoint) -> None:
        self._is_medium = False
        self._sync_adaptive_layout()

    def _on_compact_apply(self, _bp: Adw.Breakpoint) -> None:
        self._is_compact = True
        self._right_split.set_show_sidebar(False)
        self._sync_adaptive_layout()

    def _on_compact_unapply(self, _bp: Adw.Breakpoint) -> None:
        self._is_compact = False
        self._sync_adaptive_layout()

    # ------------------------------------------------------------------
    # Navigation & Clickable Artist / Album Resolution
    # ------------------------------------------------------------------

    def open_artist_ref(self, name: str, channel_id: str | None = None) -> None:
        """Navigate directly to Artist View by channel_id, or resolve via search when ID is absent."""
        clean_name = (name or "").strip()
        if channel_id:
            self.open_artist(Artist(channel_id=channel_id, name=clean_name or "Artist"))
            return
        if not clean_name:
            return
        self.show_toast(f"Opening {clean_name}…")

        def _lookup() -> Artist | None:
            res = self._ytm_client.search(clean_name, filter_type="artists")
            if res.artists:
                for cand in res.artists:
                    if cand.name.strip().lower() == clean_name.lower() and cand.channel_id:
                        return cand
                if res.artists[0].channel_id:
                    return res.artists[0]
            return None

        def _done(found: Artist | None) -> None:
            if found is not None and found.channel_id:
                self.open_artist(found)
            else:
                self._open_search_with_query(clean_name)

        self._worker_pool.submit(
            _lookup,
            on_success=_done,
            on_error=lambda _exc: self._open_search_with_query(clean_name),
        )

    def open_album_ref(
        self,
        title: str,
        album_id: str | None = None,
        artists: list[str] | None = None,
        thumb: str | None = None,
    ) -> None:
        """Navigate directly to Album View by browse_id, or resolve via search when ID is absent."""
        clean_title = (title or "").strip()
        if album_id:
            self.open_album(
                Album(
                    browse_id=album_id,
                    title=clean_title or "Album",
                    artists=list(artists or []),
                    thumbnail_url=thumb,
                )
            )
            return
        if not clean_title:
            return
        query = f"{clean_title} {artists[0]}".strip() if artists else clean_title
        self.show_toast(f"Opening {clean_title}…")

        def _lookup() -> Album | None:
            res = self._ytm_client.search(query, filter_type="albums")
            if res.albums:
                for cand in res.albums:
                    if cand.title.strip().lower() == clean_title.lower() and cand.browse_id:
                        return cand
                if res.albums[0].browse_id:
                    return res.albums[0]
            return None

        def _done(found: Album | None) -> None:
            if found is not None and found.browse_id:
                self.open_album(found)
            else:
                self._open_search_with_query(query)

        self._worker_pool.submit(
            _lookup,
            on_success=_done,
            on_error=lambda _exc: self._open_search_with_query(query),
        )

    def _sync_nav_buttons(self) -> None:
        self._back_btn.set_sensitive(self._nav_index > 0)
        self._forward_btn.set_sensitive(0 <= self._nav_index < len(self._nav_history) - 1)

    def _push_history(self, kind: str, payload: Any) -> None:
        entry = (kind, payload)
        if 0 <= self._nav_index < len(self._nav_history) and self._nav_history[self._nav_index] == entry:
            return
        if self._nav_index < len(self._nav_history) - 1:
            self._nav_history = self._nav_history[: self._nav_index + 1]
        self._nav_history.append(entry)
        if len(self._nav_history) > 50:
            self._nav_history = self._nav_history[-50:]
        self._nav_index = len(self._nav_history) - 1
        self._sync_nav_buttons()

    def _restore_history_entry(self, kind: str, payload: Any) -> None:
        if kind == "section":
            self._select_section(str(payload), record_history=False)
        elif kind == "album":
            self.open_album(payload, record_history=False)
        elif kind == "artist":
            self.open_artist(payload, record_history=False)
        elif kind == "playlist":
            self.open_playlist(payload, record_history=False)

    def navigate_back(self) -> None:
        if self._nav_index <= 0:
            self._sync_nav_buttons()
            return
        self._nav_index -= 1
        self._sync_nav_buttons()
        kind, payload = self._nav_history[self._nav_index]
        self._restore_history_entry(kind, payload)

    def navigate_forward(self) -> None:
        if self._nav_index >= len(self._nav_history) - 1:
            self._sync_nav_buttons()
            return
        self._nav_index += 1
        self._sync_nav_buttons()
        kind, payload = self._nav_history[self._nav_index]
        self._restore_history_entry(kind, payload)

    def _clear_nav_selection(self) -> None:
        self._syncing_nav = True
        try:
            self._nav_list.unselect_all()
        finally:
            self._syncing_nav = False

    def _on_nav_row_selected(
        self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None
    ) -> None:
        if self._syncing_nav or row is None:
            return
        key = getattr(row, "_nav_key", None)
        if key and key != self._active_section:
            self._select_section(key, record_history=True)

    def _on_nav_row_activated(
        self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow
    ) -> None:
        if self._syncing_nav:
            return
        key = getattr(row, "_nav_key", None)
        if key:
            if (
                key != self._active_section
                or self._root_stack.get_visible_child_name() != "main"
            ):
                self._select_section(key, record_history=True)
            elif self._split_view.get_collapsed():
                self._split_view.set_show_sidebar(False)

    def _select_section(self, key: str, *, record_history: bool = True) -> None:
        self._active_section = key
        if key != "search":
            self._last_non_search_section = key
        if record_history:
            self._push_history("section", key)

        row = self._nav_rows.get(key)
        if row is not None:
            self._syncing_nav = True
            try:
                self._nav_list.select_row(row)
            finally:
                self._syncing_nav = False
        else:
            self._clear_nav_selection()

        title = _TITLE_MAP.get(key, "Cadence")
        self._content_title.set_subtitle(title)
        self._root_stack.set_visible_child_name("main")
        self._main_stack.set_visible_child_name(key)
        if self._split_view.get_collapsed():
            self._split_view.set_show_sidebar(False)

        view = self._views.get(key)
        if view is not None and hasattr(view, "ensure_loaded"):
            view.ensure_loaded()

    def open_album(self, album: Album, *, record_history: bool = True) -> None:
        self._active_section = "detail"
        self._clear_nav_selection()
        if record_history:
            self._push_history("album", album)
        self._content_title.set_subtitle(album.title or "Album")
        self._root_stack.set_visible_child_name("main")
        self._main_stack.set_visible_child_name("detail")
        if self._split_view.get_collapsed():
            self._split_view.set_show_sidebar(False)
        self._detail_view.show_album(album)

    def open_artist(self, artist: Artist, *, record_history: bool = True) -> None:
        self._active_section = "detail"
        self._clear_nav_selection()
        if record_history:
            self._push_history("artist", artist)
        self._content_title.set_subtitle(artist.name or "Artist")
        self._root_stack.set_visible_child_name("main")
        self._main_stack.set_visible_child_name("detail")
        if self._split_view.get_collapsed():
            self._split_view.set_show_sidebar(False)
        self._detail_view.show_artist(artist)

    def open_playlist(self, playlist: Playlist, *, record_history: bool = True) -> None:
        self._active_section = "detail"
        self._clear_nav_selection()
        if record_history:
            self._push_history("playlist", playlist)
        self._content_title.set_subtitle(playlist.title or "Playlist")
        self._root_stack.set_visible_child_name("main")
        self._main_stack.set_visible_child_name("detail")
        if self._split_view.get_collapsed():
            self._split_view.set_show_sidebar(False)
        self._detail_view.show_playlist(playlist)

    def show_toast(self, message: str) -> None:
        self._toast_overlay.add_toast(Adw.Toast.new(message))

    def notify_auth_expired(self) -> None:
        self._auth_banner.set_revealed(True)

    def notify_network_offline(self) -> None:
        self._offline_banner.set_revealed(True)

    def clear_status_banners(self) -> None:
        self._auth_banner.set_revealed(False)
        self._offline_banner.set_revealed(False)

    def refresh_after_auth_change(self) -> None:
        self._auth_banner.set_revealed(False)
        self._offline_banner.set_revealed(False)
        self._profile_btn.refresh_account(self._ytm_client.is_authenticated)
        for key in ("home", "explore", "liked", "playlists", "albums", "artists", "history"):
            view = self._views.get(key)
            if hasattr(view, "invalidate"):
                view.invalidate()
        cur_view = self._views.get(self._active_section)
        if cur_view is not None and hasattr(cur_view, "refresh"):
            cur_view.refresh()

    def _handle_sign_out_requested(self) -> None:
        if self._on_sign_out_cb is not None:
            self._on_sign_out_cb()
        self.show_toast("Signed out of YouTube Music")

    def show_onboarding(self) -> None:
        dlg = OnboardingDialog(
            worker_pool=self._worker_pool,
            on_authenticated=self._handle_onboarding_auth,
            on_browse_guest=lambda: self.show_toast("Browsing in guest mode"),
        )
        dlg.present(self)

    def _handle_onboarding_auth(self, creds: AuthCredentials) -> None:
        self._on_authenticated(creds)
        self.refresh_after_auth_change()
        self.show_toast("Connected to YouTube Music")

    def _on_player_track_changed(self, _player: Any, track: Track | None) -> None:
        if track is None or not track.thumbnail_url:
            self._current_palette_url = None
            self._theme_manager.apply_palette(None)
            return

        thumb = track.thumbnail_url
        self._current_palette_url = thumb

        def _extract(path: Path) -> None:
            def _apply(palette: ThemePalette) -> None:
                if self._current_palette_url == thumb:
                    self._theme_manager.apply_palette(palette)

            self._worker_pool.submit(
                extract_palette_from_file,
                path,
                on_success=_apply,
            )

        cached = self._artwork_cache.get_cached_path(thumb)
        if cached is not None:
            _extract(cached)
        else:
            self._artwork_cache.fetch(
                thumb,
                lambda path: _extract(path) if self._current_palette_url == thumb else None,
            )
