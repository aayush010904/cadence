"""Right-hand Queue (Up Next) and Synced Lyrics pane."""

from __future__ import annotations

import logging
from pathlib import Path
import time
from typing import Any, Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gio", "2.0")
gi.require_version("GObject", "2.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango

from cadence.audio.player import AudioPlayer, PlaybackState
from cadence.core.lyrics import LyricsService, active_line_index
from cadence.core.models import Lyrics, RepeatMode, Track
from cadence.core.workers import WorkerPool
from cadence.ui.artwork import ArtworkCache

logger = logging.getLogger("cadence.ui.queue_lyrics")

_MANUAL_SCROLL_PAUSE_SEC = 5.0


def should_auto_scroll(enabled: bool, paused_until: float, now: float) -> bool:
    """Return True when synced lyrics auto-scroll is enabled and not temporarily paused."""
    return bool(enabled) and now >= paused_until


def lyric_distance_class(idx: int, active_idx: int) -> str | None:
    """Return progressive blur CSS class based on line distance from the active lyric."""
    if active_idx < 0 or idx == active_idx:
        return None
    dist = abs(idx - active_idx)
    if dist == 1:
        return "lyric-dist-1"
    if dist == 2:
        return "lyric-dist-2"
    return "lyric-dist-far"


def _create_blurred_texture(image_path: Path) -> Gdk.Texture | None:
    """Create or return a cached soft ambient blurred texture off the main thread."""
    return ArtworkCache.load_blurred_texture(image_path)


class QueueLyricsPane(Gtk.Box):
    """Collapsible side pane with Up Next queue management and synced lyrics."""

    def __init__(
        self,
        *,
        player: AudioPlayer,
        lyrics_service: LyricsService,
        artwork_cache: ArtworkCache,
        worker_pool: WorkerPool,
        settings: Gio.Settings | None = None,
        on_open_artist_ref: Callable[[str, str | None], None] | None = None,
        on_open_album_ref: Callable[[str, str | None, list[str] | None, str | None], None] | None = None,
        on_toast: Callable[[str], None] | None = None,
        embedded: bool = False,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_size_request(240, -1)
        self.set_vexpand(True)
        self._embedded = embedded
        if embedded:
            self.add_css_class("cadence-pane-embedded")

        self._player = player
        self._lyrics_service = lyrics_service
        self._artwork_cache = artwork_cache
        self._worker_pool = worker_pool
        self._settings = settings
        self._on_open_artist_ref = on_open_artist_ref
        self._on_open_album_ref = on_open_album_ref
        self._on_toast = on_toast

        self._current_lyrics: Lyrics | None = None
        self._current_lyrics_video_id: str | None = None
        self._active_lyric_idx: int = -1
        self._lyric_buttons: list[Gtk.Button] = []
        self._lyric_labels: list[Gtk.Label] = []
        self._lyric_dist_classes: list[str | None] = []
        self._queue_dirty: bool = False
        self._current_thumb_url: str | None = None
        self._syncing_controls = False

        self._manual_scroll_paused_until: float = 0.0
        self._programmatic_scroll: bool = False
        self._scroll_anim: Adw.TimedAnimation | None = None
        self._user_scroll_timer_id: int | None = None
        self._lyrics_cancel_key: str = f"lyrics-fetch-{id(self)}"

        self._build_ui()
        self._connect_signals()
        self._refresh_queue_list()
        self._sync_playback_controls()
        self._load_lyrics_for_track(self._player.current_track)

    def _build_ui(self) -> None:
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        header_box.set_halign(Gtk.Align.CENTER)
        header_box.set_margin_top(8)
        header_box.set_margin_bottom(8)
        header_box.set_margin_start(10)
        header_box.set_margin_end(10)

        self._view_stack = Adw.ViewStack()
        self._view_stack.set_vhomogeneous(False)
        self._view_stack.set_hhomogeneous(False)
        self._view_stack.set_vexpand(True)

        self._pill_lyrics_btn: Gtk.ToggleButton | None = None
        self._pill_queue_btn: Gtk.ToggleButton | None = None
        self._syncing_pill = False

        if self._embedded:
            pill_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
            pill_box.add_css_class("cadence-pill-switcher")

            self._pill_lyrics_btn = Gtk.ToggleButton(label="Lyrics")
            self._pill_lyrics_btn.add_css_class("flat")
            self._pill_lyrics_btn.set_active(True)
            self._pill_lyrics_btn.connect("toggled", self._on_pill_toggled, "lyrics")
            pill_box.append(self._pill_lyrics_btn)

            self._pill_queue_btn = Gtk.ToggleButton(label="Up Next")
            self._pill_queue_btn.add_css_class("flat")
            self._pill_queue_btn.connect("toggled", self._on_pill_toggled, "queue")
            pill_box.append(self._pill_queue_btn)

            header_box.set_margin_top(12)
            header_box.set_margin_bottom(8)
            header_box.append(pill_box)
        else:
            self._switcher = Adw.ViewSwitcher()
            self._switcher.set_stack(self._view_stack)
            self._switcher.set_policy(Adw.ViewSwitcherPolicy.NARROW)
            header_box.append(self._switcher)
        self.append(header_box)

        # --- Page 1: Up Next Queue ---
        queue_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        queue_page.set_vexpand(True)

        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        controls.set_margin_top(4)
        controls.set_margin_bottom(4)
        controls.set_margin_start(12)
        controls.set_margin_end(12)

        self._shuffle_btn = Gtk.ToggleButton()
        self._shuffle_btn.set_icon_name("media-playlist-shuffle-symbolic")
        self._shuffle_btn.add_css_class("flat")
        self._shuffle_btn.add_css_class("circular")
        self._shuffle_btn.set_tooltip_text("Shuffle")
        self._shuffle_btn.connect("toggled", self._on_shuffle_toggled)
        controls.append(self._shuffle_btn)

        self._repeat_btn = Gtk.Button.new_from_icon_name("media-playlist-consecutive-symbolic")
        self._repeat_btn.add_css_class("flat")
        self._repeat_btn.add_css_class("circular")
        self._repeat_btn.set_tooltip_text("Repeat: Off")
        self._repeat_btn.connect("clicked", self._on_repeat_clicked)
        controls.append(self._repeat_btn)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        controls.append(spacer)

        autoplay_lbl = Gtk.Label(label="Autoplay")
        autoplay_lbl.add_css_class("caption")
        autoplay_lbl.add_css_class("dimmed")
        controls.append(autoplay_lbl)

        self._autoplay_switch = Gtk.Switch()
        self._autoplay_switch.set_valign(Gtk.Align.CENTER)
        self._autoplay_switch.set_tooltip_text("Automatically queue related songs")
        self._autoplay_switch.connect("notify::active", self._on_autoplay_toggled)
        controls.append(self._autoplay_switch)

        clear_btn = Gtk.Button.new_from_icon_name("edit-clear-all-symbolic")
        clear_btn.add_css_class("flat")
        clear_btn.add_css_class("circular")
        clear_btn.set_tooltip_text("Clear Queue")
        clear_btn.connect("clicked", self._on_clear_queue_clicked)
        controls.append(clear_btn)
        self._clear_btn = clear_btn

        queue_page.append(controls)

        self._queue_stack = Gtk.Stack()
        self._queue_stack.set_vhomogeneous(False)
        self._queue_stack.set_hhomogeneous(False)
        self._queue_stack.set_vexpand(True)

        queue_empty = Adw.StatusPage()
        queue_empty.set_icon_name("view-list-symbolic")
        queue_empty.set_title("Queue Empty")
        queue_empty.set_description("Play any song, album, or playlist to fill Up Next.")
        self._queue_stack.add_named(queue_empty, "empty")

        queue_scroll = Gtk.ScrolledWindow()
        queue_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        queue_scroll.set_propagate_natural_height(False)
        queue_scroll.set_propagate_natural_width(False)
        queue_scroll.set_vexpand(True)

        self._queue_list = Gtk.ListBox()
        self._queue_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._queue_list.set_activate_on_single_click(True)
        self._queue_list.add_css_class("navigation-sidebar")
        self._queue_list.connect("row-activated", self._on_queue_row_activated)
        queue_scroll.set_child(self._queue_list)

        self._queue_stack.add_named(queue_scroll, "list")

        queue_page.append(self._queue_stack)

        self._view_stack.add_titled_with_icon(
            queue_page, "queue", "Up Next", "view-list-symbolic"
        )

        # --- Page 2: Synced Lyrics with Ambient Backdrop ---
        self._lyrics_overlay = Gtk.Overlay()
        if not self._embedded:
            self._lyrics_overlay.add_css_class("cadence-ambient")
        self._lyrics_overlay.set_hexpand(True)
        self._lyrics_overlay.set_vexpand(True)
        self._lyrics_overlay.set_overflow(Gtk.Overflow.HIDDEN)

        self._backdrop_picture = Gtk.Picture()
        self._backdrop_picture.set_content_fit(Gtk.ContentFit.COVER)
        self._backdrop_picture.set_can_shrink(True)
        self._backdrop_picture.set_can_target(False)
        self._backdrop_picture.set_hexpand(True)
        self._backdrop_picture.set_vexpand(True)
        self._backdrop_picture.set_opacity(0.28)
        self._backdrop_picture.set_visible(
            (not self._embedded) and self._is_blurred_backdrop_enabled()
        )
        self._lyrics_overlay.set_child(self._backdrop_picture)

        self._lyrics_stack = Gtk.Stack()
        self._lyrics_stack.set_vhomogeneous(False)
        self._lyrics_stack.set_hhomogeneous(False)
        self._lyrics_stack.set_hexpand(True)
        self._lyrics_stack.set_vexpand(True)

        self._lyrics_empty_status = Adw.StatusPage()
        self._lyrics_empty_status.set_icon_name("audio-x-generic-symbolic")
        self._lyrics_empty_status.set_title("No Track Playing")
        self._lyrics_empty_status.set_description("Lyrics will appear here during playback.")
        self._lyrics_stack.add_named(self._lyrics_empty_status, "empty")

        loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        loading_box.set_valign(Gtk.Align.CENTER)
        loading_box.set_halign(Gtk.Align.CENTER)
        loading_spinner = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner()
        if hasattr(loading_spinner, "set_spinning"):
            loading_spinner.set_spinning(True)
        loading_spinner.set_size_request(32, 32)
        loading_box.append(loading_spinner)
        loading_lbl = Gtk.Label(label="Loading lyrics…")
        loading_lbl.add_css_class("dimmed")
        loading_box.append(loading_lbl)
        self._lyrics_stack.add_named(loading_box, "loading")

        error_status = Adw.StatusPage()
        error_status.set_icon_name("dialog-warning-symbolic")
        error_status.set_title("Couldn't Load Lyrics")
        error_status.set_description("Check your connection and try again.")
        retry_btn = Gtk.Button(label="Retry")
        retry_btn.add_css_class("pill")
        retry_btn.add_css_class("suggested-action")
        retry_btn.set_halign(Gtk.Align.CENTER)
        retry_btn.connect("clicked", lambda _b: self._reload_current_lyrics())
        error_status.set_child(retry_btn)
        self._lyrics_stack.add_named(error_status, "error")

        self._lyrics_scroll = Gtk.ScrolledWindow()
        self._lyrics_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._lyrics_scroll.set_hexpand(True)
        self._lyrics_scroll.set_vexpand(True)
        self._lyrics_scroll.set_min_content_height(120)
        self._lyrics_scroll.set_propagate_natural_height(False)
        self._lyrics_scroll.set_propagate_natural_width(False)
        self._lyrics_scroll.set_kinetic_scrolling(True)

        scroll_ctrl = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll_ctrl.connect("scroll", self._on_user_scroll_event)
        self._lyrics_scroll.add_controller(scroll_ctrl)

        vadj = self._lyrics_scroll.get_vadjustment()
        vadj.connect("value-changed", self._on_vadj_changed)

        self._lyrics_container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=14 if self._embedded else 8,
        )
        self._lyrics_container.set_hexpand(True)
        if self._embedded:
            self._lyrics_container.set_margin_top(44)
            self._lyrics_container.set_margin_bottom(110)
            self._lyrics_container.set_margin_start(24)
            self._lyrics_container.set_margin_end(36)
        else:
            self._lyrics_container.set_margin_top(20)
            self._lyrics_container.set_margin_bottom(40)
            self._lyrics_container.set_margin_start(16)
            self._lyrics_container.set_margin_end(16)

        self._lyrics_source_lbl = Gtk.Label()
        self._lyrics_source_lbl.set_xalign(0.0)
        self._lyrics_source_lbl.add_css_class("caption")
        self._lyrics_source_lbl.add_css_class("dimmed")
        self._lyrics_source_lbl.set_visible(False)
        self._lyrics_container.append(self._lyrics_source_lbl)

        self._lyrics_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._lyrics_body.set_hexpand(True)
        self._lyrics_container.append(self._lyrics_body)

        self._lyrics_scroll.set_child(self._lyrics_container)
        self._lyrics_stack.add_named(self._lyrics_scroll, "content")

        self._lyrics_overlay.add_overlay(self._lyrics_stack)
        self._lyrics_overlay.set_measure_overlay(self._lyrics_stack, True)
        self._lyrics_overlay.set_clip_overlay(self._lyrics_stack, True)

        self._view_stack.add_titled_with_icon(
            self._lyrics_overlay, "lyrics", "Lyrics", "format-justify-left-symbolic"
        )
        self.append(self._view_stack)

    def _connect_signals(self) -> None:
        self._player.connect("queue-changed", lambda _p: self._on_queue_changed())
        self._player.connect("track-changed", self._on_track_changed)
        self._player.connect("position-updated", self._on_position_updated)
        self.connect("map", self._on_mapped)
        if self._settings is not None:
            self._settings.connect(
                "changed::blurred-backdrop",
                lambda *_: self._update_backdrop_visibility(),
            )
            self._settings.connect(
                "changed::lrclib-enabled",
                lambda *_: self._reload_current_lyrics(),
            )

    def _on_mapped(self, _widget: Gtk.Widget) -> None:
        if self._queue_dirty:
            self._queue_dirty = False
            self._refresh_queue_list(force=True)
        if self._current_lyrics is not None and self._current_lyrics.is_synced:
            self._sync_active_lyric_line(self._player.position)

    def _on_pill_toggled(self, btn: Gtk.ToggleButton, tab: str) -> None:
        if self._syncing_pill:
            return
        if not btn.get_active():
            if self.get_visible_tab() == tab:
                self._syncing_pill = True
                try:
                    btn.set_active(True)
                finally:
                    self._syncing_pill = False
            return
        if tab == "lyrics":
            self.show_lyrics_tab()
        else:
            self.show_queue_tab()

    def _sync_pill_buttons(self, tab: str) -> None:
        if self._pill_lyrics_btn is None or self._pill_queue_btn is None:
            return
        self._syncing_pill = True
        try:
            self._pill_lyrics_btn.set_active(tab == "lyrics")
            self._pill_queue_btn.set_active(tab == "queue")
        finally:
            self._syncing_pill = False

    def show_lyrics_tab(self) -> None:
        self._view_stack.set_visible_child_name("lyrics")
        self._sync_pill_buttons("lyrics")

    def show_queue_tab(self) -> None:
        if self._queue_dirty:
            self._refresh_queue_list(force=True)
        self._view_stack.set_visible_child_name("queue")
        self._sync_pill_buttons("queue")

    def get_visible_tab(self) -> str:
        return self._view_stack.get_visible_child_name() or "queue"

    def _is_blurred_backdrop_enabled(self) -> bool:
        if self._settings is None:
            return True
        try:
            return bool(self._settings.get_boolean("blurred-backdrop"))
        except Exception:
            return True

    def _is_auto_scroll_enabled(self) -> bool:
        if self._settings is None:
            return True
        try:
            return bool(self._settings.get_boolean("lyrics-auto-scroll"))
        except Exception:
            return True

    def _update_backdrop_visibility(self) -> None:
        if self._embedded:
            self._backdrop_picture.set_visible(False)
            return
        enabled = self._is_blurred_backdrop_enabled()
        self._backdrop_picture.set_visible(enabled)
        if enabled:
            self._update_backdrop_for_track(self._player.current_track)

    def _on_queue_changed(self) -> None:
        self._sync_playback_controls()
        self._refresh_queue_list()

    def _on_track_changed(self, _player: Any, track: Track | None) -> None:
        self._manual_scroll_paused_until = 0.0
        self._refresh_queue_list()
        self._load_lyrics_for_track(track)
        self._update_backdrop_for_track(track)

    def _sync_playback_controls(self) -> None:
        q = self._player.queue
        self._syncing_controls = True
        try:
            self._shuffle_btn.set_active(q.shuffle)
            if q.shuffle:
                self._shuffle_btn.add_css_class("accent")
                self._shuffle_btn.set_tooltip_text("Shuffle: On")
            else:
                self._shuffle_btn.remove_css_class("accent")
                self._shuffle_btn.set_tooltip_text("Shuffle: Off")
            self._autoplay_switch.set_active(q.autoplay)
            self._clear_btn.set_sensitive(bool(q.tracks))
            mode = q.repeat_mode
            if mode == RepeatMode.ALL:
                self._repeat_btn.set_icon_name("media-playlist-repeat-symbolic")
                self._repeat_btn.set_tooltip_text("Repeat: All")
                self._repeat_btn.add_css_class("accent")
            elif mode == RepeatMode.ONE:
                self._repeat_btn.set_icon_name("media-playlist-repeat-song-symbolic")
                self._repeat_btn.set_tooltip_text("Repeat: One")
                self._repeat_btn.add_css_class("accent")
            else:
                self._repeat_btn.set_icon_name("media-playlist-consecutive-symbolic")
                self._repeat_btn.set_tooltip_text("Repeat: Off")
                self._repeat_btn.remove_css_class("accent")
        finally:
            self._syncing_controls = False

    def _on_shuffle_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._syncing_controls:
            return
        self._player.set_shuffle(btn.get_active())

    def _on_repeat_clicked(self, _btn: Gtk.Button) -> None:
        cur = self._player.queue.repeat_mode
        order = [RepeatMode.OFF, RepeatMode.ALL, RepeatMode.ONE]
        nxt = order[(order.index(cur) + 1) % len(order)]
        self._player.set_repeat_mode(nxt)

    def _on_autoplay_toggled(self, sw: Gtk.Switch, _pspec: Any) -> None:
        if self._syncing_controls:
            return
        self._player.queue.autoplay = sw.get_active()
        self._player.emit("queue-changed")

    def _on_clear_queue_clicked(self, _btn: Gtk.Button) -> None:
        if not self._player.queue.tracks:
            return
        alert = Adw.AlertDialog()
        alert.set_heading("Clear Up Next Queue?")
        alert.set_body("This stops playback and removes all tracks from the current queue.")
        alert.add_response("cancel", "Cancel")
        alert.add_response("clear", "Clear Queue")
        alert.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("cancel")
        alert.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response != "clear":
                return
            self._player.stop()
            self._player.queue.set_queue([], start_index=0)
            self._player.emit("queue-changed")
            self._player.emit("track-changed", None)
            if self._on_toast is not None:
                self._on_toast("Queue cleared")

        alert.connect("response", _on_response)
        root = self.get_root()
        alert.present(root if isinstance(root, Gtk.Widget) else self)

    def _refresh_queue_list(self, *, force: bool = False) -> None:
        if not force and not self.get_mapped():
            self._queue_dirty = True
            return
        self._queue_dirty = False
        while True:
            child = self._queue_list.get_first_child()
            if child is None:
                break
            self._queue_list.remove(child)

        tracks = self._player.queue.tracks
        cur_idx = self._player.queue.current_index

        if not tracks:
            self._queue_stack.set_visible_child_name("empty")
            return

        self._queue_stack.set_visible_child_name("list")

        for idx, track in enumerate(tracks):
            row = Gtk.ListBoxRow()
            row.set_activatable(True)
            row._queue_index = idx  # type: ignore[attr-defined]
            if self._embedded and cur_idx >= 0 and idx != cur_idx:
                q_dist = abs(idx - cur_idx)
                if q_dist >= 4:
                    row.add_css_class("queue-row-far")
                elif q_dist >= 2:
                    row.add_css_class("queue-row-near")

            hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            hbox.set_margin_top(5)
            hbox.set_margin_bottom(5)
            hbox.set_margin_start(8)
            hbox.set_margin_end(6)

            is_current = idx == cur_idx
            idx_widget: Gtk.Widget
            if is_current:
                icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic")
                icon.add_css_class("accent")
                icon.set_size_request(18, -1)
                idx_widget = icon
            else:
                num_lbl = Gtk.Label(label=str(idx + 1))
                num_lbl.add_css_class("dimmed")
                num_lbl.add_css_class("numeric")
                num_lbl.set_size_request(18, -1)
                idx_widget = num_lbl
            hbox.append(idx_widget)

            # Crisp 36px thumbnail (LRU cached + off-main-thread decode)
            art_frame = Gtk.Box()
            art_frame.set_size_request(36, 36)
            art_frame.set_valign(Gtk.Align.CENTER)
            art_frame.add_css_class("cover-art-sm")
            art_frame.set_overflow(Gtk.Overflow.HIDDEN)
            art_pic = Gtk.Picture()
            art_pic.set_size_request(36, 36)
            art_pic.set_content_fit(Gtk.ContentFit.COVER)
            art_pic.set_can_shrink(True)
            art_frame.append(art_pic)
            if track.thumbnail_url:
                def _apply_q_paintable(
                    paintable: Gdk.Paintable | None, p: Gtk.Picture = art_pic
                ) -> None:
                    if paintable is not None:
                        p.set_paintable(paintable)

                cached_p = self._artwork_cache.get_cached_path(track.thumbnail_url)
                if cached_p is not None:
                    self._artwork_cache.load_crisp_paintable_async(
                        cached_p, 36, _apply_q_paintable, scale_factor=2
                    )
                else:
                    def _set_q_art(
                        path: Path,
                        cb: Callable[[Gdk.Paintable | None], None] = _apply_q_paintable,
                    ) -> None:
                        self._artwork_cache.load_crisp_paintable_async(
                            path, 36, cb, scale_factor=2
                        )
                    self._artwork_cache.fetch(track.thumbnail_url, _set_q_art)
            hbox.append(art_frame)

            text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            text_box.set_hexpand(True)
            text_box.set_valign(Gtk.Align.CENTER)
            t_lbl = Gtk.Label(label=track.title)
            t_lbl.set_xalign(0.0)
            t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            if is_current:
                t_lbl.add_css_class("accent")
                t_lbl.add_css_class("heading")
            text_box.append(t_lbl)

            a_lbl = Gtk.Label(label=track.artist_display)
            a_lbl.set_xalign(0.0)
            a_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            a_lbl.add_css_class("dimmed")
            a_lbl.add_css_class("caption")
            text_box.append(a_lbl)
            hbox.append(text_box)

            # Lazy overflow popover built only on click
            menu_btn = Gtk.MenuButton()
            menu_btn.set_icon_name("view-more-symbolic")
            menu_btn.add_css_class("flat")
            menu_btn.add_css_class("circular")
            menu_btn.set_valign(Gtk.Align.CENTER)
            menu_btn.set_tooltip_text("Queue Item Actions")

            total_tracks = len(tracks)

            def _build_queue_popover(
                btn: Gtk.MenuButton,
                i: int = idx,
                t: Track = track,
                total: int = total_tracks,
            ) -> None:
                if btn.get_popover() is not None:
                    return
                pop = Gtk.Popover()
                pbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                pbox.set_margin_top(6)
                pbox.set_margin_bottom(6)
                pbox.set_margin_start(6)
                pbox.set_margin_end(6)

                def _q_action(
                    label: str, cb: Callable[[], None], sensitive: bool = True
                ) -> None:
                    b = Gtk.Button(label=label)
                    b.add_css_class("flat")
                    b.set_sensitive(sensitive)
                    lbl = b.get_child()
                    if isinstance(lbl, Gtk.Label):
                        lbl.set_xalign(0.0)
                    b.connect("clicked", lambda _btn: (pop.popdown(), cb()))
                    pbox.append(b)

                _q_action("Move Up", lambda: self._on_move_item(None, i, i - 1), i > 0)
                _q_action(
                    "Move Down",
                    lambda: self._on_move_item(None, i, i + 1),
                    i + 1 < total,
                )
                if t.artist_pairs and self._on_open_artist_ref is not None:
                    first_name, first_cid = t.artist_pairs[0]
                    _q_action(
                        f"Go to Artist ({first_name})",
                        lambda n=first_name, c=first_cid: self._on_open_artist_ref(n, c),  # type: ignore[misc]
                    )
                if t.album and self._on_open_album_ref is not None:
                    _q_action(
                        "Go to Album",
                        lambda tr=t: self._on_open_album_ref(  # type: ignore[misc]
                            tr.album or "Album", tr.album_id, list(tr.artists), tr.thumbnail_url
                        ),
                    )
                _q_action("Remove from Queue", lambda: self._on_remove_item(None, i))
                pop.set_child(pbox)
                btn.set_popover(pop)

            menu_btn.set_create_popup_func(_build_queue_popover)
            hbox.append(menu_btn)

            # Drag-and-drop reordering
            drag_source = Gtk.DragSource()
            drag_source.set_actions(Gdk.DragAction.MOVE)
            drag_source.connect(
                "prepare",
                lambda _src, _x, _y, i=idx: Gdk.ContentProvider.new_for_value(
                    GObject.Value(int, i)
                ),
            )
            row.add_controller(drag_source)

            drop_target = Gtk.DropTarget.new(GObject.TYPE_INT, Gdk.DragAction.MOVE)
            drop_target.connect("drop", self._on_row_drop, idx)
            row.add_controller(drop_target)

            row.set_child(hbox)
            self._queue_list.append(row)

    def _on_row_drop(
        self, _target: Gtk.DropTarget, value: int, _x: float, _y: float, to_idx: int
    ) -> bool:
        from_idx = int(value)
        if from_idx != to_idx:
            self._player.queue.move(from_idx, to_idx)
            self._player.emit("queue-changed")
            return True
        return False

    def _on_move_item(self, _btn: Gtk.Button | None, from_idx: int, to_idx: int) -> None:
        self._player.queue.move(from_idx, to_idx)
        self._player.emit("queue-changed")

    def _on_remove_item(self, _btn: Gtk.Button | None, idx: int) -> None:
        was_current = idx == self._player.queue.current_index
        self._player.queue.remove_at(idx)
        self._player.emit("queue-changed")
        if was_current:
            cur = self._player.queue.current_track
            if cur is None:
                self._player.stop()
                self._player.emit("track-changed", None)
            else:
                self._jump_to_index(self._player.queue.current_index)

    def _on_queue_row_activated(self, _box: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        idx = getattr(row, "_queue_index", None)
        if idx is None:
            return
        self._jump_to_index(int(idx))

    def _jump_to_index(self, idx: int) -> None:
        self._player.play_index(idx)

    # ------------------------------------------------------------------
    # Lyrics & Ambient Backdrop
    # ------------------------------------------------------------------

    def _update_backdrop_for_track(self, track: Track | None) -> None:
        if (
            self._embedded
            or track is None
            or not track.thumbnail_url
            or not self._is_blurred_backdrop_enabled()
        ):
            self._current_thumb_url = None
            self._backdrop_picture.set_paintable(None)
            return

        thumb = track.thumbnail_url
        self._current_thumb_url = thumb

        def _render(path: Path) -> None:
            self._artwork_cache.load_blurred_texture_async(
                path,
                lambda tex: (
                    self._backdrop_picture.set_paintable(tex)
                    if self._current_thumb_url == thumb and tex is not None
                    else None
                ),
            )

        cached = self._artwork_cache.get_cached_path(thumb)
        if cached is not None:
            _render(cached)
        else:
            self._artwork_cache.fetch(
                thumb,
                lambda path: _render(path) if self._current_thumb_url == thumb else None,
            )

    def _reload_current_lyrics(self) -> None:
        self._lyrics_service.clear_cache()
        self._current_lyrics_video_id = None
        self._load_lyrics_for_track(self._player.current_track)

    def _clear_lyrics_body(self) -> None:
        self._lyric_buttons.clear()
        self._lyric_labels.clear()
        self._lyric_dist_classes.clear()
        self._active_lyric_idx = -1
        while True:
            child = self._lyrics_body.get_first_child()
            if child is None:
                break
            self._lyrics_body.remove(child)

    def _load_lyrics_for_track(self, track: Track | None) -> None:
        self._clear_lyrics_body()
        self._current_lyrics = None
        self._lyrics_source_lbl.set_visible(False)
        self._cancel_scroll_animation()
        self._clear_user_scrolling_class()

        if track is None:
            self._current_lyrics_video_id = None
            self._lyrics_empty_status.set_title("No Track Playing")
            self._lyrics_empty_status.set_description("Lyrics will appear here during playback.")
            self._lyrics_stack.set_visible_child_name("empty")
            return

        self._current_lyrics_video_id = track.video_id
        self._lyrics_stack.set_visible_child_name("loading")

        expected_id = track.video_id

        def _on_loaded(lyrics: Lyrics | None) -> None:
            if self._current_lyrics_video_id != expected_id:
                return
            self._render_lyrics(lyrics)

        def _on_error(exc: Exception) -> None:
            if self._current_lyrics_video_id != expected_id:
                return
            logger.debug("Lyrics fetch failed for %s: %s", expected_id, exc)
            self._lyrics_stack.set_visible_child_name("error")

        self._worker_pool.cancel_key_generation(self._lyrics_cancel_key)
        self._worker_pool.submit(
            self._lyrics_service.get_lyrics,
            track,
            on_success=_on_loaded,
            on_error=_on_error,
            cancel_key=self._lyrics_cancel_key,
        )

    def _render_lyrics(self, lyrics: Lyrics | None) -> None:
        self._clear_lyrics_body()
        self._current_lyrics = lyrics

        if lyrics is None or (not lyrics.synced_lines and not lyrics.plain_text):
            self._lyrics_source_lbl.set_visible(False)
            self._lyrics_empty_status.set_title("No Lyrics Found")
            self._lyrics_empty_status.set_description("Lyrics aren't available for this track.")
            self._lyrics_stack.set_visible_child_name("empty")
            return

        self._lyrics_stack.set_visible_child_name("content")
        self._set_scroll_value_immediate(0.0)

        source_name = "LRCLIB" if lyrics.source == "lrclib" else "YouTube Music"
        mode_tag = "Synced Lyrics" if lyrics.is_synced else "Lyrics"
        self._lyrics_source_lbl.set_text(f"{mode_tag} • {source_name}")
        self._lyrics_source_lbl.set_visible(True)

        if lyrics.is_synced:
            for line in lyrics.synced_lines:
                btn = Gtk.Button()
                btn.add_css_class("flat")
                btn.add_css_class("lyric-line")
                btn.add_css_class("lyric-line-dimmed")
                btn.set_hexpand(True)

                lbl = Gtk.Label(label=line.text or "♪")
                lbl.set_wrap(True)
                lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                lbl.set_xalign(0.0)
                lbl.set_hexpand(True)
                btn.set_child(lbl)
                btn.connect("clicked", self._on_lyric_clicked, line.time_sec)
                self._lyrics_body.append(btn)
                self._lyric_buttons.append(btn)
                self._lyric_labels.append(lbl)
                self._lyric_dist_classes.append(None)

            self._sync_active_lyric_line(self._player.position)

            def _center_after_layout() -> bool:
                self.center_active_lyric_now()
                return False

            GLib.idle_add(_center_after_layout)
        elif lyrics.plain_text:
            plain_lbl = Gtk.Label(label=lyrics.plain_text)
            plain_lbl.set_wrap(True)
            plain_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            plain_lbl.set_xalign(0.0)
            plain_lbl.set_hexpand(True)
            plain_lbl.set_selectable(False)
            plain_lbl.add_css_class("lyric-line")
            plain_lbl.add_css_class("lyric-plain")
            self._lyrics_body.append(plain_lbl)

    def _on_lyric_clicked(self, _btn: Gtk.Button, time_sec: float) -> None:
        self._manual_scroll_paused_until = 0.0
        self._clear_user_scrolling_class()
        self._player.seek(time_sec)
        if self._player.state == PlaybackState.PAUSED:
            self._player.play()
        self._sync_active_lyric_line(time_sec)

    def _on_user_scroll_event(self, *_args: Any) -> bool:
        self._pause_auto_scroll()
        return False

    def _on_vadj_changed(self, _adj: Gtk.Adjustment) -> None:
        if not self._programmatic_scroll:
            self._pause_auto_scroll()

    def _clear_user_scrolling_class(self) -> None:
        if self._user_scroll_timer_id is not None:
            GLib.source_remove(self._user_scroll_timer_id)
            self._user_scroll_timer_id = None
        self._lyrics_body.remove_css_class("lyrics-user-scrolling")

    def _pause_auto_scroll(self) -> None:
        self._manual_scroll_paused_until = time.monotonic() + _MANUAL_SCROLL_PAUSE_SEC
        self._cancel_scroll_animation()
        if self._embedded:
            self._lyrics_body.add_css_class("lyrics-user-scrolling")
            if self._user_scroll_timer_id is not None:
                GLib.source_remove(self._user_scroll_timer_id)

            def _restore() -> bool:
                self._user_scroll_timer_id = None
                self._lyrics_body.remove_css_class("lyrics-user-scrolling")
                return False

            self._user_scroll_timer_id = GLib.timeout_add(
                int(_MANUAL_SCROLL_PAUSE_SEC * 1000), _restore
            )

    def _cancel_scroll_animation(self) -> None:
        if self._scroll_anim is not None:
            self._scroll_anim.pause()
            self._scroll_anim = None

    def _set_scroll_value_immediate(self, val: float) -> None:
        vadj = self._lyrics_scroll.get_vadjustment()
        self._programmatic_scroll = True
        try:
            vadj.set_value(val)
        finally:
            self._programmatic_scroll = False

    def _on_position_updated(
        self, _player: Any, pos_sec: float, _dur_sec: float
    ) -> None:
        if not self.get_mapped():
            return
        self._sync_active_lyric_line(pos_sec)

    def _sync_active_lyric_line(self, pos_sec: float) -> None:
        if self._current_lyrics is None or not self._current_lyrics.is_synced:
            return
        idx = active_line_index(self._current_lyrics.synced_lines, pos_sec)
        if idx == self._active_lyric_idx:
            return

        if 0 <= self._active_lyric_idx < len(self._lyric_buttons):
            prev_btn = self._lyric_buttons[self._active_lyric_idx]
            prev_btn.remove_css_class("lyric-line-active")
            prev_btn.add_css_class("lyric-line-dimmed")

        self._active_lyric_idx = idx
        if self._embedded:
            for line_i, btn in enumerate(self._lyric_buttons):
                new_cls = lyric_distance_class(line_i, idx)
                old_cls = (
                    self._lyric_dist_classes[line_i]
                    if line_i < len(self._lyric_dist_classes)
                    else None
                )
                if new_cls == old_cls:
                    continue
                if old_cls is not None:
                    btn.remove_css_class(old_cls)
                if new_cls is not None:
                    btn.add_css_class(new_cls)
                if line_i < len(self._lyric_dist_classes):
                    self._lyric_dist_classes[line_i] = new_cls

        if 0 <= idx < len(self._lyric_buttons):
            cur_btn = self._lyric_buttons[idx]
            cur_btn.remove_css_class("lyric-line-dimmed")
            cur_btn.add_css_class("lyric-line-active")
            if (
                self.get_mapped()
                and self.get_visible_tab() == "lyrics"
                and should_auto_scroll(
                    self._is_auto_scroll_enabled(),
                    self._manual_scroll_paused_until,
                    time.monotonic(),
                )
            ):
                self._scroll_lyric_into_view(cur_btn)

    def center_active_lyric_now(self) -> None:
        """Immediately center the active lyric line without animation."""
        if not (0 <= self._active_lyric_idx < len(self._lyric_buttons)):
            return
        widget = self._lyric_buttons[self._active_lyric_idx]
        ok, bounds = widget.compute_bounds(self._lyrics_container)
        if not ok:
            return
        vadj = self._lyrics_scroll.get_vadjustment()
        page_size = vadj.get_page_size()
        if page_size <= 0:
            return
        target_y = bounds.origin.y + (bounds.size.height / 2.0) - (page_size * 0.42)
        max_val = max(0.0, vadj.get_upper() - page_size)
        self._set_scroll_value_immediate(max(0.0, min(target_y, max_val)))

    def _scroll_lyric_into_view(self, widget: Gtk.Widget) -> None:
        ok, bounds = widget.compute_bounds(self._lyrics_container)
        if not ok:
            return
        vadj = self._lyrics_scroll.get_vadjustment()
        page_size = vadj.get_page_size()
        if page_size <= 0:
            return
        target_y = (
            bounds.origin.y
            + (bounds.size.height / 2.0)
            - (page_size * 0.38)
        )
        max_val = max(0.0, vadj.get_upper() - page_size)
        clamped = max(0.0, min(target_y, max_val))
        start_val = vadj.get_value()
        if abs(clamped - start_val) < 1.0:
            return

        self._cancel_scroll_animation()

        def _apply(val: float) -> None:
            self._programmatic_scroll = True
            try:
                vadj.set_value(val)
            finally:
                self._programmatic_scroll = False

        target = Adw.CallbackAnimationTarget.new(_apply)
        anim = Adw.TimedAnimation.new(
            self._lyrics_scroll, start_val, clamped, 280, target
        )
        anim.set_easing(Adw.Easing.EASE_OUT_CUBIC)
        self._scroll_anim = anim
        anim.play()
