"""Compact native GNOME bottom PlayerBar widget with Like, Queue, Lyrics, and Now Playing."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any, Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from cadence.audio.player import AudioPlayer, PlaybackState
from cadence.core.models import RepeatMode, Track
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import YTMClient
from cadence.ui.artwork import ArtworkCache
from cadence.ui.errors import friendly_error_message

_THUMB_SIZE = 44


def format_duration(seconds: float) -> str:
    """Format seconds as M:SS or H:MM:SS."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


class PlayerBar(Gtk.Box):
    """Persistent bottom playback bar with balanced track info, transport, and pane toggles."""

    def __init__(
        self,
        *,
        player: AudioPlayer,
        artwork_cache: ArtworkCache,
        settings: Gio.Settings | None = None,
        ytm_client: YTMClient | None = None,
        worker_pool: WorkerPool | None = None,
        on_toggle_pane: Callable[[bool], None] | None = None,
        on_open_lyrics: Callable[[], None] | None = None,
        on_open_queue: Callable[[], None] | None = None,
        on_expand_now_playing: Callable[[], None] | None = None,
        on_open_artist_ref: Callable[[str, str | None], None] | None = None,
        on_open_album_ref: Callable[[str, str | None, list[str] | None, str | None], None] | None = None,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.add_css_class("cadence-player-bar")
        self.set_vexpand(False)

        self._player = player
        self._artwork_cache = artwork_cache
        self._settings = settings
        self._ytm_client = ytm_client
        self._worker_pool = worker_pool
        self._on_toggle_pane = on_toggle_pane
        self._on_open_lyrics = on_open_lyrics
        self._on_open_queue = on_open_queue
        self._on_expand_now_playing = on_expand_now_playing
        self._on_open_artist_ref = on_open_artist_ref
        self._on_open_album_ref = on_open_album_ref
        self._on_toast = on_toast

        self._user_scrub_until: float = 0.0
        self._seek_debounce_id: int | None = None
        self._pending_seek_target: float = 0.0
        self._current_duration: float = 0.0
        self._last_elapsed_text: str = "0:00"
        self._last_duration_text: str = "0:00"
        self._current_thumb_url: str | None = None
        self._current_track: Track | None = None
        self._syncing_volume_ui = False
        self._syncing_pane_btn = False
        self._syncing_controls = False
        self._last_nonzero_vol: float = max(0.25, self._player.volume)
        self._pane_open: bool = False
        self._active_pane_tab: str = "queue"

        self._build_ui()
        self._connect_signals()
        self._sync_initial_state()

    def _build_ui(self) -> None:
        # Left: Clickable Artwork + Track Title + Clickable Artist & Album links + Quick Like
        left_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        left_box.set_valign(Gtk.Align.CENTER)

        art_btn = Gtk.Button()
        art_btn.add_css_class("flat")
        art_btn.add_css_class("cadence-player-info-btn")
        art_btn.set_tooltip_text("Open Now Playing (Ctrl+N)")
        art_btn.set_valign(Gtk.Align.CENTER)
        art_btn.connect("clicked", self._on_expand_clicked)

        art_frame = Gtk.Box()
        art_frame.set_size_request(_THUMB_SIZE, _THUMB_SIZE)
        art_frame.set_halign(Gtk.Align.CENTER)
        art_frame.set_valign(Gtk.Align.CENTER)
        art_frame.set_hexpand(False)
        art_frame.set_vexpand(False)
        art_frame.add_css_class("cover-art-sm")
        art_frame.set_overflow(Gtk.Overflow.HIDDEN)

        self._art_stack = Gtk.Stack()
        self._art_stack.set_size_request(_THUMB_SIZE, _THUMB_SIZE)
        fallback_icon = Gtk.Image.new_from_icon_name("audio-x-generic-symbolic")
        fallback_icon.set_pixel_size(20)
        fallback_icon.add_css_class("dimmed")
        self._art_stack.add_named(fallback_icon, "placeholder")

        self._art_picture = Gtk.Picture()
        self._art_picture.set_size_request(_THUMB_SIZE, _THUMB_SIZE)
        self._art_picture.set_content_fit(Gtk.ContentFit.COVER)
        self._art_picture.set_can_shrink(True)
        self._art_stack.add_named(self._art_picture, "image")
        self._art_stack.set_visible_child_name("placeholder")
        art_frame.append(self._art_stack)
        art_btn.set_child(art_frame)
        left_box.append(art_btn)

        labels_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        labels_box.set_valign(Gtk.Align.CENTER)

        self._title_btn = Gtk.Button()
        self._title_btn.add_css_class("flat")
        self._title_btn.add_css_class("cadence-title-link")
        self._title_btn.set_halign(Gtk.Align.START)
        self._title_btn.set_tooltip_text("Open Now Playing (Ctrl+N)")
        self._title_btn.connect("clicked", self._on_expand_clicked)

        self._title_label = Gtk.Label(label="Nothing Playing")
        self._title_label.set_xalign(0.0)
        self._title_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._title_label.set_max_width_chars(24)
        self._title_label.add_css_class("heading")
        self._title_btn.set_child(self._title_label)
        labels_box.append(self._title_btn)

        sub_links = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        sub_links.set_halign(Gtk.Align.START)

        self._artist_btn = Gtk.Button()
        self._artist_btn.add_css_class("flat")
        self._artist_btn.add_css_class("cadence-inline-link")
        self._artist_btn.set_tooltip_text("View Artist")
        self._artist_btn.connect("clicked", self._on_artist_clicked)

        self._artist_label = Gtk.Label(label="Select a song to listen")
        self._artist_label.set_xalign(0.0)
        self._artist_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._artist_label.set_max_width_chars(18)
        self._artist_label.add_css_class("caption")
        self._artist_btn.set_child(self._artist_label)
        sub_links.append(self._artist_btn)

        self._sub_sep = Gtk.Label(label="•")
        self._sub_sep.add_css_class("dimmed")
        self._sub_sep.add_css_class("caption")
        self._sub_sep.set_visible(False)
        sub_links.append(self._sub_sep)

        self._album_btn = Gtk.Button()
        self._album_btn.add_css_class("flat")
        self._album_btn.add_css_class("cadence-inline-link")
        self._album_btn.set_tooltip_text("View Album")
        self._album_btn.set_visible(False)
        self._album_btn.connect("clicked", self._on_album_clicked)

        self._album_label = Gtk.Label(label="")
        self._album_label.set_xalign(0.0)
        self._album_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._album_label.set_max_width_chars(16)
        self._album_label.add_css_class("caption")
        self._album_btn.set_child(self._album_label)
        sub_links.append(self._album_btn)

        labels_box.append(sub_links)
        left_box.append(labels_box)

        self._like_btn = Gtk.ToggleButton()
        self._like_btn.set_icon_name("non-starred-symbolic")
        self._like_btn.add_css_class("flat")
        self._like_btn.add_css_class("circular")
        self._like_btn.set_valign(Gtk.Align.CENTER)
        self._like_btn.set_tooltip_text("Like Song")
        self._like_btn.set_sensitive(False)
        self._like_btn.connect("toggled", self._on_like_toggled)
        left_box.append(self._like_btn)

        self.append(left_box)

        # Center: Transport + Seek bar
        center_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        center_box.set_hexpand(True)
        center_box.set_valign(Gtk.Align.CENTER)

        controls_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        controls_box.set_halign(Gtk.Align.CENTER)

        self._shuffle_btn = Gtk.ToggleButton()
        self._shuffle_btn.set_icon_name("media-playlist-shuffle-symbolic")
        self._shuffle_btn.add_css_class("flat")
        self._shuffle_btn.add_css_class("circular")
        self._shuffle_btn.set_tooltip_text("Shuffle: Off")
        self._shuffle_btn.connect("toggled", self._on_shuffle_toggled)
        controls_box.append(self._shuffle_btn)

        self._prev_btn = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic")
        self._prev_btn.add_css_class("flat")
        self._prev_btn.add_css_class("circular")
        self._prev_btn.set_tooltip_text("Previous Track")
        self._prev_btn.connect("clicked", lambda _b: self._player.previous())
        controls_box.append(self._prev_btn)

        self._play_btn = Gtk.Button.new_from_icon_name("media-playback-start-symbolic")
        self._play_btn.add_css_class("suggested-action")
        self._play_btn.add_css_class("circular")
        self._play_btn.set_tooltip_text("Play (Space)")
        self._play_btn.connect("clicked", lambda _b: self._player.toggle_play_pause())
        controls_box.append(self._play_btn)

        self._next_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
        self._next_btn.add_css_class("flat")
        self._next_btn.add_css_class("circular")
        self._next_btn.set_tooltip_text("Next Track")
        self._next_btn.connect("clicked", lambda _b: self._player.next())
        controls_box.append(self._next_btn)

        self._repeat_btn = Gtk.Button.new_from_icon_name("media-playlist-consecutive-symbolic")
        self._repeat_btn.add_css_class("flat")
        self._repeat_btn.add_css_class("circular")
        self._repeat_btn.set_tooltip_text("Repeat: Off")
        self._repeat_btn.connect("clicked", self._on_repeat_clicked)
        controls_box.append(self._repeat_btn)

        center_box.append(controls_box)

        seek_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        seek_box.set_hexpand(True)

        self._elapsed_label = Gtk.Label(label="0:00")
        self._elapsed_label.add_css_class("numeric")
        self._elapsed_label.add_css_class("caption")
        self._elapsed_label.add_css_class("dimmed")
        seek_box.append(self._elapsed_label)

        self._seek_adj = Gtk.Adjustment(
            value=0.0, lower=0.0, upper=100.0, step_increment=1.0, page_increment=10.0
        )
        self._seek_scale = Gtk.Scale(
            orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._seek_adj
        )
        self._seek_scale.set_draw_value(False)
        self._seek_scale.set_hexpand(True)
        self._seek_scale.set_size_request(120, -1)
        self._seek_scale.add_css_class("cadence-compact-scale")

        click_gesture = Gtk.GestureClick()
        click_gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click_gesture.connect("released", self._on_seek_released)
        self._seek_scale.add_controller(click_gesture)
        self._seek_scale.connect("change-value", self._on_seek_change_value)
        seek_box.append(self._seek_scale)

        self._duration_label = Gtk.Label(label="0:00")
        self._duration_label.add_css_class("numeric")
        self._duration_label.add_css_class("caption")
        self._duration_label.add_css_class("dimmed")
        seek_box.append(self._duration_label)

        center_box.append(seek_box)
        self.append(center_box)

        # Right: Volume + Lyrics + Queue + Expand Now Playing
        right_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        right_box.set_valign(Gtk.Align.CENTER)
        right_box.set_halign(Gtk.Align.END)

        self._vol_btn = Gtk.MenuButton()
        self._vol_btn.add_css_class("flat")
        self._vol_btn.add_css_class("circular")
        self._vol_btn.set_tooltip_text("Volume")
        self._vol_icon = Gtk.Image.new_from_icon_name("audio-volume-high-symbolic")
        self._vol_btn.set_child(self._vol_icon)

        vol_popover = Gtk.Popover()
        vol_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        vol_box.set_margin_top(10)
        vol_box.set_margin_bottom(10)
        vol_box.set_margin_start(8)
        vol_box.set_margin_end(8)

        self._vol_adj = Gtk.Adjustment(
            value=self._player.volume,
            lower=0.0,
            upper=1.0,
            step_increment=0.05,
            page_increment=0.1,
        )
        self._vol_scale = Gtk.Scale(
            orientation=Gtk.Orientation.VERTICAL, adjustment=self._vol_adj
        )
        self._vol_scale.set_inverted(True)
        self._vol_scale.set_draw_value(False)
        self._vol_scale.set_size_request(-1, 120)
        self._vol_adj.connect("value-changed", self._on_volume_slider_changed)
        vol_box.append(self._vol_scale)

        self._vol_pct_label = Gtk.Label(
            label=f"{int(round(self._player.volume * 100))}%"
        )
        self._vol_pct_label.add_css_class("caption")
        self._vol_pct_label.add_css_class("numeric")
        vol_box.append(self._vol_pct_label)

        mute_btn = Gtk.Button(label="Mute")
        mute_btn.add_css_class("flat")
        mute_btn.add_css_class("caption")
        mute_btn.connect("clicked", self._on_mute_clicked)
        self._mute_btn = mute_btn
        vol_box.append(mute_btn)

        vol_popover.set_child(vol_box)
        self._vol_btn.set_popover(vol_popover)
        right_box.append(self._vol_btn)

        self._inline_vol_scale = Gtk.Scale(
            orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._vol_adj
        )
        self._inline_vol_scale.set_draw_value(False)
        self._inline_vol_scale.set_size_request(84, -1)
        self._inline_vol_scale.set_valign(Gtk.Align.CENTER)
        self._inline_vol_scale.set_tooltip_text("Volume")
        self._inline_vol_scale.add_css_class("cadence-compact-scale")
        right_box.append(self._inline_vol_scale)

        self._lyrics_btn = Gtk.ToggleButton()
        self._lyrics_btn.set_icon_name("format-justify-left-symbolic")
        self._lyrics_btn.add_css_class("flat")
        self._lyrics_btn.add_css_class("circular")
        self._lyrics_btn.set_tooltip_text("Lyrics")
        self._lyrics_btn.connect("toggled", self._on_lyrics_btn_toggled)
        right_box.append(self._lyrics_btn)

        self._pane_btn = Gtk.ToggleButton()
        self._pane_btn.set_icon_name("view-list-symbolic")
        self._pane_btn.add_css_class("flat")
        self._pane_btn.add_css_class("circular")
        self._pane_btn.set_tooltip_text("Up Next Queue")
        self._pane_btn.set_active(False)
        self._pane_btn.connect("toggled", self._on_pane_btn_toggled)
        right_box.append(self._pane_btn)

        self._expand_btn = Gtk.Button.new_from_icon_name("pan-up-symbolic")
        self._expand_btn.add_css_class("flat")
        self._expand_btn.add_css_class("circular")
        self._expand_btn.set_tooltip_text("Open Now Playing (Ctrl+N)")
        self._expand_btn.connect("clicked", self._on_expand_clicked)
        right_box.append(self._expand_btn)

        self.append(right_box)

    def set_compact(self, compact: bool) -> None:
        """Hide secondary transport toggles on narrow windows to keep the bar uncluttered."""
        self.set_width_tier("compact" if compact else "wide")

    def set_width_tier(self, tier: str) -> None:
        """Adapt visible controls across 'wide', 'medium', and 'compact' window widths."""
        is_compact = tier == "compact"
        is_medium = tier == "medium"
        self._shuffle_btn.set_visible(not is_compact)
        self._repeat_btn.set_visible(not is_compact)
        self._inline_vol_scale.set_visible(not is_compact and not is_medium)
        self._lyrics_btn.set_visible(not is_compact)
        self._title_label.set_max_width_chars(14 if is_compact else 20 if is_medium else 26)
        self._artist_label.set_max_width_chars(12 if is_compact else 16 if is_medium else 20)
        has_album = bool(self._current_track and self._current_track.album)
        show_album = has_album and not is_compact
        self._sub_sep.set_visible(show_album)
        self._album_btn.set_visible(show_album)

    def _on_artist_clicked(self, btn: Gtk.Button) -> None:
        track = self._current_track
        if track is None or self._on_open_artist_ref is None:
            return
        pairs = track.artist_pairs
        if not pairs:
            return
        from cadence.ui.views.detail import present_artist_chooser

        present_artist_chooser(btn, pairs, self._on_open_artist_ref)

    def _on_album_clicked(self, _btn: Gtk.Button) -> None:
        track = self._current_track
        if track is None or not track.album or self._on_open_album_ref is None:
            return
        self._on_open_album_ref(
            track.album, track.album_id, list(track.artists), track.thumbnail_url
        )

    def _on_expand_clicked(self, _btn: Gtk.Button) -> None:
        if self._on_expand_now_playing is not None:
            self._on_expand_now_playing()

    def _connect_signals(self) -> None:
        self._player.connect("track-changed", self._on_track_changed)
        self._player.connect("track-liked-changed", self._on_track_liked_changed)
        self._player.connect("state-changed", self._on_state_changed)
        self._player.connect("position-updated", self._on_position_updated)
        self._player.connect("duration-changed", self._on_duration_changed)
        self._player.connect("queue-changed", lambda _p: self._sync_queue_controls())
        if self._settings is not None:
            self._settings.connect("changed::volume", self._on_settings_volume_changed)

    def _on_track_liked_changed(self, _player: Any, video_id: str, liked: bool) -> None:
        if self._current_track is not None and self._current_track.video_id == video_id:
            self._syncing_controls = True
            try:
                self._like_btn.set_active(liked)
                self._apply_like_button_style(liked)
            finally:
                self._syncing_controls = False

    def _sync_initial_state(self) -> None:
        self._update_track_display(self._player.current_track)
        self._update_play_icon(self._player.state)
        self._update_volume_ui(self._player.volume)
        self._sync_queue_controls()
        self.sync_pane_state(False, "queue")

    def _sync_queue_controls(self) -> None:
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

    def _on_like_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._syncing_controls:
            return
        track = self._player.current_track
        if track is None or self._ytm_client is None or self._worker_pool is None:
            return
        if not self._ytm_client.is_authenticated:
            self._syncing_controls = True
            btn.set_active(False)
            self._syncing_controls = False
            if self._on_toast:
                self._on_toast("Sign in to save Liked Songs")
            return
        liked = btn.get_active()
        rating = "LIKE" if liked else "INDIFFERENT"
        track.is_liked = liked
        self._apply_like_button_style(liked)
        self._player.notify_track_liked(track.video_id, liked)

        self._worker_pool.submit(
            self._ytm_client.rate_song,
            track.video_id,
            rating,
            on_success=lambda _ok: (
                self._on_toast("Added to Liked Songs" if liked else "Removed from Liked Songs")
                if self._on_toast
                else None
            ),
            on_error=lambda exc: (
                self._on_toast(friendly_error_message(exc, context="like"))
                if self._on_toast
                else None
            ),
        )

    def _apply_like_button_style(self, liked: bool) -> None:
        self._like_btn.set_icon_name(
            "emblem-favorite-symbolic" if liked else "non-starred-symbolic"
        )
        self._like_btn.set_tooltip_text("Remove from Liked Songs" if liked else "Like Song")
        if liked:
            self._like_btn.add_css_class("accent")
        else:
            self._like_btn.remove_css_class("accent")

    def sync_pane_state(self, open_pane: bool, tab: str) -> None:
        """Synchronize Queue and Lyrics toggle buttons with the side pane state."""
        self._pane_open = open_pane
        self._active_pane_tab = tab
        self._syncing_pane_btn = True
        try:
            q_active = open_pane and tab == "queue"
            l_active = open_pane and tab == "lyrics"
            self._pane_btn.set_active(q_active)
            self._lyrics_btn.set_active(l_active)
            if q_active:
                self._pane_btn.add_css_class("accent")
            else:
                self._pane_btn.remove_css_class("accent")
            if l_active:
                self._lyrics_btn.add_css_class("accent")
            else:
                self._lyrics_btn.remove_css_class("accent")
        finally:
            self._syncing_pane_btn = False

    def set_pane_active(self, active: bool) -> None:
        self.sync_pane_state(active, self._active_pane_tab)

    def _on_pane_btn_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._syncing_pane_btn:
            return
        want_open = btn.get_active()
        if want_open:
            if self._on_open_queue is not None:
                self._on_open_queue()
            elif self._on_toggle_pane is not None:
                self._on_toggle_pane(True)
            self.sync_pane_state(True, "queue")
        else:
            if self._on_toggle_pane is not None:
                self._on_toggle_pane(False)
            self.sync_pane_state(False, "queue")

    def _on_lyrics_btn_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._syncing_pane_btn:
            return
        want_open = btn.get_active()
        if want_open:
            if self._on_open_lyrics is not None:
                self._on_open_lyrics()
            elif self._on_toggle_pane is not None:
                self._on_toggle_pane(True)
            self.sync_pane_state(True, "lyrics")
        else:
            if self._on_toggle_pane is not None:
                self._on_toggle_pane(False)
            self.sync_pane_state(False, "lyrics")

    def _on_track_changed(self, _player: Any, track: Track | None) -> None:
        self._update_track_display(track)

    def _update_track_display(self, track: Track | None) -> None:
        self._current_track = track
        if track is None:
            self._title_label.set_text("Nothing Playing")
            self._artist_label.set_text("Select a song to listen")
            self._artist_btn.set_sensitive(False)
            self._sub_sep.set_visible(False)
            self._album_btn.set_visible(False)
            self._current_thumb_url = None
            self._art_stack.set_visible_child_name("placeholder")
            self._current_duration = 0.0
            self._last_elapsed_text = "0:00"
            self._last_duration_text = "0:00"
            self._elapsed_label.set_text("0:00")
            self._duration_label.set_text("0:00")
            self._seek_adj.set_value(0.0)
            self._like_btn.set_sensitive(False)
            self._syncing_controls = True
            try:
                self._like_btn.set_active(False)
                self._apply_like_button_style(False)
            finally:
                self._syncing_controls = False
            return

        self._like_btn.set_sensitive(self._ytm_client is not None)
        self._syncing_controls = True
        try:
            self._like_btn.set_active(bool(track.is_liked))
            self._apply_like_button_style(bool(track.is_liked))
        finally:
            self._syncing_controls = False

        self._title_label.set_text(track.title or "Unknown Title")
        self._artist_label.set_text(track.artist_display)
        self._artist_btn.set_sensitive(bool(track.artist_pairs and self._on_open_artist_ref))
        if track.album and self._shuffle_btn.get_visible():
            self._album_label.set_text(track.album)
            self._sub_sep.set_visible(True)
            self._album_btn.set_visible(True)
        else:
            self._sub_sep.set_visible(False)
            self._album_btn.set_visible(False)
        if track.duration_sec > 0:
            self._current_duration = float(track.duration_sec)
            self._seek_adj.set_upper(max(1.0, self._current_duration))
            dur_text = format_duration(self._current_duration)
            self._last_duration_text = dur_text
            self._duration_label.set_text(dur_text)

        thumb = track.thumbnail_url
        self._current_thumb_url = thumb
        if not thumb:
            self._art_stack.set_visible_child_name("placeholder")
            return

        cached = self._artwork_cache.get_cached_path(thumb)
        if cached is not None:
            self._apply_artwork_path(cached, thumb)
            return

        self._art_stack.set_visible_child_name("placeholder")

        def _on_ready(path: Path) -> None:
            if self._current_thumb_url == thumb:
                self._apply_artwork_path(path, thumb)

        self._artwork_cache.fetch(thumb, _on_ready)

    def _apply_artwork_path(self, path: Path, expected_url: str | None = None) -> None:
        def _apply(paintable: Gdk.Paintable | None) -> None:
            if expected_url is not None and self._current_thumb_url != expected_url:
                return
            if paintable is not None:
                self._art_picture.set_paintable(paintable)
                self._art_stack.set_visible_child_name("image")

        self._artwork_cache.load_crisp_paintable_async(
            path, _THUMB_SIZE, _apply, scale_factor=2
        )

    def _on_state_changed(self, _player: Any, state_str: str) -> None:
        try:
            state = PlaybackState(state_str)
        except ValueError:
            state = PlaybackState.STOPPED
        self._update_play_icon(state)

    def _update_play_icon(self, state: PlaybackState) -> None:
        if state == PlaybackState.PLAYING:
            self._play_btn.set_icon_name("media-playback-pause-symbolic")
            self._play_btn.set_tooltip_text("Pause (Space)")
        elif state == PlaybackState.BUFFERING:
            self._play_btn.set_icon_name("content-loading-symbolic")
            self._play_btn.set_tooltip_text("Buffering…")
        else:
            self._play_btn.set_icon_name("media-playback-start-symbolic")
            self._play_btn.set_tooltip_text("Play (Space)")

    def _on_duration_changed(self, _player: Any, duration_sec: float) -> None:
        if duration_sec > 0:
            new_dur = float(duration_sec)
            if abs(new_dur - self._current_duration) > 0.05:
                self._current_duration = new_dur
                self._seek_adj.set_upper(max(1.0, new_dur))
            dur_text = format_duration(new_dur)
            if dur_text != self._last_duration_text:
                self._last_duration_text = dur_text
                self._duration_label.set_text(dur_text)

    def _on_position_updated(
        self, _player: Any, pos_sec: float, dur_sec: float
    ) -> None:
        if dur_sec > 0:
            new_dur = float(dur_sec)
            if abs(new_dur - self._current_duration) > 0.05:
                self._current_duration = new_dur
                self._seek_adj.set_upper(max(1.0, new_dur))
            dur_text = format_duration(new_dur)
            if dur_text != self._last_duration_text:
                self._last_duration_text = dur_text
                self._duration_label.set_text(dur_text)
        if time.monotonic() >= self._user_scrub_until:
            self._seek_adj.set_value(max(0.0, min(pos_sec, self._seek_adj.get_upper())))
            elapsed_text = format_duration(pos_sec)
            if elapsed_text != self._last_elapsed_text:
                self._last_elapsed_text = elapsed_text
                self._elapsed_label.set_text(elapsed_text)

    def _on_seek_released(self, *_args: Any) -> None:
        if self._seek_debounce_id is not None:
            GLib.source_remove(self._seek_debounce_id)
            self._seek_debounce_id = None
            self._user_scrub_until = time.monotonic() + 0.35
            self._player.seek(self._pending_seek_target)

    def _on_seek_change_value(
        self, _scale: Gtk.Scale, _scroll_type: Gtk.ScrollType, value: float
    ) -> bool:
        clamped = max(0.0, min(float(value), self._seek_adj.get_upper()))
        self._elapsed_label.set_text(format_duration(clamped))
        self._pending_seek_target = clamped
        self._user_scrub_until = time.monotonic() + 0.45
        if self._seek_debounce_id is not None:
            GLib.source_remove(self._seek_debounce_id)

        def _commit() -> bool:
            self._seek_debounce_id = None
            self._player.seek(self._pending_seek_target)
            return False

        self._seek_debounce_id = GLib.timeout_add(80, _commit)
        return False

    def _on_volume_slider_changed(self, adj: Gtk.Adjustment) -> None:
        if self._syncing_volume_ui:
            return
        val = max(0.0, min(1.0, float(adj.get_value())))
        if val > 0.01:
            self._last_nonzero_vol = val
        self._update_volume_icon_and_label(val)
        self._player.set_volume(val)

    def _on_mute_clicked(self, _btn: Gtk.Button) -> None:
        cur = self._player.volume
        if cur > 0.01:
            self._last_nonzero_vol = cur
            self._player.set_volume(0.0)
            self._update_volume_ui(0.0)
        else:
            restore = self._last_nonzero_vol if self._last_nonzero_vol > 0.01 else 0.5
            self._player.set_volume(restore)
            self._update_volume_ui(restore)

    def _on_settings_volume_changed(self, _settings: Any, _key: str) -> None:
        if self._settings is None:
            return
        vol = max(0.0, min(1.0, float(self._settings.get_double("volume"))))
        self._update_volume_ui(vol)

    def _update_volume_ui(self, volume: float) -> None:
        self._syncing_volume_ui = True
        try:
            self._vol_adj.set_value(volume)
            self._update_volume_icon_and_label(volume)
        finally:
            self._syncing_volume_ui = False

    def _update_volume_icon_and_label(self, volume: float) -> None:
        pct = int(round(volume * 100))
        self._vol_pct_label.set_text(f"{pct}%")
        self._mute_btn.set_label("Unmute" if volume <= 0.01 else "Mute")
        if volume <= 0.01:
            icon_name = "audio-volume-muted-symbolic"
        elif volume < 0.35:
            icon_name = "audio-volume-low-symbolic"
        elif volume < 0.70:
            icon_name = "audio-volume-medium-symbolic"
        else:
            icon_name = "audio-volume-high-symbolic"
        self._vol_icon.set_from_icon_name(icon_name)
