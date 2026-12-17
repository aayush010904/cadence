"""Home & Explore feed views with artwork shelves and skeleton placeholders."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gtk

from cadence.audio.player import AudioPlayer
from cadence.core.models import Album, Artist, Playlist, Shelf, Track
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import AuthExpiredError, NetworkOfflineError, YTMClient
from cadence.ui.artwork import ArtworkCache
from cadence.ui.errors import friendly_error_message
from cadence.ui.views.detail import make_media_card


class HomeView(Gtk.Box):
    """Displays Home or Explore shelves with loading skeletons and offline fallback."""

    def __init__(
        self,
        *,
        mode: str = "home",
        ytm_client: YTMClient,
        player: AudioPlayer,
        artwork_cache: ArtworkCache,
        worker_pool: WorkerPool,
        on_open_album: Callable[[Album], None],
        on_open_artist: Callable[[Artist], None],
        on_open_playlist: Callable[[Playlist], None],
        on_open_downloads: Callable[[], None],
        on_auth_expired: Callable[[], None],
        on_network_offline: Callable[[], None],
        on_toast: Callable[[str], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self._mode = mode
        self._ytm_client = ytm_client
        self._player = player
        self._artwork_cache = artwork_cache
        self._worker_pool = worker_pool
        self._on_open_album = on_open_album
        self._on_open_artist = on_open_artist
        self._on_open_playlist = on_open_playlist
        self._on_open_downloads = on_open_downloads
        self._on_auth_expired = on_auth_expired
        self._on_network_offline = on_network_offline
        self._on_toast = on_toast

        self._loaded = False
        self._loading = False
        self._generation = 0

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
        clamp.set_maximum_size(1100)
        clamp.set_margin_top(16)
        clamp.set_margin_bottom(28)
        clamp.set_margin_start(18)
        clamp.set_margin_end(18)

        self._content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)
        clamp.set_child(self._content_box)
        scroll.set_child(clamp)
        self._view_stack.add_named(scroll, "content")

        self._status_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._status_box.set_vexpand(True)
        self._view_stack.add_named(self._status_box, "status")

        self.append(self._view_stack)

    def ensure_loaded(self) -> None:
        if not self._loaded and not self._loading:
            self.refresh()

    def invalidate(self) -> None:
        """Mark feed stale so next visit fetches fresh authenticated/guest data."""
        self._loaded = False
        self._loading = False
        self._generation += 1

    def refresh(self) -> None:
        self._generation += 1
        gen = self._generation
        self._loading = True
        self._show_skeletons()

        fetch_fn = (
            self._ytm_client.get_explore
            if self._mode == "explore"
            else lambda: self._ytm_client.get_home(limit=8)
        )

        def _done(shelves: list[Shelf]) -> None:
            if gen != self._generation:
                return
            self._loading = False
            self._loaded = True
            self._render_shelves(shelves)

        def _err(exc: Exception) -> None:
            if gen != self._generation:
                return
            self._loading = False
            self._render_error(exc)

        self._worker_pool.submit(fetch_fn, on_success=_done, on_error=_err)

    def _clear(self) -> None:
        for box in (self._content_box, self._status_box):
            while True:
                child = box.get_first_child()
                if child is None:
                    break
                box.remove(child)

    def _show_skeletons(self) -> None:
        self._clear()
        self._view_stack.set_visible_child_name("content")
        for _ in range(3):
            title_skel = Gtk.Box()
            title_skel.set_size_request(180, 22)
            title_skel.set_halign(Gtk.Align.START)
            title_skel.add_css_class("skeleton-box")
            self._content_box.append(title_skel)

            h_scroll = Gtk.ScrolledWindow()
            h_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
            h_scroll.set_propagate_natural_width(False)
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            for _card in range(5):
                card_skel = Gtk.Box()
                card_skel.set_size_request(156, 196)
                card_skel.add_css_class("skeleton-box")
                row.append(card_skel)
            h_scroll.set_child(row)
            self._content_box.append(h_scroll)

    def _render_shelves(self, shelves: list[Shelf]) -> None:
        self._clear()

        if not shelves:
            self._view_stack.set_visible_child_name("status")
            empty = Adw.StatusPage()
            empty.set_icon_name("audio-x-generic-symbolic")
            empty.set_title("Nothing to Show Yet")
            empty.set_description("Try refreshing or searching for your favorite artists.")
            retry_btn = Gtk.Button(label="Refresh")
            retry_btn.add_css_class("pill")
            retry_btn.set_halign(Gtk.Align.CENTER)
            retry_btn.connect("clicked", lambda _b: self.refresh())
            empty.set_child(retry_btn)
            self._status_box.append(empty)
            return

        self._view_stack.set_visible_child_name("content")
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title_lbl = Gtk.Label(
            label="Explore" if self._mode == "explore" else "Home"
        )
        title_lbl.set_xalign(0.0)
        title_lbl.set_hexpand(True)
        title_lbl.add_css_class("title-1")
        header.append(title_lbl)

        refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_btn.add_css_class("flat")
        refresh_btn.set_tooltip_text("Refresh")
        refresh_btn.connect("clicked", lambda _b: self.refresh())
        header.append(refresh_btn)
        self._content_box.append(header)

        for shelf in shelves:
            if not shelf.items:
                continue
            section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            s_lbl = Gtk.Label(label=shelf.title or "Featured")
            s_lbl.set_xalign(0.0)
            s_lbl.add_css_class("title-3")
            section.append(s_lbl)

            h_scroll = Gtk.ScrolledWindow()
            h_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
            cards_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)

            for item in shelf.items:
                card = make_media_card(
                    item,
                    artwork_cache=self._artwork_cache,
                    on_open=self._handle_item_open,
                    on_play=self._handle_item_play,
                )
                cards_row.append(card)

            h_scroll.set_child(cards_row)
            section.append(h_scroll)
            self._content_box.append(section)

    def _render_error(self, exc: Exception) -> None:
        self._clear()
        self._view_stack.set_visible_child_name("status")
        status = Adw.StatusPage()
        if isinstance(exc, NetworkOfflineError):
            self._on_network_offline()
            status.set_icon_name("network-offline-symbolic")
            status.set_title("You're Offline")
            status.set_description(
                "Browse your downloaded tracks offline, or retry once connected."
            )
            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            btn_box.set_halign(Gtk.Align.CENTER)
            dl_btn = Gtk.Button(label="Open Downloads")
            dl_btn.add_css_class("suggested-action")
            dl_btn.add_css_class("pill")
            dl_btn.connect("clicked", lambda _b: self._on_open_downloads())
            retry_btn = Gtk.Button(label="Retry")
            retry_btn.add_css_class("pill")
            retry_btn.connect("clicked", lambda _b: self.refresh())
            btn_box.append(dl_btn)
            btn_box.append(retry_btn)
            status.set_child(btn_box)
        elif isinstance(exc, AuthExpiredError):
            self._on_auth_expired()
            status.set_icon_name("dialog-password-symbolic")
            status.set_title("Session Expired")
            status.set_description("Reconnect your YouTube Music account to refresh your feed.")
            retry_btn = Gtk.Button(label="Retry")
            retry_btn.add_css_class("pill")
            retry_btn.set_halign(Gtk.Align.CENTER)
            retry_btn.connect("clicked", lambda _b: self.refresh())
            status.set_child(retry_btn)
        else:
            status.set_icon_name("dialog-error-symbolic")
            status.set_title("Could Not Load Feed")
            status.set_description(friendly_error_message(exc, context=self._mode))
            retry_btn = Gtk.Button(label="Retry")
            retry_btn.add_css_class("pill")
            retry_btn.add_css_class("suggested-action")
            retry_btn.set_halign(Gtk.Align.CENTER)
            retry_btn.connect("clicked", lambda _b: self.refresh())
            status.set_child(retry_btn)
        self._status_box.append(status)

    def _handle_item_open(self, item: Track | Album | Playlist | Artist) -> None:
        if isinstance(item, Track):
            self._player.play_track(item)
        elif isinstance(item, Album):
            self._on_open_album(item)
        elif isinstance(item, Playlist):
            self._on_open_playlist(item)
        elif isinstance(item, Artist):
            self._on_open_artist(item)

    def _handle_item_play(self, item: Track | Album | Playlist | Artist) -> None:
        if isinstance(item, Track):
            self._player.play_track(item)
        elif isinstance(item, Album):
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
