"""Main Cadence application window with window controls, back nav, resizable panels, and expandable Now Playing."""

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
    ("search", "Search", "system-search-symbolic"),
]

_NAV_LIBRARY: list[tuple[str, str, str]] = [
    ("liked", "Liked Songs", "emblem-favorite-symbolic"),
    ("playlists", "Playlists", "view-list-symbolic"),
    ("albums", "Albums", "media-optical-symbolic"),
    ("artists", "Artists", "avatar-default-symbolic"),
    ("history", "History", "document-open-recent-symbolic"),
    ("downloads", "Downloads", "folder-download-symbolic"),
]

_TITLE_MAP: dict[str, str] = {k: lbl for k, lbl, _ in (_NAV_BROWSE + _NAV_LIBRARY)}


class CadenceWindow(Adw.ApplicationWindow):
    """Main Libadwaita window with resizable side panels, back history, and expandable Now Playing."""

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
        self.set_default_size(1220, 780)
        self.set_size_request(520, 480)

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
        self._nav_history: list[tuple[str, Any]] = []
        self._nav_index: int = -1
        self._nav_rows: dict[str, Gtk.ListBoxRow] = {}
        self._views: dict[str, Any] = {}
        self._syncing_nav = False
        self._current_palette_url: str | None = None

        self._theme_manager.attach_window(self)
        self._build_ui()
        self._connect_signals()
        self._select_section("home", record_history=True)

    def _build_ui(self) -> None:
        self._toast_overlay = Adw.ToastOverlay()

        # Root stack toggles smoothly between Main Browse View and Expandable Now Playing View
        self._root_stack = Gtk.Stack()
        self._root_stack.set_hhomogeneous(False)
        self._root_stack.set_vhomogeneous(False)
        self._root_stack.set_transition_type(Gtk.StackTransitionType.SLIDE_UP_DOWN)
        self._root_stack.set_transition_duration(260)

        # --- Page 1: Main Browse Layout ---
        outer_toolbar = Adw.ToolbarView()

        # Unified Top HeaderBar respecting GNOME desktop window controls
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

        self._content_title = Adw.WindowTitle.new("Cadence", "Home")
        top_header.set_title_widget(self._content_title)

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

        search_shortcut_btn = Gtk.Button.new_from_icon_name("system-search-symbolic")
        search_shortcut_btn.set_tooltip_text("Search (Ctrl+K)")
        search_shortcut_btn.connect("clicked", lambda _b: self._select_section("search"))
        top_header.pack_end(search_shortcut_btn)

        outer_toolbar.add_top_bar(top_header)

        # Compact Bottom PlayerBar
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
            on_toast=self.show_toast,
        )
        outer_toolbar.add_bottom_bar(self._player_bar)

        # --- Responsive Split Layout: [Sidebar (Adw.OverlaySplitView)] | [Main Content | Queue/Lyrics] ---
        self._split_view = Adw.OverlaySplitView()
        self._split_view.set_min_sidebar_width(180)
        self._split_view.set_max_sidebar_width(240)
        self._split_view.set_sidebar_width_fraction(0.22)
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
        self._nav_list.add_css_class("navigation-sidebar")
        self._nav_list.connect("row-selected", self._on_nav_row_selected)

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

        # Inner Resizable Paned: [Main Content] | [Right Queue & Lyrics Pane]
        self._right_paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self._right_paned.set_wide_handle(True)
        self._right_paned.set_resize_start_child(True)
        self._right_paned.set_shrink_start_child(True)
        self._right_paned.set_resize_end_child(False)
        self._right_paned.set_shrink_end_child(False)
        self._right_paned.set_position(720)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        content_box.set_size_request(280, -1)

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
        self._main_stack.set_vexpand(True)
        self._populate_views()
        content_box.append(self._main_stack)

        self._right_paned.set_start_child(content_box)

        self._queue_lyrics_pane = QueueLyricsPane(
            player=self._player,
            lyrics_service=self._lyrics_service,
            artwork_cache=self._artwork_cache,
            worker_pool=self._worker_pool,
            settings=self._settings,
            on_toast=self.show_toast,
        )
        self._queue_lyrics_pane.add_css_class("cadence-side-pane")
        self._queue_lyrics_pane.set_size_request(220, -1)
        self._right_paned.set_end_child(self._queue_lyrics_pane)

        self._split_view.set_content(self._right_paned)
        outer_toolbar.set_content(self._split_view)

        self._root_stack.add_named(outer_toolbar, "main")

        # --- Page 2: Expandable Metrolist-Inspired Now Playing View ---
        self._now_playing_view = NowPlayingView(
            player=self._player,
            lyrics_service=self._lyrics_service,
            artwork_cache=self._artwork_cache,
            worker_pool=self._worker_pool,
            settings=self._settings,
            on_collapse=self.collapse_now_playing,
            on_toggle_fullscreen=self.toggle_fullscreen,
            ytm_client=self._ytm_client,
            storage=self._storage,
            stream_resolver=self._stream_resolver,
            on_toast=self.show_toast,
        )
        self._root_stack.add_named(self._now_playing_view, "now-playing")
        self._root_stack.set_visible_child_name("main")

        self._toast_overlay.set_child(self._root_stack)
        self.set_content(self._toast_overlay)

        # Window actions & keyboard shortcuts (Alt+Left Back, Escape collapses Now Playing)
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

        # Adaptive Breakpoint (< 760sp hides sidebars cleanly; user can re-open via toggles)
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 760sp"))
        bp.connect("apply", self._on_compact_apply)
        bp.connect("unapply", self._on_compact_unapply)
        self.add_breakpoint(bp)

    def _on_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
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
        if keyval == Gdk.KEY_Left and (state & Gdk.ModifierType.ALT_MASK):
            self.navigate_back()
            return True
        if keyval == Gdk.KEY_Right and (state & Gdk.ModifierType.ALT_MASK):
            self.navigate_forward()
            return True
        if keyval == Gdk.KEY_F9:
            self._split_view.set_show_sidebar(not self._split_view.get_show_sidebar())
            return True
        if (state & Gdk.ModifierType.CONTROL_MASK) and keyval in (
            Gdk.KEY_k,
            Gdk.KEY_K,
            Gdk.KEY_f,
            Gdk.KEY_F,
        ):
            self._select_section("search", record_history=True)
            return True
        if (state & Gdk.ModifierType.CONTROL_MASK) and keyval in (Gdk.KEY_n, Gdk.KEY_N):
            if self._root_stack.get_visible_child_name() == "now-playing":
                self.collapse_now_playing()
            else:
                self.expand_now_playing()
            return True
        if keyval == Gdk.KEY_space and not (
            state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK)
        ):
            focus = self.get_focus()
            if not isinstance(focus, (Gtk.Editable, Gtk.TextView, Gtk.SearchEntry, Gtk.Text)):
                self._player.toggle_play_pause()
                return True
        return False

    def toggle_fullscreen(self) -> None:
        """Toggle window fullscreen mode."""
        if self.is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()

    def expand_now_playing(self) -> None:
        """Expand the full-window Apple Music / BitChord-style Now Playing view."""
        self._root_stack.set_visible_child_name("now-playing")

    def collapse_now_playing(self) -> None:
        """Collapse back to the main library view + compact bottom player bar."""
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
            on_open_downloads=lambda: self._select_section("downloads"),
            on_auth_expired=self.notify_auth_expired,
            on_network_offline=self.notify_network_offline,
            on_toast=self.show_toast,
        )

        home_view = HomeView(mode="home", **common)
        explore_view = HomeView(mode="explore", **common)
        search_view = SearchView(
            storage=self._storage,
            stream_resolver=self._stream_resolver,
            settings=self._settings,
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
            lambda _p, msg: self.show_toast(friendly_error_message(RuntimeError(msg), context="playback")),
        )

    def _on_player_bar_toggle_pane(self, show: bool) -> None:
        self._queue_lyrics_pane.set_visible(show)

    def _on_player_bar_open_lyrics(self) -> None:
        self._queue_lyrics_pane.show_lyrics_tab()
        self._queue_lyrics_pane.set_visible(True)

    def _on_player_bar_open_queue(self) -> None:
        self._queue_lyrics_pane.show_queue_tab()
        self._queue_lyrics_pane.set_visible(True)

    def _on_compact_apply(self, _bp: Adw.Breakpoint) -> None:
        self._split_view.set_collapsed(True)
        self._queue_lyrics_pane.set_visible(False)
        self._player_bar.set_compact(True)
        self._player_bar.sync_pane_state(False, self._queue_lyrics_pane.get_visible_tab())
        self._now_playing_view.set_compact(True)

    def _on_compact_unapply(self, _bp: Adw.Breakpoint) -> None:
        self._split_view.set_collapsed(False)
        self._player_bar.set_compact(False)
        self._now_playing_view.set_compact(False)

    # ------------------------------------------------------------------
    # Navigation & History Stack
    # ------------------------------------------------------------------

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
        """Step backward in navigation history."""
        if self._nav_index <= 0:
            self._sync_nav_buttons()
            return
        self._nav_index -= 1
        self._sync_nav_buttons()
        kind, payload = self._nav_history[self._nav_index]
        self._restore_history_entry(kind, payload)

    def navigate_forward(self) -> None:
        """Step forward in navigation history."""
        if self._nav_index >= len(self._nav_history) - 1:
            self._sync_nav_buttons()
            return
        self._nav_index += 1
        self._sync_nav_buttons()
        kind, payload = self._nav_history[self._nav_index]
        self._restore_history_entry(kind, payload)

    def _on_nav_row_selected(
        self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None
    ) -> None:
        if self._syncing_nav or row is None:
            return
        key = getattr(row, "_nav_key", None)
        if key:
            self._select_section(key, record_history=True)

    def _select_section(self, key: str, *, record_history: bool = True) -> None:
        self._active_section = key
        if record_history:
            self._push_history("section", key)

        row = self._nav_rows.get(key)
        if row is not None:
            self._syncing_nav = True
            try:
                self._nav_list.select_row(row)
            finally:
                self._syncing_nav = False

        title = _TITLE_MAP.get(key, "Cadence")
        self._content_title.set_subtitle(title)
        self._root_stack.set_visible_child_name("main")
        self._main_stack.set_visible_child_name(key)
        if self._split_view.get_collapsed():
            self._split_view.set_show_sidebar(False)

        view = self._views.get(key)
        if view is not None and hasattr(view, "ensure_loaded"):
            view.ensure_loaded()
        if key == "search" and isinstance(view, SearchView):
            view.focus_entry()

    def open_album(self, album: Album, *, record_history: bool = True) -> None:
        self._active_section = "detail"
        if record_history:
            self._push_history("album", album)
        self._content_title.set_subtitle(album.title or "Album")
        self._root_stack.set_visible_child_name("main")
        self._main_stack.set_visible_child_name("detail")
        self._detail_view.show_album(album)

    def open_artist(self, artist: Artist, *, record_history: bool = True) -> None:
        self._active_section = "detail"
        if record_history:
            self._push_history("artist", artist)
        self._content_title.set_subtitle(artist.name or "Artist")
        self._root_stack.set_visible_child_name("main")
        self._main_stack.set_visible_child_name("detail")
        self._detail_view.show_artist(artist)

    def open_playlist(self, playlist: Playlist, *, record_history: bool = True) -> None:
        self._active_section = "detail"
        if record_history:
            self._push_history("playlist", playlist)
        self._content_title.set_subtitle(playlist.title or "Playlist")
        self._root_stack.set_visible_child_name("main")
        self._main_stack.set_visible_child_name("detail")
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
