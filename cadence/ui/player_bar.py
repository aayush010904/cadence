"""Compact frosted bottom PlayerBar widget with expand-to-Now-Playing support."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from cadence.audio.player import AudioPlayer, PlaybackState
from cadence.core.models import Track
from cadence.ui.artwork import ArtworkCache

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
    """Compact persistent bottom playback bar with strictly bounded 44x44 cover art."""

    def __init__(
        self,
        *,
        player: AudioPlayer,
        artwork_cache: ArtworkCache,
        settings: Gio.Settings | None = None,
        on_toggle_pane: Callable[[bool], None] | None = None,
        on_expand_now_playing: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.add_css_class("cadence-player-bar")
        self.set_vexpand(False)

        self._player = player
        self._artwork_cache = artwork_cache
        self._settings = settings
        self._on_toggle_pane = on_toggle_pane
        self._on_expand_now_playing = on_expand_now_playing

        self._seeking = False
        self._seek_debounce_id: int | None = None
        self._pending_seek_target: float = 0.0
        self._current_duration: float = 0.0
        self._current_thumb_url: str | None = None
        self._syncing_volume_ui = False
        self._syncing_pane_btn = False

        self._build_ui()
        self._connect_signals()
        self._sync_initial_state()

    def _build_ui(self) -> None:
        # Left: Clickable Artwork + Track Info (expands to Now Playing)
        info_btn = Gtk.Button()
        info_btn.add_css_class("flat")
        info_btn.add_css_class("cadence-player-info-btn")
        info_btn.set_tooltip_text("Expand Now Playing")
        info_btn.set_valign(Gtk.Align.CENTER)
        info_btn.set_size_request(200, -1)
        info_btn.connect("clicked", self._on_expand_clicked)

        info_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        info_box.set_valign(Gtk.Align.CENTER)

        art_frame = Gtk.Box()
        art_frame.set_size_request(_THUMB_SIZE, _THUMB_SIZE)
        art_frame.set_halign(Gtk.Align.CENTER)
        art_frame.set_valign(Gtk.Align.CENTER)
        art_frame.set_hexpand(False)
        art_frame.set_vexpand(False)
        art_frame.add_css_class("cover-art-sm")
        art_frame.add_css_class("card")
        art_frame.set_overflow(Gtk.Overflow.HIDDEN)

        self._art_stack = Gtk.Stack()
        self._art_stack.set_size_request(_THUMB_SIZE, _THUMB_SIZE)
        fallback_icon = Gtk.Image.new_from_icon_name("audio-x-generic-symbolic")
        fallback_icon.set_pixel_size(20)
        fallback_icon.add_css_class("dim-label")
        self._art_stack.add_named(fallback_icon, "placeholder")

        self._art_picture = Gtk.Picture()
        self._art_picture.set_size_request(_THUMB_SIZE, _THUMB_SIZE)
        self._art_picture.set_content_fit(Gtk.ContentFit.COVER)
        self._art_picture.set_can_shrink(True)
        self._art_stack.add_named(self._art_picture, "image")
        self._art_stack.set_visible_child_name("placeholder")
        art_frame.append(self._art_stack)
        info_box.append(art_frame)

        labels_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        labels_box.set_valign(Gtk.Align.CENTER)
        labels_box.set_hexpand(True)

        self._title_label = Gtk.Label(label="Nothing Playing")
        self._title_label.set_xalign(0.0)
        self._title_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._title_label.set_max_width_chars(24)
        self._title_label.add_css_class("heading")
        labels_box.append(self._title_label)

        self._artist_label = Gtk.Label(label="Select a track to listen")
        self._artist_label.set_xalign(0.0)
        self._artist_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._artist_label.set_max_width_chars(24)
        self._artist_label.add_css_class("dim-label")
        self._artist_label.add_css_class("caption")
        labels_box.append(self._artist_label)

        info_box.append(labels_box)
        info_btn.set_child(info_box)
        self.append(info_btn)

        # Center: Compact Transport + Seek bar
        center_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        center_box.set_hexpand(True)
        center_box.set_valign(Gtk.Align.CENTER)

        controls_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        controls_box.set_halign(Gtk.Align.CENTER)

        self._prev_btn = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic")
        self._prev_btn.add_css_class("flat")
        self._prev_btn.add_css_class("circular")
        self._prev_btn.set_tooltip_text("Previous")
        self._prev_btn.connect("clicked", lambda _b: self._player.previous())
        controls_box.append(self._prev_btn)

        self._play_btn = Gtk.Button.new_from_icon_name("media-playback-start-symbolic")
        self._play_btn.add_css_class("suggested-action")
        self._play_btn.add_css_class("circular")
        self._play_btn.set_tooltip_text("Play / Pause")
        self._play_btn.connect("clicked", lambda _b: self._player.toggle_play_pause())
        controls_box.append(self._play_btn)

        self._next_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
        self._next_btn.add_css_class("flat")
        self._next_btn.add_css_class("circular")
        self._next_btn.set_tooltip_text("Next")
        self._next_btn.connect("clicked", lambda _b: self._player.next())
        controls_box.append(self._next_btn)

        center_box.append(controls_box)

        seek_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        seek_box.set_hexpand(True)

        self._elapsed_label = Gtk.Label(label="0:00")
        self._elapsed_label.add_css_class("numeric")
        self._elapsed_label.add_css_class("caption")
        self._elapsed_label.add_css_class("dim-label")
        seek_box.append(self._elapsed_label)

        self._seek_adj = Gtk.Adjustment(
            value=0.0, lower=0.0, upper=100.0, step_increment=1.0, page_increment=10.0
        )
        self._seek_scale = Gtk.Scale(
            orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._seek_adj
        )
        self._seek_scale.set_draw_value(False)
        self._seek_scale.set_hexpand(True)
        self._seek_scale.set_size_request(140, -1)
        self._seek_scale.add_css_class("cadence-compact-scale")

        click_gesture = Gtk.GestureClick()
        click_gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click_gesture.connect("pressed", self._on_seek_pressed)
        click_gesture.connect("released", self._on_seek_released)
        self._seek_scale.add_controller(click_gesture)
        self._seek_scale.connect("change-value", self._on_seek_change_value)
        seek_box.append(self._seek_scale)

        self._duration_label = Gtk.Label(label="0:00")
        self._duration_label.add_css_class("numeric")
        self._duration_label.add_css_class("caption")
        self._duration_label.add_css_class("dim-label")
        seek_box.append(self._duration_label)

        center_box.append(seek_box)
        self.append(center_box)

        # Right: Volume + Queue/Lyrics toggle + Expand Now Playing button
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

        vol_popover.set_child(vol_box)
        self._vol_btn.set_popover(vol_popover)
        right_box.append(self._vol_btn)

        self._pane_btn = Gtk.ToggleButton()
        self._pane_btn.set_icon_name("view-list-symbolic")
        self._pane_btn.add_css_class("flat")
        self._pane_btn.add_css_class("circular")
        self._pane_btn.set_tooltip_text("Toggle Queue & Lyrics Panel")
        self._pane_btn.set_active(True)
        self._pane_btn.connect("toggled", self._on_pane_btn_toggled)
        right_box.append(self._pane_btn)

        self._expand_btn = Gtk.Button.new_from_icon_name("pan-up-symbolic")
        self._expand_btn.add_css_class("flat")
        self._expand_btn.add_css_class("circular")
        self._expand_btn.set_tooltip_text("Expand Now Playing")
        self._expand_btn.connect("clicked", self._on_expand_clicked)
        right_box.append(self._expand_btn)

        self.append(right_box)

    def _on_expand_clicked(self, _btn: Gtk.Button) -> None:
        if self._on_expand_now_playing is not None:
            self._on_expand_now_playing()

    def _connect_signals(self) -> None:
        self._player.connect("track-changed", self._on_track_changed)
        self._player.connect("state-changed", self._on_state_changed)
        self._player.connect("position-updated", self._on_position_updated)
        self._player.connect("duration-changed", self._on_duration_changed)
        if self._settings is not None:
            self._settings.connect("changed::volume", self._on_settings_volume_changed)

    def _sync_initial_state(self) -> None:
        self._update_track_display(self._player.current_track)
        self._update_play_icon(self._player.state)
        self._update_volume_ui(self._player.volume)

    def set_pane_active(self, active: bool) -> None:
        self._syncing_pane_btn = True
        try:
            if self._pane_btn.get_active() != active:
                self._pane_btn.set_active(active)
        finally:
            self._syncing_pane_btn = False

    def _on_pane_btn_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._syncing_pane_btn or self._on_toggle_pane is None:
            return
        self._on_toggle_pane(btn.get_active())

    def _on_track_changed(self, _player: Any, track: Track | None) -> None:
        self._update_track_display(track)

    def _update_track_display(self, track: Track | None) -> None:
        if track is None:
            self._title_label.set_text("Nothing Playing")
            self._artist_label.set_text("Select a track to listen")
            self._current_thumb_url = None
            self._art_stack.set_visible_child_name("placeholder")
            self._current_duration = 0.0
            self._elapsed_label.set_text("0:00")
            self._duration_label.set_text("0:00")
            self._seek_adj.set_value(0.0)
            return

        self._title_label.set_text(track.title or "Unknown Title")
        self._artist_label.set_text(track.artist_display)
        if track.duration_sec > 0:
            self._current_duration = float(track.duration_sec)
            self._seek_adj.set_upper(max(1.0, self._current_duration))
            self._duration_label.set_text(format_duration(self._current_duration))

        thumb = track.thumbnail_url
        self._current_thumb_url = thumb
        if not thumb:
            self._art_stack.set_visible_child_name("placeholder")
            return

        cached = self._artwork_cache.get_cached_path(thumb)
        if cached is not None:
            self._apply_artwork_path(cached)
            return

        self._art_stack.set_visible_child_name("placeholder")

        def _on_ready(path: Path) -> None:
            if self._current_thumb_url == thumb:
                self._apply_artwork_path(path)

        self._artwork_cache.fetch(thumb, _on_ready)

    def _apply_artwork_path(self, path: Path) -> None:
        texture = ArtworkCache.load_scaled_texture(path, _THUMB_SIZE)
        if texture is not None:
            self._art_picture.set_paintable(texture)
            self._art_stack.set_visible_child_name("image")

    def _on_state_changed(self, _player: Any, state_str: str) -> None:
        try:
            state = PlaybackState(state_str)
        except ValueError:
            state = PlaybackState.STOPPED
        self._update_play_icon(state)

    def _update_play_icon(self, state: PlaybackState) -> None:
        if state == PlaybackState.PLAYING:
            self._play_btn.set_icon_name("media-playback-pause-symbolic")
            self._play_btn.set_tooltip_text("Pause")
        elif state == PlaybackState.BUFFERING:
            self._play_btn.set_icon_name("content-loading-symbolic")
            self._play_btn.set_tooltip_text("Buffering…")
        else:
            self._play_btn.set_icon_name("media-playback-start-symbolic")
            self._play_btn.set_tooltip_text("Play")

    def _on_duration_changed(self, _player: Any, duration_sec: float) -> None:
        if duration_sec > 0:
            self._current_duration = float(duration_sec)
            self._seek_adj.set_upper(max(1.0, self._current_duration))
            self._duration_label.set_text(format_duration(self._current_duration))

    def _on_position_updated(
        self, _player: Any, pos_sec: float, dur_sec: float
    ) -> None:
        if dur_sec > 0:
            self._current_duration = float(dur_sec)
            self._seek_adj.set_upper(max(1.0, self._current_duration))
            self._duration_label.set_text(format_duration(self._current_duration))
        if not self._seeking:
            self._seek_adj.set_value(max(0.0, min(pos_sec, self._seek_adj.get_upper())))
            self._elapsed_label.set_text(format_duration(pos_sec))

    def _on_seek_pressed(self, *_args: Any) -> None:
        self._seeking = True

    def _on_seek_released(self, *_args: Any) -> None:
        self._seeking = False
        if self._seek_debounce_id is not None:
            GLib.source_remove(self._seek_debounce_id)
            self._seek_debounce_id = None
        target = self._seek_adj.get_value()
        self._player.seek(target)

    def _on_seek_change_value(
        self, _scale: Gtk.Scale, _scroll_type: Gtk.ScrollType, value: float
    ) -> bool:
        clamped = max(0.0, min(float(value), self._seek_adj.get_upper()))
        self._elapsed_label.set_text(format_duration(clamped))
        self._pending_seek_target = clamped
        if self._seek_debounce_id is not None:
            GLib.source_remove(self._seek_debounce_id)

        def _commit() -> bool:
            self._seek_debounce_id = None
            if not self._seeking:
                self._player.seek(self._pending_seek_target)
            return False

        self._seek_debounce_id = GLib.timeout_add(120, _commit)
        return False

    def _on_volume_slider_changed(self, adj: Gtk.Adjustment) -> None:
        if self._syncing_volume_ui:
            return
        val = max(0.0, min(1.0, float(adj.get_value())))
        self._update_volume_icon_and_label(val)
        self._player.set_volume(val)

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
        if volume <= 0.01:
            icon_name = "audio-volume-muted-symbolic"
        elif volume < 0.35:
            icon_name = "audio-volume-low-symbolic"
        elif volume < 0.70:
            icon_name = "audio-volume-medium-symbolic"
        else:
            icon_name = "audio-volume-high-symbolic"
        self._vol_icon.set_from_icon_name(icon_name)
