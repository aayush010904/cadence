"""Library views: Liked Songs, Playlists, Albums, Artists, History, and Offline Downloads."""

from __future__ import annotations

from typing import Any, Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gio, Gtk

from cadence.audio.player import AudioPlayer
from cadence.core.models import Album, Artist, Playlist, Track
from cadence.core.storage import Storage
from cadence.core.stream_resolver import StreamResolver
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import AuthExpiredError, NetworkOfflineError, YTMClient
from cadence.ui.artwork import ArtworkCache
from cadence.ui.dialogs.playlist_dialog import PlaylistFormDialog
from cadence.ui.dialogs.preferences import _format_bytes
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


class LibraryView(Gtk.Box):
    """Displays one of the library sections (liked, playlists, albums, artists, history, downloads)."""

    def __init__(
        self,
        *,
        section: str,
        ytm_client: YTMClient,
        storage: Storage,
        stream_resolver: StreamResolver,
        player: AudioPlayer,
        artwork_cache: ArtworkCache,
        worker_pool: WorkerPool,
        settings: Gio.Settings | None = None,
        on_open_album: Callable[[Album], None],
        on_open_artist: Callable[[Artist], None],
        on_open_playlist: Callable[[Playlist], None],
        on_open_artist_ref: ArtistOpenCallback | None = None,
        on_open_album_ref: AlbumOpenCallback | None = None,
        on_open_downloads: Callable[[], None],
        on_open_onboarding: Callable[[], None],
        on_auth_expired: Callable[[], None],
        on_network_offline: Callable[[], None],
        on_toast: Callable[[str], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self._section = section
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
        self._on_open_onboarding = on_open_onboarding
        self._on_auth_expired = on_auth_expired
        self._on_network_offline = on_network_offline
        self._on_toast = on_toast

        self._loaded = False
        self._loading = False
        self._generation = 0
        self._is_compact = False
        self._scale_factor = 1.0

        self._view_stack = Gtk.Stack()
        self._view_stack.set_vhomogeneous(False)
        self._view_stack.set_hhomogeneous(False)
        self._view_stack.set_vexpand(True)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_propagate_natural_height(False)
        scroll.set_propagate_natural_width(False)
        scroll.set_vexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(1040)
        clamp.set_margin_top(16)
        clamp.set_margin_bottom(28)
        clamp.set_margin_start(18)
        clamp.set_margin_end(18)

        self._content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        clamp.set_child(self._content_box)
        scroll.set_child(clamp)
        self._view_stack.add_named(scroll, "content")

        self._status_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._status_box.set_vexpand(True)
        self._view_stack.add_named(self._status_box, "status")

        self.append(self._view_stack)

    def set_compact(self, compact: bool) -> None:
        self._is_compact = compact

    def set_scale(self, scale_factor: float) -> None:
        self._scale_factor = max(0.85, min(1.4, float(scale_factor)))

    def ensure_loaded(self) -> None:
        if self._section == "downloads":
            self.refresh()
        elif not self._loaded and not self._loading:
            self.refresh()

    def invalidate(self) -> None:
        self._loaded = False

    def refresh(self) -> None:
        self._generation += 1
        gen = self._generation
        self._loading = True

        if self._section == "downloads":
            self._load_downloads(gen)
            return

        if not self._ytm_client.is_authenticated:
            self._loading = False
            self._show_sign_in_required()
            return

        self._show_loading()

        def _fetch() -> Any:
            if self._section == "liked":
                return self._ytm_client.get_liked_songs(limit=100)
            if self._section == "playlists":
                return self._ytm_client.get_library_playlists(limit=100)
            if self._section == "albums":
                return self._ytm_client.get_library_albums(limit=100)
            if self._section == "artists":
                return self._ytm_client.get_library_artists(limit=100)
            if self._section == "history":
                return self._ytm_client.get_history()
            return []

        def _done(data: Any) -> None:
            if gen != self._generation:
                return
            self._loading = False
            self._loaded = True
            self._render_data(data)

        def _err(exc: Exception) -> None:
            if gen != self._generation:
                return
            self._loading = False
            self._render_error(exc)

        self._worker_pool.submit(_fetch, on_success=_done, on_error=_err)

    def _clear(self) -> None:
        for box in (self._content_box, self._status_box):
            while True:
                child = box.get_first_child()
                if child is None:
                    break
                box.remove(child)

    def _show_loading(self) -> None:
        self._clear()
        self._view_stack.set_visible_child_name("content")
        art_sz = int(round((132 if self._is_compact else 152) * self._scale_factor))
        if self._section in ("playlists", "albums", "artists"):
            self._content_box.append(
                make_card_grid_skeleton(
                    count=8,
                    art_size=art_sz,
                    circular=(self._section == "artists"),
                )
            )
        else:
            self._content_box.append(make_track_list_skeleton(rows=8))

    def _show_sign_in_required(self) -> None:
        self._clear()
        self._view_stack.set_visible_child_name("status")
        status = Adw.StatusPage()
        status.set_icon_name("avatar-default-symbolic")
        status.set_title("Sign In Required")
        status.set_description(
            "Connect your YouTube Music account to view your library, Liked Songs, and History."
        )
        btn = Gtk.Button(label="Connect Account")
        btn.add_css_class("suggested-action")
        btn.add_css_class("pill")
        btn.set_halign(Gtk.Align.CENTER)
        btn.connect("clicked", lambda _b: self._on_open_onboarding())
        status.set_child(btn)
        self._status_box.append(status)

    def _build_section_header(
        self, title: str, extra_widgets: list[Gtk.Widget] | None = None
    ) -> None:
        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        lbl = Gtk.Label(label=title)
        lbl.set_xalign(0.0)
        lbl.set_hexpand(True)
        lbl.add_css_class("title-1")
        hbox.append(lbl)

        for w in extra_widgets or []:
            hbox.append(w)

        refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_btn.add_css_class("flat")
        refresh_btn.set_tooltip_text("Refresh")
        refresh_btn.connect("clicked", lambda _b: self.refresh())
        hbox.append(refresh_btn)
        self._content_box.append(hbox)

    def _load_downloads(self, gen: int) -> None:
        def _query() -> tuple[list[Track], list[Playlist], int, int]:
            tracks = self._storage.list_downloads(explicit_only=True)
            playlists = self._storage.list_downloaded_playlists()
            dl_bytes = self._storage.get_downloads_bytes()
            cache_bytes = self._storage.get_auto_cache_bytes()
            return tracks, playlists, dl_bytes, cache_bytes

        def _done(result: tuple[list[Track], list[Playlist], int, int]) -> None:
            if gen != self._generation:
                return
            self._loading = False
            self._loaded = True
            self._render_downloads(*result)

        self._worker_pool.submit(_query, on_success=_done)

    def _render_downloads(
        self,
        tracks: list[Track],
        playlists: list[Playlist],
        dl_bytes: int,
        cache_bytes: int,
    ) -> None:
        self._clear()
        self._view_stack.set_visible_child_name("content")
        play_all_btn = Gtk.Button(label="Play All")
        play_all_btn.add_css_class("suggested-action")
        play_all_btn.add_css_class("pill")
        play_all_btn.set_sensitive(bool(tracks))
        play_all_btn.connect(
            "clicked", lambda _b: self._player.play_queue(tracks, start_index=0)
        )
        self._build_section_header("Downloads", [play_all_btn])

        summary_lbl = Gtk.Label(
            label=(
                f"{len(tracks)} downloaded track(s) ({_format_bytes(dl_bytes)}) • "
                f"Auto-cache: {_format_bytes(cache_bytes)}"
            )
        )
        summary_lbl.set_xalign(0.0)
        summary_lbl.add_css_class("dimmed")
        self._content_box.append(summary_lbl)

        if playlists:
            pl_lbl = Gtk.Label(label="Offline Playlists")
            pl_lbl.set_xalign(0.0)
            pl_lbl.add_css_class("title-3")
            self._content_box.append(pl_lbl)

            flow = make_card_grid()
            for pl in playlists:
                append_media_card(
                    flow,
                    make_media_card(
                        pl,
                        artwork_cache=self._artwork_cache,
                        on_open=lambda item: self._on_open_playlist(item)
                        if isinstance(item, Playlist)
                        else None,
                        on_play=lambda item: self._player.play_queue(item.tracks, 0)
                        if isinstance(item, Playlist) and item.tracks
                        else None,
                    ),
                )
            self._content_box.append(flow)

        if not tracks:
            empty = Adw.StatusPage()
            empty.set_icon_name("folder-download-symbolic")
            empty.set_title("No Offline Downloads")
            empty.set_description(
                "Download tracks, albums, or playlists to listen without an internet connection."
            )
            self._content_box.append(empty)
            return

        self._append_tracks_listbox(tracks, refresh_on_download_change=True)

    def _render_data(self, data: Any) -> None:
        self._clear()
        self._view_stack.set_visible_child_name("content")

        if self._section == "liked":
            pl: Playlist = data
            tracks = pl.tracks
            play_btn = Gtk.Button(label="Play All")
            play_btn.add_css_class("suggested-action")
            play_btn.add_css_class("pill")
            play_btn.set_sensitive(bool(tracks))
            play_btn.connect(
                "clicked", lambda _b: self._player.play_queue(tracks, start_index=0)
            )
            self._build_section_header("Liked Songs", [play_btn])
            if not tracks:
                self._append_empty("emblem-favorite-symbolic", "No Liked Songs", "Like songs to collect them here.")
                return
            self._append_tracks_listbox(tracks)
            return

        if self._section == "history":
            tracks = data
            self._build_section_header("History")
            if not tracks:
                self._append_empty("document-open-recent-symbolic", "No Playback History", "Played tracks will appear here.")
                return
            self._append_tracks_listbox(tracks)
            return

        if self._section == "playlists":
            new_btn = Gtk.Button(label="+ New Playlist")
            new_btn.add_css_class("suggested-action")
            new_btn.add_css_class("pill")
            new_btn.connect("clicked", self._on_new_playlist_clicked)
            self._build_section_header("Playlists", [new_btn])
            playlists: list[Playlist] = data
            if not playlists:
                self._append_empty("view-list-symbolic", "No Playlists", "Create a new playlist above.")
                return
            self._append_cards_flow(playlists)
            return

        if self._section == "albums":
            self._build_section_header("Albums")
            albums: list[Album] = data
            if not albums:
                self._append_empty("media-optical-symbolic", "No Saved Albums", "Save albums to find them quickly here.")
                return
            self._append_cards_flow(albums)
            return

        if self._section == "artists":
            self._build_section_header("Artists")
            artists: list[Artist] = data
            if not artists:
                self._append_empty("avatar-default-symbolic", "No Subscribed Artists", "Subscribe to artists to see them here.")
                return
            self._append_cards_flow(artists)

    def _append_empty(self, icon: str, title: str, desc: str) -> None:
        empty = Adw.StatusPage()
        empty.set_icon_name(icon)
        empty.set_title(title)
        empty.set_description(desc)
        self._content_box.append(empty)

    def _append_tracks_listbox(
        self, tracks: list[Track], *, refresh_on_download_change: bool = False
    ) -> None:
        listbox = Gtk.ListBox()
        listbox.add_css_class("cadence-track-list")
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        listbox.set_activate_on_single_click(True)
        listbox.connect(
            "row-activated",
            lambda _lb, r: self._player.play_queue(
                tracks,
                start_index=tracks.index(r._track)  # type: ignore[attr-defined]
                if getattr(r, "_track", None) in tracks
                else 0,
            ),
        )
        downloaded_ids = self._storage.get_downloaded_video_ids()
        for idx, track in enumerate(tracks):
            row = make_track_row(
                track,
                index=idx,
                artwork_cache=self._artwork_cache,
                storage=self._storage,
                ytm_client=self._ytm_client,
                stream_resolver=self._stream_resolver,
                player=self._player,
                worker_pool=self._worker_pool,
                settings=self._settings,
                downloaded_ids=downloaded_ids,
                on_play=lambda t, lst=tracks: self._player.play_queue(
                    lst, start_index=lst.index(t) if t in lst else 0
                ),
                on_open_album=self._on_open_album,
                on_open_artist_ref=self._on_open_artist_ref,
                on_open_album_ref=self._on_open_album_ref,
                on_auth_expired=self._on_auth_expired,
                on_toast=self._on_toast,
                on_download_changed=(
                    (lambda _t: self.refresh()) if refresh_on_download_change else None
                ),
            )
            listbox.append(row)
        self._content_box.append(listbox)

    def _append_cards_flow(self, items: list[Album] | list[Artist] | list[Playlist]) -> None:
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
                    art_size=art_sz,
                ),
            )
        self._content_box.append(flow)

    def _play_item(self, item: Track | Album | Playlist | Artist) -> None:
        if isinstance(item, Album):
            self._worker_pool.submit(
                self._ytm_client.get_album,
                item.browse_id,
                on_success=lambda alb: (
                    self._player.play_queue(alb.tracks, 0)
                    if alb.tracks
                    else self._on_toast("Album has no playable tracks")
                ),
                on_error=lambda exc: self._on_toast(
                    friendly_error_message(exc, context="playback")
                ),
            )
        elif isinstance(item, Playlist):
            self._worker_pool.submit(
                self._ytm_client.get_playlist,
                item.playlist_id,
                on_success=lambda pl: (
                    self._player.play_queue(pl.tracks, 0)
                    if pl.tracks
                    else self._on_toast("Playlist has no playable tracks")
                ),
                on_error=lambda exc: self._on_toast(
                    friendly_error_message(exc, context="playback")
                ),
            )

    def _open_item(self, item: Track | Album | Playlist | Artist) -> None:
        if isinstance(item, Album):
            self._on_open_album(item)
        elif isinstance(item, Artist):
            self._on_open_artist(item)
        elif isinstance(item, Playlist):
            self._on_open_playlist(item)

    def _on_new_playlist_clicked(self, _btn: Gtk.Button) -> None:
        def _submit(title: str, desc: str, privacy: str) -> None:
            def _done(_pid: str) -> None:
                self._on_toast(f"Created playlist '{title}'")
                self.refresh()

            def _err(exc: Exception) -> None:
                if isinstance(exc, AuthExpiredError):
                    self._on_auth_expired()
                else:
                    self._on_toast(friendly_error_message(exc, context="playlist"))

            self._worker_pool.submit(
                self._ytm_client.create_playlist,
                title,
                description=desc,
                privacy_status=privacy,
                on_success=_done,
                on_error=_err,
            )

        dlg = PlaylistFormDialog(on_submit=_submit)
        root = self.get_root()
        dlg.present(root if isinstance(root, Gtk.Widget) else self)

    def _render_error(self, exc: Exception) -> None:
        self._clear()
        self._view_stack.set_visible_child_name("status")
        status = Adw.StatusPage()
        if isinstance(exc, NetworkOfflineError):
            self._on_network_offline()
            status.set_icon_name("network-offline-symbolic")
            status.set_title("You're Offline")
            status.set_description(
                "This library view requires an internet connection. Your Downloads remain available offline."
            )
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
            status.set_description("Reconnect your YouTube Music account to access your library.")
            btn = Gtk.Button(label="Reconnect Account")
            btn.add_css_class("suggested-action")
            btn.add_css_class("pill")
            btn.set_halign(Gtk.Align.CENTER)
            btn.connect("clicked", lambda _b: self._on_open_onboarding())
            status.set_child(btn)
        else:
            status.set_icon_name("dialog-error-symbolic")
            status.set_title("Could Not Load Library")
            status.set_description(friendly_error_message(exc, context="library"))
            retry = Gtk.Button(label="Retry")
            retry.add_css_class("pill")
            retry.add_css_class("suggested-action")
            retry.set_halign(Gtk.Align.CENTER)
            retry.connect("clicked", lambda _b: self.refresh())
            status.set_child(retry)
        self._status_box.append(status)
