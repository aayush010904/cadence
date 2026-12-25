"""Minimal adaptive Home & Explore feed views with mood chips, Quick Picks grid, and responsive shelves."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, GLib, Gtk, Pango

from cadence.audio.player import AudioPlayer
from cadence.core.models import Album, Artist, Playlist, Shelf, Track
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import AuthExpiredError, NetworkOfflineError, YTMClient
from cadence.ui.artwork import ArtworkCache
from cadence.ui.errors import friendly_error_message
from cadence.ui.views.detail import (
    AlbumOpenCallback,
    ArtistOpenCallback,
    make_art_box,
    make_media_card,
    present_artist_chooser,
)

_MOOD_CHIPS: tuple[str, ...] = (
    "All",
    "Energize",
    "Focus",
    "Relax",
    "Workout",
    "Commute",
)


class HomeView(Gtk.Box):
    """Displays adaptive Home or Explore shelves with mood chips, Quick Picks, and offline fallback."""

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
        on_open_artist_ref: ArtistOpenCallback | None = None,
        on_open_album_ref: AlbumOpenCallback | None = None,
        on_quick_search: Callable[[str], None] | None = None,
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
        self._on_open_artist_ref = on_open_artist_ref
        self._on_open_album_ref = on_open_album_ref
        self._on_quick_search = on_quick_search
        self._on_open_downloads = on_open_downloads
        self._on_auth_expired = on_auth_expired
        self._on_network_offline = on_network_offline
        self._on_toast = on_toast

        self._loaded = False
        self._loading = False
        self._generation = 0
        self._shelves: list[Shelf] = []
        self._home_shelves: list[Shelf] = []
        self._mood_cache: dict[str, list[Shelf]] = {}
        self._is_compact = False
        self._scale_factor = 1.0
        self._active_mood = "All"

        self._view_stack = Gtk.Stack()
        self._view_stack.set_vhomogeneous(False)
        self._view_stack.set_hhomogeneous(False)
        self._view_stack.set_vexpand(True)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_propagate_natural_height(False)
        scroll.set_propagate_natural_width(False)
        scroll.set_vexpand(True)

        self._clamp = Adw.Clamp()
        self._clamp.set_maximum_size(1240)
        self._clamp.set_tightening_threshold(640)
        self._clamp.set_margin_top(14)
        self._clamp.set_margin_bottom(28)
        self._clamp.set_margin_start(20)
        self._clamp.set_margin_end(20)

        self._content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)
        self._clamp.set_child(self._content_box)
        scroll.set_child(self._clamp)
        self._view_stack.add_named(scroll, "content")

        self._status_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._status_box.set_vexpand(True)
        self._view_stack.add_named(self._status_box, "status")

        self.append(self._view_stack)

    def set_compact(self, compact: bool) -> None:
        if compact == self._is_compact:
            return
        self._is_compact = compact
        margin = 10 if compact else 20
        self._clamp.set_margin_start(margin)
        self._clamp.set_margin_end(margin)
        if self._loaded and self._shelves:
            self._render_shelves(self._shelves)

    def set_scale(self, scale_factor: float) -> None:
        clamped = max(0.85, min(1.4, float(scale_factor)))
        if abs(clamped - self._scale_factor) < 0.01:
            return
        self._scale_factor = clamped
        if self._loaded and self._shelves:
            self._render_shelves(self._shelves)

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
        mood = self._active_mood
        self._show_skeletons()

        if self._mode == "explore":
            fetch_fn = self._ytm_client.get_explore
        elif mood != "All":
            fetch_fn = lambda m=mood: self._ytm_client.get_mood_feed(m)
        else:
            fetch_fn = lambda: self._ytm_client.get_home(limit=8)

        def _done(shelves: list[Shelf]) -> None:
            if gen != self._generation:
                return
            self._loading = False
            self._loaded = True
            self._shelves = shelves
            if self._mode == "home":
                if mood == "All":
                    self._home_shelves = shelves
                else:
                    self._mood_cache[mood] = shelves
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

    def _build_top_bar(self) -> Gtk.Box:
        """Build the mood chips row (on Home) + refresh button cleanly."""
        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        top_row.set_valign(Gtk.Align.CENTER)

        if self._mode == "home":
            chips_scroll = Gtk.ScrolledWindow()
            chips_scroll.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
            chips_scroll.set_propagate_natural_width(False)
            chips_scroll.set_hexpand(True)

            chips_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            for mood in _MOOD_CHIPS:
                btn = Gtk.ToggleButton(label=mood)
                btn.add_css_class("cadence-filter-chip")
                btn.set_active(mood == self._active_mood)
                btn.connect("clicked", self._on_mood_clicked, mood)
                chips_box.append(btn)
            chips_scroll.set_child(chips_box)
            top_row.append(chips_scroll)
        else:
            spacer = Gtk.Box()
            spacer.set_hexpand(True)
            top_row.append(spacer)

        refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_btn.add_css_class("flat")
        refresh_btn.add_css_class("circular")
        refresh_btn.set_tooltip_text("Refresh Feed")
        refresh_btn.connect("clicked", lambda _b: self.refresh())
        top_row.append(refresh_btn)
        return top_row

    def _show_skeletons(self) -> None:
        self._clear()
        self._view_stack.set_visible_child_name("content")
        self._content_box.append(self._build_top_bar())
        for _ in range(2):
            title_skel = Gtk.Box()
            title_skel.set_size_request(160, 20)
            title_skel.set_halign(Gtk.Align.START)
            title_skel.add_css_class("skeleton-box")
            self._content_box.append(title_skel)

            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            for _card in range(5):
                card_skel = Gtk.Box()
                card_skel.set_size_request(152, 188)
                card_skel.add_css_class("skeleton-box")
                row.append(card_skel)
            self._content_box.append(row)

    def _make_quick_pick_tile(self, track: Track, sibling_tracks: list[Track]) -> Gtk.Box:
        tile = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        tile.add_css_class("cadence-quick-pick")
        tile.set_hexpand(True)
        tile.set_size_request(210, -1)

        current = self._player.current_track
        is_active = current is not None and current.video_id == track.video_id
        if is_active:
            tile.add_css_class("playing-active")

        art = make_art_box(
            size=int(round(46 * self._scale_factor)),
            url=track.thumbnail_url,
            artwork_cache=self._artwork_cache,
        )
        tile.append(art)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text_box.set_hexpand(True)
        text_box.set_valign(Gtk.Align.CENTER)

        t_lbl = Gtk.Label(label=track.title)
        t_lbl.set_xalign(0.0)
        t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        t_lbl.set_max_width_chars(22)
        t_lbl.add_css_class("heading")
        if is_active:
            t_lbl.add_css_class("accent")
        text_box.append(t_lbl)

        sub_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        pairs = track.artist_pairs
        if pairs and self._on_open_artist_ref is not None:
            a_btn = Gtk.Button()
            a_btn.add_css_class("flat")
            a_btn.add_css_class("cadence-inline-link")
            a_btn.set_tooltip_text("View Artist")
            a_lbl = Gtk.Label(label=track.artist_display)
            a_lbl.set_xalign(0.0)
            a_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            a_lbl.set_max_width_chars(14)
            a_lbl.add_css_class("caption")
            a_btn.set_child(a_lbl)
            a_btn.connect(
                "clicked",
                lambda b, p=pairs: present_artist_chooser(
                    b, p, self._on_open_artist_ref  # type: ignore[arg-type]
                ),
            )
            sub_row.append(a_btn)
        else:
            a_lbl = Gtk.Label(label=track.artist_display)
            a_lbl.set_xalign(0.0)
            a_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            a_lbl.set_max_width_chars(14)
            a_lbl.add_css_class("dimmed")
            a_lbl.add_css_class("caption")
            sub_row.append(a_lbl)

        if track.album and self._on_open_album_ref is not None:
            sep = Gtk.Label(label="•")
            sep.add_css_class("dimmed")
            sep.add_css_class("caption")
            sub_row.append(sep)
            alb_btn = Gtk.Button()
            alb_btn.add_css_class("flat")
            alb_btn.add_css_class("cadence-inline-link")
            alb_btn.set_tooltip_text("View Album")
            alb_lbl = Gtk.Label(label=track.album)
            alb_lbl.set_xalign(0.0)
            alb_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            alb_lbl.set_max_width_chars(12)
            alb_lbl.add_css_class("caption")
            alb_btn.set_child(alb_lbl)
            alb_btn.connect(
                "clicked",
                lambda _b, t=track: self._on_open_album_ref(  # type: ignore[misc]
                    t.album or "Album", t.album_id, list(t.artists), t.thumbnail_url
                ),
            )
            sub_row.append(alb_btn)

        text_box.append(sub_row)
        tile.append(text_box)

        # Warm on hover + click to play
        motion = Gtk.EventControllerMotion()
        warm_tid: list[int | None] = [None]

        def _on_enter(_ctrl: Gtk.EventControllerMotion, _x: float, _y: float) -> None:
            def _warm() -> bool:
                warm_tid[0] = None
                self._player.warm_track(track)
                return False
            if warm_tid[0] is not None:
                GLib.source_remove(warm_tid[0])
            warm_tid[0] = GLib.timeout_add(140, _warm)

        def _on_leave(_ctrl: Gtk.EventControllerMotion) -> None:
            if warm_tid[0] is not None:
                GLib.source_remove(warm_tid[0])
                warm_tid[0] = None

        motion.connect("enter", _on_enter)
        motion.connect("leave", _on_leave)
        tile.add_controller(motion)

        def _play_tile(_g: Gtk.GestureClick, _n: int, _x: float, _y: float) -> None:
            idx = sibling_tracks.index(track) if track in sibling_tracks else 0
            self._player.play_queue(sibling_tracks, start_index=idx)

        click = Gtk.GestureClick()
        click.connect("released", _play_tile)
        art.add_controller(click)

        title_click = Gtk.GestureClick()
        title_click.connect("released", _play_tile)
        t_lbl.add_controller(title_click)

        return tile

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
        self._content_box.append(self._build_top_bar())

        art_sz = int(round((132 if self._is_compact else 154) * self._scale_factor))

        for shelf in shelves:
            if not shelf.items:
                continue
            section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)

            tracks_only = [it for it in shelf.items if isinstance(it, Track)]
            is_quick_picks = (
                len(tracks_only) == len(shelf.items)
                and len(tracks_only) >= 4
                and (
                    "quick" in (shelf.title or "").lower()
                    or "top songs" in (shelf.title or "").lower()
                    or "trending" in (shelf.title or "").lower()
                )
            )

            sec_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            s_lbl = Gtk.Label(label=shelf.title or "Featured")
            s_lbl.set_xalign(0.0)
            s_lbl.set_hexpand(True)
            s_lbl.add_css_class("title-2")
            sec_hdr.append(s_lbl)

            if is_quick_picks:
                play_all = Gtk.Button(label="Play all")
                play_all.add_css_class("cadence-ytm-pill-sm")
                play_all.set_valign(Gtk.Align.CENTER)
                play_all.connect(
                    "clicked",
                    lambda _b, lst=tracks_only: self._player.play_queue(lst, start_index=0),
                )
                sec_hdr.append(play_all)
            section.append(sec_hdr)

            if is_quick_picks:
                # Adaptive multi-column Quick Picks grid (1 col narrow, 2-3 cols wide)
                qp_flow = Gtk.FlowBox()
                qp_flow.set_selection_mode(Gtk.SelectionMode.NONE)
                qp_flow.set_homogeneous(True)
                qp_flow.set_column_spacing(10)
                qp_flow.set_row_spacing(4)
                qp_flow.set_min_children_per_line(1)
                qp_flow.set_max_children_per_line(1 if self._is_compact else 3)
                for tr in tracks_only[:6]:
                    qp_flow.append(self._make_quick_pick_tile(tr, tracks_only))
                section.append(qp_flow)
            else:
                # Clean horizontal scrollable shelf with hidden scrollbar (PolicyType.EXTERNAL) + arrow buttons
                h_scroll = Gtk.ScrolledWindow()
                h_scroll.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
                h_scroll.set_propagate_natural_width(False)
                h_scroll.set_propagate_natural_height(True)
                h_scroll.set_hexpand(True)

                scroll_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
                prev_shelf_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
                prev_shelf_btn.add_css_class("flat")
                prev_shelf_btn.add_css_class("circular")
                prev_shelf_btn.set_tooltip_text("Scroll Left")
                next_shelf_btn = Gtk.Button.new_from_icon_name("go-next-symbolic")
                next_shelf_btn.add_css_class("flat")
                next_shelf_btn.add_css_class("circular")
                next_shelf_btn.set_tooltip_text("Scroll Right")

                def _scroll_shelf(_btn: Gtk.Button, delta: float, sc: Gtk.ScrolledWindow = h_scroll) -> None:
                    hadj = sc.get_hadjustment()
                    step = max(320.0, hadj.get_page_size() * 0.75)
                    target = max(
                        hadj.get_lower(),
                        min(hadj.get_upper() - hadj.get_page_size(), hadj.get_value() + delta * step),
                    )
                    hadj.set_value(target)

                prev_shelf_btn.connect("clicked", _scroll_shelf, -1.0)
                next_shelf_btn.connect("clicked", _scroll_shelf, 1.0)
                scroll_btns.append(prev_shelf_btn)
                scroll_btns.append(next_shelf_btn)
                sec_hdr.append(scroll_btns)

                cards_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
                cards_row.set_valign(Gtk.Align.START)
                for item in shelf.items:
                    card = make_media_card(
                        item,
                        artwork_cache=self._artwork_cache,
                        on_open=self._handle_item_open,
                        on_play=self._handle_item_play,
                        on_open_artist_ref=self._on_open_artist_ref,
                        on_warm_track=self._player.warm_track,
                        art_size=art_sz,
                    )
                    cards_row.append(card)

                h_scroll.set_child(cards_row)
                section.append(h_scroll)

            self._content_box.append(section)

    def _on_mood_clicked(self, _btn: Gtk.ToggleButton, mood: str) -> None:
        if mood == self._active_mood and self._shelves:
            return
        self._active_mood = mood
        if mood == "All":
            if self._home_shelves:
                self._shelves = self._home_shelves
                self._render_shelves(self._home_shelves)
                return
            self.refresh()
            return
        cached = self._mood_cache.get(mood)
        if cached:
            self._shelves = cached
            self._render_shelves(cached)
            return
        self.refresh()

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
