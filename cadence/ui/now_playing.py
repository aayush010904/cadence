"""Expandable Metrolist-inspired Now Playing full-window view."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from cadence.audio.player import AudioPlayer, PlaybackState
from cadence.core.lyrics import LyricsService
from cadence.core.models import AudioQuality, RepeatMode, Track
from cadence.core.storage import Storage
from cadence.core.stream_resolver import StreamResolver
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import YTMClient
from cadence.ui.artwork import ArtworkCache
from cadence.ui.player_bar import format_duration
from cadence.ui.queue_lyrics_pane import QueueLyricsPane, _create_blurred_texture

_HERO_ART_SIZE = 320


class NowPlayingView(Gtk.Overlay):
    """Immersive Metrolist-inspired Now Playing view with large cover art, expressive controls, and lyrics/queue."""

    def __init__(
        self,
        *,
        player: AudioPlayer,
        lyrics_service: LyricsService,
        artwork_cache: ArtworkCache,
        worker_pool: WorkerPool,
        settings: Gio.Settings | None,
        on_collapse: Callable[[], None],
        ytm_client: YTMClient | None = None,
        storage: Storage | None = None,
        stream_resolver: StreamResolver | None = None,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self.add_css_class("cadence-now-playing")

        self._player = player
        self._lyrics_service = lyrics_service
        self._artwork_cache = artwork_cache
        self._worker_pool = worker_pool
        self._settings = settings
        self._on_collapse = on_collapse
        self._ytm_client = ytm_client
        self._storage = storage
        self._stream_resolver = stream_resolver
        self._on_toast = on_toast

        self._seeking = False
        self._seek_debounce_id: int | None = None
        self._pending_seek_target: float = 0.0
        self._current_thumb_url: str | None = None
        self._syncing_controls = False

        self._build_ui()
        self._connect_signals()
        self._sync_initial_state()

    def _build_ui(self) -> None:
        # Full-bleed blurred ambient artwork backdrop
        self._backdrop_picture = Gtk.Picture()
        self._backdrop_picture.set_content_fit(Gtk.ContentFit.COVER)
        self._backdrop_picture.set_can_shrink(True)
        self._backdrop_picture.set_opacity(0.28)
        self._backdrop_picture.set_hexpand(True)
        self._backdrop_picture.set_vexpand(True)
        self.set_child(self._backdrop_picture)

        fg_toolbar = Adw.ToolbarView()
        fg_toolbar.add_css_class("cadence-ambient")

        # Top Bar: Collapse chevron (left), Now Playing + Album (center), Min/Max/Close (right)
        header = Adw.HeaderBar()
        header.add_css_class("flat")
        header.set_show_end_title_buttons(True)
        header.set_decoration_layout(":minimize,maximize,close")

        collapse_btn = Gtk.Button.new_from_icon_name("pan-down-symbolic")
        collapse_btn.add_css_class("flat")
        collapse_btn.add_css_class("circular")
        collapse_btn.set_tooltip_text("Collapse to Mini Player (Esc)")
        collapse_btn.connect("clicked", lambda _b: self._on_collapse())
        header.pack_start(collapse_btn)

        self._header_title = Adw.WindowTitle.new("Now Playing", "")
        header.set_title_widget(self._header_title)
        fg_toolbar.add_top_bar(header)

        # Desktop Two-Column Split (Metrolist Desktop / Tablet style)
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_wide_handle(True)
        paned.set_resize_start_child(True)
        paned.set_resize_end_child(True)
        paned.set_shrink_start_child(False)
        paned.set_shrink_end_child(False)
        paned.set_position(560)

        # --- Left Column: Hero Cover Art, Left-Aligned Metadata + Heart/Download, Slim Slider, Expressive Controls ---
        left_scroll = Gtk.ScrolledWindow()
        left_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        left_clamp = Adw.Clamp()
        left_clamp.set_maximum_size(400)
        left_clamp.set_valign(Gtk.Align.CENTER)
        left_clamp.set_margin_top(16)
        left_clamp.set_margin_bottom(24)
        left_clamp.set_margin_start(28)
        left_clamp.set_margin_end(28)

        left_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        left_box.set_valign(Gtk.Align.CENTER)
        left_box.set_halign(Gtk.Align.FILL)

        # Prominent Rounded Cover Art (strictly 320x320)
        art_frame = Gtk.Box()
        art_frame.set_size_request(_HERO_ART_SIZE, _HERO_ART_SIZE)
        art_frame.set_halign(Gtk.Align.CENTER)
        art_frame.set_valign(Gtk.Align.CENTER)
        art_frame.set_hexpand(False)
        art_frame.set_vexpand(False)
        art_frame.add_css_class("cadence-hero-art")
        art_frame.add_css_class("card")
        art_frame.set_overflow(Gtk.Overflow.HIDDEN)

        self._art_stack = Gtk.Stack()
        self._art_stack.set_size_request(_HERO_ART_SIZE, _HERO_ART_SIZE)
        placeholder = Gtk.Image.new_from_icon_name("audio-x-generic-symbolic")
        placeholder.set_pixel_size(96)
        placeholder.add_css_class("dim-label")
        self._art_stack.add_named(placeholder, "placeholder")

        self._art_picture = Gtk.Picture()
        self._art_picture.set_size_request(_HERO_ART_SIZE, _HERO_ART_SIZE)
        self._art_picture.set_content_fit(Gtk.ContentFit.COVER)
        self._art_picture.set_can_shrink(True)
        self._art_stack.add_named(self._art_picture, "image")
        self._art_stack.set_visible_child_name("placeholder")
        art_frame.append(self._art_stack)
        left_box.append(art_frame)

        # Metrolist-style Metadata Row: Title + Artist on left, Like & Download actions on right
        meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        meta_row.set_valign(Gtk.Align.CENTER)

        meta_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        meta_text.set_hexpand(True)

        self._title_label = Gtk.Label(label="Nothing Playing")
        self._title_label.add_css_class("title-2")
        self._title_label.set_xalign(0.0)
        self._title_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._title_label.set_max_width_chars(24)
        meta_text.append(self._title_label)

        self._artist_label = Gtk.Label(label="")
        self._artist_label.add_css_class("dim-label")
        self._artist_label.set_xalign(0.0)
        self._artist_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._artist_label.set_max_width_chars(30)
        meta_text.append(self._artist_label)

        meta_row.append(meta_text)

        self._like_btn = Gtk.ToggleButton()
        self._like_btn.set_icon_name("emblem-favorite-symbolic")
        self._like_btn.add_css_class("flat")
        self._like_btn.add_css_class("circular")
        self._like_btn.set_valign(Gtk.Align.CENTER)
        self._like_btn.set_tooltip_text("Like / Unlike")
        self._like_btn.connect("toggled", self._on_like_toggled)
        meta_row.append(self._like_btn)

        self._download_btn = Gtk.Button.new_from_icon_name("folder-download-symbolic")
        self._download_btn.add_css_class("flat")
        self._download_btn.add_css_class("circular")
        self._download_btn.set_valign(Gtk.Align.CENTER)
        self._download_btn.set_tooltip_text("Download for Offline")
        self._download_btn.connect("clicked", self._on_download_clicked)
        meta_row.append(self._download_btn)

        left_box.append(meta_row)

        # Metrolist "Slim-Cut" Seek Bar
        seek_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._seek_adj = Gtk.Adjustment(
            value=0.0, lower=0.0, upper=100.0, step_increment=1.0, page_increment=10.0
        )
        self._seek_scale = Gtk.Scale(
            orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._seek_adj
        )
        self._seek_scale.set_draw_value(False)
        self._seek_scale.set_hexpand(True)
        self._seek_scale.add_css_class("cadence-metrolist-slider")

        gesture = Gtk.GestureClick()
        gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        gesture.connect("pressed", self._on_seek_pressed)
        gesture.connect("released", self._on_seek_released)
        self._seek_scale.add_controller(gesture)
        self._seek_scale.connect("change-value", self._on_seek_change_value)
        seek_col.append(self._seek_scale)

        time_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._elapsed_label = Gtk.Label(label="0:00")
        self._elapsed_label.add_css_class("numeric")
        self._elapsed_label.add_css_class("caption")
        self._elapsed_label.add_css_class("dim-label")
        self._elapsed_label.set_hexpand(True)
        self._elapsed_label.set_xalign(0.0)
        time_row.append(self._elapsed_label)

        self._duration_label = Gtk.Label(label="0:00")
        self._duration_label.add_css_class("numeric")
        self._duration_label.add_css_class("caption")
        self._duration_label.add_css_class("dim-label")
        time_row.append(self._duration_label)
        seek_col.append(time_row)
        left_box.append(seek_col)

        # Material 3 Expressive / Metrolist Transport Row
        transport = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        transport.set_halign(Gtk.Align.CENTER)

        self._shuffle_btn = Gtk.ToggleButton()
        self._shuffle_btn.set_icon_name("media-playlist-shuffle-symbolic")
        self._shuffle_btn.add_css_class("flat")
        self._shuffle_btn.add_css_class("circular")
        self._shuffle_btn.set_tooltip_text("Shuffle")
        self._shuffle_btn.connect("toggled", self._on_shuffle_toggled)
        transport.append(self._shuffle_btn)

        prev_btn = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic")
        prev_btn.add_css_class("flat")
        prev_btn.add_css_class("circular")
        prev_btn.add_css_class("cadence-transport-btn")
        prev_btn.set_tooltip_text("Previous")
        prev_btn.connect("clicked", lambda _b: self._player.previous())
        transport.append(prev_btn)

        self._play_btn = Gtk.Button.new_from_icon_name("media-playback-start-symbolic")
        self._play_btn.add_css_class("suggested-action")
        self._play_btn.add_css_class("cadence-metrolist-play-btn")
        self._play_btn.set_tooltip_text("Play / Pause")
        self._play_btn.connect("clicked", lambda _b: self._player.toggle_play_pause())
        transport.append(self._play_btn)

        next_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
        next_btn.add_css_class("flat")
        next_btn.add_css_class("circular")
        next_btn.add_css_class("cadence-transport-btn")
        next_btn.set_tooltip_text("Next")
        next_btn.connect("clicked", lambda _b: self._player.next())
        transport.append(next_btn)

        self._repeat_btn = Gtk.Button.new_from_icon_name("media-playlist-repeat-symbolic")
        self._repeat_btn.add_css_class("flat")
        self._repeat_btn.add_css_class("circular")
        self._repeat_btn.set_tooltip_text("Repeat")
        self._repeat_btn.connect("clicked", self._on_repeat_clicked)
        transport.append(self._repeat_btn)

        left_box.append(transport)

        # Inline Volume Row
        vol_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        vol_row.set_margin_top(4)
        vol_low = Gtk.Image.new_from_icon_name("audio-volume-low-symbolic")
        vol_low.add_css_class("dim-label")
        vol_row.append(vol_low)

        self._vol_adj = Gtk.Adjustment(
            value=self._player.volume,
            lower=0.0,
            upper=1.0,
            step_increment=0.05,
            page_increment=0.1,
        )
        vol_scale = Gtk.Scale(
            orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._vol_adj
        )
        vol_scale.set_draw_value(False)
        vol_scale.set_hexpand(True)
        vol_scale.add_css_class("cadence-metrolist-slider")
        self._vol_adj.connect("value-changed", self._on_volume_changed)
        vol_row.append(vol_scale)

        vol_high = Gtk.Image.new_from_icon_name("audio-volume-high-symbolic")
        vol_high.add_css_class("dim-label")
        vol_row.append(vol_high)
        left_box.append(vol_row)

        left_clamp.set_child(left_box)
        left_scroll.set_child(left_clamp)
        paned.set_start_child(left_scroll)

        # --- Right Column: Glassmorphic Lyrics & Up Next Surface ---
        right_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        right_wrap.set_margin_top(12)
        right_wrap.set_margin_bottom(18)
        right_wrap.set_margin_start(10)
        right_wrap.set_margin_end(20)
        right_wrap.add_css_class("cadence-np-panel")
        right_wrap.set_overflow(Gtk.Overflow.HIDDEN)

        self._side_pane = QueueLyricsPane(
            player=self._player,
            lyrics_service=self._lyrics_service,
            artwork_cache=self._artwork_cache,
            worker_pool=self._worker_pool,
            settings=self._settings,
        )
        self._side_pane.set_size_request(280, -1)
        self._side_pane.set_vexpand(True)
        right_wrap.append(self._side_pane)
        paned.set_end_child(right_wrap)

        fg_toolbar.set_content(paned)
        self.add_overlay(fg_toolbar)

    def _connect_signals(self) -> None:
        self._player.connect("track-changed", self._on_track_changed)
        self._player.connect("state-changed", self._on_state_changed)
        self._player.connect("position-updated", self._on_position_updated)
        self._player.connect("duration-changed", self._on_duration_changed)
        self._player.connect("queue-changed", lambda _p: self._sync_queue_controls())
        if self._settings is not None:
            self._settings.connect("changed::volume", self._on_settings_volume_changed)

    def _sync_initial_state(self) -> None:
        self._update_track_display(self._player.current_track)
        self._update_play_icon(self._player.state)
        self._sync_queue_controls()

    def _sync_queue_controls(self) -> None:
        self._syncing_controls = True
        try:
            self._shuffle_btn.set_active(self._player.queue.shuffle)
            mode = self._player.queue.repeat_mode
            if mode == RepeatMode.ONE:
                self._repeat_btn.set_icon_name("media-playlist-repeat-song-symbolic")
                self._repeat_btn.add_css_class("accent")
                self._repeat_btn.set_tooltip_text("Repeat: One")
            elif mode == RepeatMode.ALL:
                self._repeat_btn.set_icon_name("media-playlist-repeat-symbolic")
                self._repeat_btn.add_css_class("accent")
                self._repeat_btn.set_tooltip_text("Repeat: All")
            else:
                self._repeat_btn.set_icon_name("media-playlist-repeat-symbolic")
                self._repeat_btn.remove_css_class("accent")
                self._repeat_btn.set_tooltip_text("Repeat: Off")
        finally:
            self._syncing_controls = False

    def _on_like_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._syncing_controls:
            return
        track = self._player.current_track
        if track is None or self._ytm_client is None:
            return
        if not self._ytm_client.is_authenticated:
            self._syncing_controls = True
            btn.set_active(False)
            self._syncing_controls = False
            if self._on_toast:
                self._on_toast("Sign in to like songs")
            return
        liked = btn.get_active()
        rating = "LIKE" if liked else "INDIFFERENT"
        track.is_liked = liked
        if liked:
            btn.add_css_class("accent")
        else:
            btn.remove_css_class("accent")

        self._worker_pool.submit(
            self._ytm_client.rate_song,
            track.video_id,
            rating,
            on_success=lambda _ok: self._on_toast(
                "Added to Liked Songs" if liked else "Removed from Liked Songs"
            )
            if self._on_toast
            else None,
            on_error=lambda exc: self._on_toast(f"Could not update like: {exc}")
            if self._on_toast
            else None,
        )

    def _on_download_clicked(self, _btn: Gtk.Button) -> None:
        track = self._player.current_track
        if track is None or self._stream_resolver is None:
            return
        if self._on_toast:
            self._on_toast(f"Downloading {track.title}…")
        quality = AudioQuality.BEST
        if self._settings is not None:
            try:
                quality = AudioQuality(self._settings.get_string("audio-quality"))
            except Exception:
                quality = AudioQuality.BEST
        self._worker_pool.submit(
            self._stream_resolver.download_track,
            track,
            quality=quality,
            explicit=True,
            on_success=lambda _p: self._on_toast(f"Downloaded {track.title}")
            if self._on_toast
            else None,
            on_error=lambda exc: self._on_toast(f"Download failed: {exc}")
            if self._on_toast
            else None,
        )

    def _on_shuffle_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._syncing_controls:
            return
        self._player.set_shuffle(btn.get_active())

    def _on_repeat_clicked(self, _btn: Gtk.Button) -> None:
        cur = self._player.queue.repeat_mode
        nxt = (
            RepeatMode.ALL
            if cur == RepeatMode.OFF
            else RepeatMode.ONE
            if cur == RepeatMode.ALL
            else RepeatMode.OFF
        )
        self._player.set_repeat_mode(nxt)

    def _on_track_changed(self, _player: Any, track: Track | None) -> None:
        self._update_track_display(track)

    def _update_track_display(self, track: Track | None) -> None:
        if track is None:
            self._header_title.set_subtitle("")
            self._title_label.set_text("Nothing Playing")
            self._artist_label.set_text("")
            self._current_thumb_url = None
            self._art_stack.set_visible_child_name("placeholder")
            self._backdrop_picture.set_paintable(None)
            self._like_btn.set_sensitive(False)
            self._download_btn.set_sensitive(False)
            return

        self._like_btn.set_sensitive(True)
        self._download_btn.set_sensitive(True)
        self._syncing_controls = True
        try:
            self._like_btn.set_active(bool(track.is_liked))
            if track.is_liked:
                self._like_btn.add_css_class("accent")
            else:
                self._like_btn.remove_css_class("accent")
        finally:
            self._syncing_controls = False

        self._header_title.set_subtitle(track.album or "")
        self._title_label.set_text(track.title or "Unknown Title")
        subtitle = track.artist_display
        if track.album:
            subtitle = f"{subtitle} • {track.album}"
        self._artist_label.set_text(subtitle)

        if track.duration_sec > 0:
            self._seek_adj.set_upper(max(1.0, float(track.duration_sec)))
            self._duration_label.set_text(format_duration(track.duration_sec))

        thumb = track.thumbnail_url
        self._current_thumb_url = thumb
        if not thumb:
            self._art_stack.set_visible_child_name("placeholder")
            self._backdrop_picture.set_paintable(None)
            return

        cached = self._artwork_cache.get_cached_path(thumb)
        if cached is not None:
            self._apply_artwork(cached, thumb)
            return

        self._art_stack.set_visible_child_name("placeholder")
        self._artwork_cache.fetch(
            thumb,
            lambda path, url=thumb: self._apply_artwork(path, url)
            if self._current_thumb_url == url
            else None,
        )

    def _apply_artwork(self, path: Path, url: str) -> None:
        tex = ArtworkCache.load_scaled_texture(path, _HERO_ART_SIZE)
        if tex is not None:
            self._art_picture.set_paintable(tex)
            self._art_stack.set_visible_child_name("image")

        use_blur = True
        if self._settings is not None:
            try:
                use_blur = bool(self._settings.get_boolean("blurred-backdrop"))
            except Exception:
                use_blur = True

        if not use_blur:
            self._backdrop_picture.set_paintable(None)
            return

        def _on_blur(blurred: Gdk.Texture | None) -> None:
            if self._current_thumb_url == url:
                self._backdrop_picture.set_paintable(blurred)

        self._worker_pool.submit(_create_blurred_texture, path, on_success=_on_blur)

    def _on_state_changed(self, _player: Any, state_str: str) -> None:
        try:
            state = PlaybackState(state_str)
        except ValueError:
            state = PlaybackState.STOPPED
        self._update_play_icon(state)

    def _update_play_icon(self, state: PlaybackState) -> None:
        if state == PlaybackState.PLAYING:
            self._play_btn.set_icon_name("media-playback-pause-symbolic")
            self._play_btn.add_css_class("playing")
        elif state == PlaybackState.BUFFERING:
            self._play_btn.set_icon_name("content-loading-symbolic")
            self._play_btn.remove_css_class("playing")
        else:
            self._play_btn.set_icon_name("media-playback-start-symbolic")
            self._play_btn.remove_css_class("playing")

    def _on_duration_changed(self, _player: Any, duration_sec: float) -> None:
        if duration_sec > 0:
            self._seek_adj.set_upper(max(1.0, float(duration_sec)))
            self._duration_label.set_text(format_duration(duration_sec))

    def _on_position_updated(self, _player: Any, pos_sec: float, dur_sec: float) -> None:
        if dur_sec > 0:
            self._seek_adj.set_upper(max(1.0, float(dur_sec)))
            self._duration_label.set_text(format_duration(dur_sec))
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
        self._player.seek(self._seek_adj.get_value())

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

    def _on_volume_changed(self, adj: Gtk.Adjustment) -> None:
        if self._syncing_controls:
            return
        self._player.set_volume(max(0.0, min(1.0, float(adj.get_value()))))

    def _on_settings_volume_changed(self, _settings: Any, _key: str) -> None:
        if self._settings is None:
            return
        self._syncing_controls = True
        try:
            self._vol_adj.set_value(
                max(0.0, min(1.0, float(self._settings.get_double("volume"))))
            )
        finally:
            self._syncing_controls = False
