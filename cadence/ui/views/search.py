"""Debounced Search view with borderless pill search bar and category filter chips."""

from __future__ import annotations

import logging
from typing import Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gio, GLib, Gtk

from cadence.audio.player import AudioPlayer
from cadence.core.models import Album, Artist, Playlist, SearchResults, Track
from cadence.core.storage import Storage
from cadence.core.stream_resolver import StreamResolver
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import AuthExpiredError, NetworkOfflineError, YTMClient
from cadence.ui.artwork import ArtworkCache
from cadence.ui.errors import friendly_error_message
from cadence.ui.skeletons import make_card_grid_skeleton, make_track_list_skeleton
from cadence.ui.views.detail import (
    AlbumOpenCallback,
    ArtistOpenCallback,
    append_media_card,
    make_card_grid,
    make_media_card,
    make_track_row,
)

logger = logging.getLogger("cadence.ui.search")

_FILTERS: list[tuple[str | None, str]] = [
    (None, "All"),
    ("songs", "Songs"),
    ("albums", "Albums"),
    ("artists", "Artists"),
    ("playlists", "Playlists"),
]


class SearchView(Gtk.Box):
    """Search YouTube Music catalog with debounced entry and filter chips."""

    def __init__(
        self,
        *,
        ytm_client: YTMClient,
        storage: Storage,
        stream_resolver: StreamResolver,
        player: AudioPlayer,
        artwork_cache: ArtworkCache,
        worker_pool: WorkerPool,
        settings: Gio.Settings | None = None,
        search_entry: Gtk.SearchEntry | None = None,
        on_open_album: Callable[[Album], None],
        on_open_artist: Callable[[Artist], None],
        on_open_playlist: Callable[[Playlist], None],
        on_open_artist_ref: ArtistOpenCallback | None = None,
        on_open_album_ref: AlbumOpenCallback | None = None,
        on_open_downloads: Callable[[], None],
        on_auth_expired: Callable[[], None],
        on_network_offline: Callable[[], None],
        on_toast: Callable[[str], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_hexpand(True)
        self.set_vexpand(True)

        self._ytm_client = ytm_client
        self._storage = storage
        self._stream_resolver = stream_resolver
        self._player = player
        self._artwork_cache = artwork_cache
        self._worker_pool = worker_pool
        self._settings = settings
        self._on_open_album = on_open_album
        self._on_open_artist = on_open_artist
        self._on_open_playlist = on_open_playlist
        self._on_open_artist_ref = on_open_artist_ref
        self._on_open_album_ref = on_open_album_ref
        self._on_open_downloads = on_open_downloads
        self._on_auth_expired = on_auth_expired
        self._on_network_offline = on_network_offline
        self._on_toast = on_toast

        self._active_filter: str | None = None
        self._debounce_id: int | None = None
        self._focus_idle_id: int | None = None
        self._generation = 0
        self._last_executed_key: tuple[str, str | None] | None = None
        self._syncing_chips = False
        self._filter_buttons: list[tuple[str | None, Gtk.ToggleButton]] = []
        self._is_compact = False
        self._scale_factor = 1.0
        self._external_entry = search_entry

        self._build_ui()
        self._show_initial_prompt()
        self.connect("unmap", self._on_unmap)

    def _build_ui(self) -> None:
        top_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        top_box.set_margin_top(14)
        top_box.set_margin_bottom(6)
        top_box.set_margin_start(22)
        top_box.set_margin_end(22)

        clamp_top = Adw.Clamp()
        clamp_top.set_maximum_size(1020)
        top_inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)

        if self._external_entry is not None:
            self._search_entry = self._external_entry
            self._search_entry.connect("changed", self._on_search_changed)
            self._search_entry.connect("activate", lambda _e: self._execute_search(force=True))
        else:
            entry_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self._search_entry = Gtk.SearchEntry()
            self._search_entry.set_hexpand(True)
            self._search_entry.set_placeholder_text("Search songs, albums, artists, playlists…")
            self._search_entry.add_css_class("cadence-search-entry")
            self._search_entry.connect("changed", self._on_search_changed)
            self._search_entry.connect("activate", lambda _e: self._execute_search(force=True))
            entry_row.append(self._search_entry)
            top_inner.append(entry_row)

        chips_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        chips_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        chips_box.set_halign(Gtk.Align.START)
        chips_box.set_hexpand(True)
        for fval, flabel in _FILTERS:
            btn = Gtk.ToggleButton(label=flabel)
            btn.add_css_class("pill")
            btn.add_css_class("cadence-filter-chip")
            btn.set_active(fval is None)
            btn.connect("toggled", self._on_chip_toggled, fval)
            chips_box.append(btn)
            self._filter_buttons.append((fval, btn))
        chips_row.append(chips_box)

        self._loading_spinner = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner()
        self._loading_spinner.set_size_request(18, 18)
        self._loading_spinner.set_valign(Gtk.Align.CENTER)
        self._loading_spinner.set_visible(False)
        chips_row.append(self._loading_spinner)
        top_inner.append(chips_row)

        clamp_top.set_child(top_inner)
        top_box.append(clamp_top)
        self.append(top_box)

        self._results_stack = Gtk.Stack()
        self._results_stack.set_vhomogeneous(False)
        self._results_stack.set_hhomogeneous(False)
        self._results_stack.set_vexpand(True)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_propagate_natural_height(False)
        scroll.set_propagate_natural_width(False)
        scroll.set_vexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(1020)
        clamp.set_margin_top(12)
        clamp.set_margin_bottom(28)
        clamp.set_margin_start(22)
        clamp.set_margin_end(22)

        self._results_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        clamp.set_child(self._results_box)
        scroll.set_child(clamp)
        self._results_stack.add_named(scroll, "content")

        self._status_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._status_box.set_vexpand(True)
        self._results_stack.add_named(self._status_box, "status")

        self.append(self._results_stack)

    def _on_unmap(self, _widget: Gtk.Widget) -> None:
        if self._focus_idle_id is not None:
            GLib.source_remove(self._focus_idle_id)
            self._focus_idle_id = None

    def focus_entry(self) -> None:
        if self._focus_idle_id is not None:
            return

        def _focus_once() -> bool:
            self._focus_idle_id = None
            if self._search_entry.get_root() is not None and self._search_entry.is_visible():
                self._search_entry.grab_focus()
            return False

        self._focus_idle_id = GLib.idle_add(_focus_once)

    def set_query(self, query: str, *, execute: bool = True) -> None:
        """Populate the search entry from external triggers (header search pill or mood chips)."""
        self._search_entry.set_text(query)
        self._search_entry.set_position(-1)
        if execute and query.strip():
            self._execute_search(force=True)

    def set_compact(self, compact: bool) -> None:
        self._is_compact = compact

    def set_scale(self, scale_factor: float) -> None:
        self._scale_factor = max(0.85, min(1.4, float(scale_factor)))

    def _clear_results(self) -> None:
        for box in (self._results_box, self._status_box):
            while True:
                child = box.get_first_child()
                if child is None:
                    break
                box.remove(child)

    def _show_initial_prompt(self) -> None:
        self._clear_results()
        self._results_stack.set_visible_child_name("status")
        status = Adw.StatusPage()
        status.set_icon_name("system-search-symbolic")
        status.set_title("Search YouTube Music")
        status.set_description("Find songs, albums, artists, and playlists.")
        self._status_box.append(status)

    def _on_chip_toggled(self, toggled_btn: Gtk.ToggleButton, filter_val: str | None) -> None:
        if self._syncing_chips:
            return
        self._syncing_chips = True
        try:
            for fval, btn in self._filter_buttons:
                btn.set_active(btn is toggled_btn)
            self._active_filter = filter_val
        finally:
            self._syncing_chips = False
        if self._search_entry.get_text().strip():
            self._execute_search(force=True)

    def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        if self._debounce_id is not None:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = None

        query = self._search_entry.get_text().strip()
        if not query:
            self._generation += 1
            self._last_executed_key = None
            self._worker_pool.cancel_key_generation("search-query")
            self._set_loading_indicator(False)
            self._show_initial_prompt()
            return

        if (query, self._active_filter) == self._last_executed_key:
            return

        if self._results_stack.get_visible_child_name() == "status":
            self._show_loading_skeletons()
            self._set_loading_indicator(True)

        def _fire() -> bool:
            self._debounce_id = None
            self._execute_search(force=False)
            return False

        self._debounce_id = GLib.timeout_add(200, _fire)

    def _execute_search(self, *, force: bool = False) -> None:
        if self._debounce_id is not None:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = None

        query = self._search_entry.get_text().strip()
        if not query:
            self._last_executed_key = None
            self._show_initial_prompt()
            return

        filter_type = self._active_filter
        key = (query, filter_type)
        if not force and key == self._last_executed_key:
            return

        self._last_executed_key = key
        self._generation += 1
        gen = self._generation
        self._worker_pool.cancel_key_generation("search-query")
        logger.debug("Executing search query=%r filter=%r gen=%d", query, filter_type, gen)

        self._set_loading_indicator(True)
        self._show_loading_skeletons()

        def _done(results: SearchResults) -> None:
            if gen != self._generation:
                return
            self._set_loading_indicator(False)
            self._render_results(query, results)

        def _err(exc: Exception) -> None:
            if gen != self._generation:
                return
            self._set_loading_indicator(False)
            logger.warning("Search failed for %r: %s", query, exc)
            self._render_error(exc)

        self._worker_pool.submit(
            self._ytm_client.search,
            query,
            filter_type=filter_type,
            on_success=_done,
            on_error=_err,
            cancel_key="search-query",
        )

    def _set_loading_indicator(self, spinning: bool) -> None:
        if hasattr(self._loading_spinner, "set_spinning"):
            self._loading_spinner.set_spinning(spinning)
        self._loading_spinner.set_visible(spinning)

    def _show_loading_skeletons(self) -> None:
        self._clear_results()
        self._results_stack.set_visible_child_name("content")
        art_sz = int(round((132 if self._is_compact else 152) * self._scale_factor))
        if self._active_filter in (None, "songs"):
            self._results_box.append(make_track_list_skeleton(rows=5))
        if self._active_filter != "songs":
            self._results_box.append(
                make_card_grid_skeleton(
                    count=6,
                    art_size=art_sz,
                    circular=(self._active_filter == "artists"),
                )
            )

    def _render_results(self, query: str, results: SearchResults) -> None:
        self._clear_results()
        if not (results.songs or results.albums or results.artists or results.playlists):
            self._results_stack.set_visible_child_name("status")
            empty = Adw.StatusPage()
            empty.set_icon_name("system-search-symbolic")
            empty.set_title("No Results Found")
            empty.set_description(
                f"Nothing matched '{query}'. Check the spelling or try a different filter."
            )
            self._status_box.append(empty)
            return
        self._results_stack.set_visible_child_name("content")

        if results.songs:
            lbl = Gtk.Label(label="Songs")
            lbl.set_xalign(0.0)
            lbl.add_css_class("title-3")
            self._results_box.append(lbl)

            listbox = Gtk.ListBox()
            listbox.add_css_class("cadence-track-list")
            listbox.set_selection_mode(Gtk.SelectionMode.NONE)
            listbox.set_activate_on_single_click(True)
            listbox.connect(
                "row-activated",
                lambda _lb, r: self._player.play_track(r._track)  # type: ignore[attr-defined]
                if getattr(r, "_track", None) is not None
                else None,
            )
            downloaded_ids = self._storage.get_downloaded_video_ids()
            for track in results.songs:
                row = make_track_row(
                    track,
                    artwork_cache=self._artwork_cache,
                    storage=self._storage,
                    ytm_client=self._ytm_client,
                    stream_resolver=self._stream_resolver,
                    player=self._player,
                    worker_pool=self._worker_pool,
                    settings=self._settings,
                    downloaded_ids=downloaded_ids,
                    on_play=lambda t: self._player.play_track(t),
                    on_open_album=self._on_open_album,
                    on_open_artist_ref=self._on_open_artist_ref,
                    on_open_album_ref=self._on_open_album_ref,
                    on_auth_expired=self._on_auth_expired,
                    on_toast=self._on_toast,
                )
                listbox.append(row)
            self._results_box.append(listbox)

        for heading, items in (
            ("Albums", results.albums),
            ("Artists", results.artists),
            ("Playlists", results.playlists),
        ):
            if not items:
                continue
            lbl = Gtk.Label(label=heading)
            lbl.set_xalign(0.0)
            lbl.add_css_class("title-3")
            self._results_box.append(lbl)

            flow = make_card_grid()
            art_sz = int(round((132 if self._is_compact else 152) * self._scale_factor))
            for item in items:
                append_media_card(
                    flow,
                    make_media_card(
                        item,
                        artwork_cache=self._artwork_cache,
                        on_open=self._open_item,
                        on_play=self._play_item,
                        on_open_artist_ref=self._on_open_artist_ref,
                        on_warm_track=self._player.warm_track,
                        art_size=art_sz,
                    ),
                )
            self._results_box.append(flow)

    def _open_item(self, item: Track | Album | Playlist | Artist) -> None:
        if isinstance(item, Album):
            self._on_open_album(item)
        elif isinstance(item, Artist):
            self._on_open_artist(item)
        elif isinstance(item, Playlist):
            self._on_open_playlist(item)
        elif isinstance(item, Track):
            self._player.play_track(item)

    def _play_item(self, item: Track | Album | Playlist | Artist) -> None:
        if isinstance(item, Track):
            self._player.play_track(item)
        elif isinstance(item, Album):
            self._worker_pool.submit(
                self._ytm_client.get_album,
                item.browse_id,
                on_success=lambda alb: self._player.play_queue(alb.tracks, 0)
                if alb.tracks
                else None,
            )
        elif isinstance(item, Playlist):
            self._worker_pool.submit(
                self._ytm_client.get_playlist,
                item.playlist_id,
                on_success=lambda pl: self._player.play_queue(pl.tracks, 0)
                if pl.tracks
                else None,
            )

    def _render_error(self, exc: Exception) -> None:
        self._clear_results()
        self._results_stack.set_visible_child_name("status")
        status = Adw.StatusPage()
        if isinstance(exc, NetworkOfflineError):
            self._on_network_offline()
            status.set_icon_name("network-offline-symbolic")
            status.set_title("You're Offline")
            status.set_description("Search requires an internet connection.")
            dl_btn = Gtk.Button(label="Open Downloads")
            dl_btn.add_css_class("suggested-action")
            dl_btn.add_css_class("pill")
            dl_btn.set_halign(Gtk.Align.CENTER)
            dl_btn.connect("clicked", lambda _b: self._on_open_downloads())
            status.set_child(dl_btn)
        elif isinstance(exc, AuthExpiredError):
            self._on_auth_expired()
            status.set_icon_name("dialog-password-symbolic")
            status.set_title("Session Expired")
            status.set_description("Reconnect your YouTube Music account and retry.")
        else:
            status.set_icon_name("dialog-error-symbolic")
            status.set_title("Search Failed")
            status.set_description(friendly_error_message(exc, context="search"))
            retry_btn = Gtk.Button(label="Retry")
            retry_btn.add_css_class("pill")
            retry_btn.add_css_class("suggested-action")
            retry_btn.set_halign(Gtk.Align.CENTER)
            retry_btn.connect("clicked", lambda _b: self._execute_search(force=True))
            status.set_child(retry_btn)
        self._status_box.append(status)
