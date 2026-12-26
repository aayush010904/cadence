"""Expandable Metrolist-inspired Now Playing view in native GNOME / Libadwaita style."""

from __future__ import annotations

from pathlib import Path
import time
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
from cadence.core.ytm_client import AuthExpiredError, YTMClient
from cadence.ui.artwork import ArtworkCache
from cadence.ui.dialogs.playlist_dialog import AddToPlaylistDialog
from cadence.ui.errors import friendly_error_message
from cadence.ui.player_bar import format_duration
from cadence.ui.queue_lyrics_pane import QueueLyricsPane

_HERO_ART_WIDE = 340
_HERO_ART_COMPACT = 220


class NowPlayingView(Gtk.Overlay):
    """Immersive Metrolist-inspired Now Playing view with native Libadwaita surfaces."""

    def __init__(
        self,
        *,
        player: AudioPlayer,
        lyrics_service: LyricsService,
        artwork_cache: ArtworkCache,
        worker_pool: WorkerPool,
        settings: Gio.Settings | None,
        on_collapse: Callable[[], None],
        on_toggle_fullscreen: Callable[[], None] | None = None,
        on_open_artist_ref: Callable[[str, str | None], None] | None = None,
        on_open_album_ref: Callable[[str, str | None, list[str] | None, str | None], None] | None = None,
        ytm_client: YTMClient | None = None,
        storage: Storage | None = None,
        stream_resolver: StreamResolver | None = None,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        self.add_css_class("cadence-now-playing")
        self.set_overflow(Gtk.Overflow.HIDDEN)

        self._player = player
        self._lyrics_service = lyrics_service
        self._artwork_cache = artwork_cache
        self._worker_pool = worker_pool
        self._settings = settings
        self._on_collapse = on_collapse
        self._on_toggle_fullscreen = on_toggle_fullscreen
        self._on_open_artist_ref = on_open_artist_ref
        self._on_open_album_ref = on_open_album_ref
        self._ytm_client = ytm_client
        self._storage = storage
        self._stream_resolver = stream_resolver
        self._on_toast = on_toast

        self._user_scrub_until: float = 0.0
        self._seek_debounce_id: int | None = None
        self._pending_seek_target: float = 0.0
        self._current_duration: float = 0.0
        self._last_elapsed_text: str = "0:00"
        self._last_duration_text: str = "0:00"
        self._latest_pos_sec: float = 0.0
        self._latest_dur_sec: float = 0.0
        self._current_thumb_url: str | None = None
        self._current_track: Track | None = None
        self._syncing_controls = False
        self._last_nonzero_vol: float = max(0.25, self._player.volume)
        self._is_compact = False
        self._scale_factor = 1.0
        self._hero_art_size = _HERO_ART_WIDE

        self._build_ui()
        self._connect_signals()
        self._sync_initial_state()

    def _build_ui(self) -> None:
        # Full-bleed blurred ambient artwork backdrop
        self._backdrop_picture = Gtk.Picture()
        self._backdrop_picture.set_content_fit(Gtk.ContentFit.COVER)
        self._backdrop_picture.set_can_shrink(True)
        self._backdrop_picture.set_can_target(False)
        self._backdrop_picture.set_opacity(0.90)
        self._backdrop_picture.set_hexpand(True)
        self._backdrop_picture.set_vexpand(True)
        self.set_child(self._backdrop_picture)

        fg_toolbar = Adw.ToolbarView()
        fg_toolbar.add_css_class("cadence-np-scrim")
        fg_toolbar.set_hexpand(True)
        fg_toolbar.set_vexpand(True)

        # Top Bar: Cadence brand (left), Now Playing (center), Fullscreen + native buttons (right)
        header = Adw.HeaderBar()
        header.add_css_class("flat")
        header.set_show_end_title_buttons(True)

        left_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        left_hdr.set_valign(Gtk.Align.CENTER)

        brand_lbl = Gtk.Label(label="Cadence")
        brand_lbl.add_css_class("heading")
        brand_lbl.add_css_class("cadence-np-brand")
        brand_lbl.set_margin_start(6)
        left_hdr.append(brand_lbl)
        header.pack_start(left_hdr)

        self._header_title = Adw.WindowTitle.new("Now Playing", "")

        self._compact_stack = Adw.ViewStack()
        self._compact_stack.set_vhomogeneous(False)
        self._compact_stack.set_hhomogeneous(False)

        self._compact_switcher = Adw.ViewSwitcher()
        self._compact_switcher.set_stack(self._compact_stack)
        self._compact_switcher.set_policy(Adw.ViewSwitcherPolicy.NARROW)

        self._header_title_stack = Gtk.Stack()
        self._header_title_stack.set_vhomogeneous(False)
        self._header_title_stack.set_hhomogeneous(False)
        self._header_title_stack.add_named(self._header_title, "title")
        self._header_title_stack.add_named(self._compact_switcher, "switcher")
        self._header_title_stack.set_visible_child_name("title")
        header.set_title_widget(self._header_title_stack)

        self._fullscreen_btn = Gtk.Button.new_from_icon_name("view-fullscreen-symbolic")
        self._fullscreen_btn.add_css_class("flat")
        self._fullscreen_btn.add_css_class("circular")
        self._fullscreen_btn.add_css_class("cadence-np-circle-btn")
        self._fullscreen_btn.set_tooltip_text("Fullscreen (F11)")
        self._fullscreen_btn.connect(
            "clicked",
            lambda _b: self._on_toggle_fullscreen() if self._on_toggle_fullscreen else None,
        )
        header.pack_end(self._fullscreen_btn)

        fg_toolbar.add_top_bar(header)

        # --- Left Column: Compact Aspect-Preserving Player Stage (scales art smoothly without cropping) ---
        self._left_stage = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._left_stage.set_hexpand(True)
        self._left_stage.set_vexpand(True)

        self._left_clamp = Adw.Clamp()
        self._left_clamp.set_maximum_size(390)
        self._left_clamp.set_tightening_threshold(280)
        self._left_clamp.set_valign(Gtk.Align.FILL)
        self._left_clamp.set_vexpand(True)
        self._left_clamp.set_margin_top(10)
        self._left_clamp.set_margin_bottom(16)
        self._left_clamp.set_margin_start(28)
        self._left_clamp.set_margin_end(20)

        left_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=11)
        left_box.set_valign(Gtk.Align.FILL)
        left_box.set_halign(Gtk.Align.FILL)
        left_box.set_vexpand(True)

        # Aspect-preserving Hero Cover Art: shrinks/grows dynamically on resize, NEVER crops!
        self._art_aspect = Gtk.AspectFrame(
            xalign=0.5, yalign=0.5, ratio=1.0, obey_child=False
        )
        self._art_aspect.set_hexpand(True)
        self._art_aspect.set_vexpand(True)
        self._art_aspect.set_size_request(140, 140)

        self._art_frame = Gtk.Box()
        self._art_frame.set_halign(Gtk.Align.FILL)
        self._art_frame.set_valign(Gtk.Align.FILL)
        self._art_frame.set_hexpand(True)
        self._art_frame.set_vexpand(True)
        self._art_frame.add_css_class("cadence-hero-art")
        self._art_frame.set_overflow(Gtk.Overflow.HIDDEN)

        self._art_stack = Gtk.Stack()
        self._art_stack.set_hexpand(True)
        self._art_stack.set_vexpand(True)
        placeholder = Gtk.Image.new_from_icon_name("audio-x-generic-symbolic")
        placeholder.set_pixel_size(72)
        placeholder.add_css_class("dimmed")
        self._art_stack.add_named(placeholder, "placeholder")

        self._art_picture = Gtk.Picture()
        self._art_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self._art_picture.set_can_shrink(True)
        self._art_picture.set_hexpand(True)
        self._art_picture.set_vexpand(True)
        self._art_stack.add_named(self._art_picture, "image")
        self._art_stack.set_visible_child_name("placeholder")
        self._art_frame.append(self._art_stack)
        self._art_aspect.set_child(self._art_frame)
        left_box.append(self._art_aspect)

        # Compact Metadata Row: Title + plain clickable Artist • Album text on left, compact actions on right
        meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        meta_row.set_valign(Gtk.Align.CENTER)

        meta_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        meta_text.set_hexpand(True)

        self._title_label = Gtk.Label(label="Nothing Playing")
        self._title_label.add_css_class("title-2")
        self._title_label.set_xalign(0.0)
        self._title_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._title_label.set_max_width_chars(26)
        meta_text.append(self._title_label)

        sub_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        sub_row.set_halign(Gtk.Align.START)

        self._artist_chip = Gtk.Button()
        self._artist_chip.add_css_class("flat")
        self._artist_chip.add_css_class("cadence-np-inline-link")
        self._artist_chip.set_tooltip_text("View Artist")
        self._artist_label = Gtk.Label(label="")
        self._artist_label.set_xalign(0.0)
        self._artist_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._artist_label.set_max_width_chars(20)
        self._artist_chip.set_child(self._artist_label)
        self._artist_chip.connect("clicked", self._on_artist_chip_clicked)
        self._artist_chip.set_visible(False)
        sub_row.append(self._artist_chip)

        self._sub_sep = Gtk.Label(label="•")
        self._sub_sep.add_css_class("dimmed")
        self._sub_sep.set_visible(False)
        sub_row.append(self._sub_sep)

        self._album_chip = Gtk.Button()
        self._album_chip.add_css_class("flat")
        self._album_chip.add_css_class("cadence-np-inline-link")
        self._album_chip.set_tooltip_text("View Album")
        self._album_label = Gtk.Label(label="")
        self._album_label.set_xalign(0.0)
        self._album_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._album_label.set_max_width_chars(20)
        self._album_chip.set_child(self._album_label)
        self._album_chip.connect("clicked", self._on_album_chip_clicked)
        self._album_chip.set_visible(False)
        sub_row.append(self._album_chip)
        meta_text.append(sub_row)

        meta_row.append(meta_text)

        self._like_btn = Gtk.ToggleButton()
        self._like_btn.set_icon_name("non-starred-symbolic")
        self._like_btn.add_css_class("flat")
        self._like_btn.add_css_class("circular")
        self._like_btn.add_css_class("cadence-np-circle-btn")
        self._like_btn.set_valign(Gtk.Align.CENTER)
        self._like_btn.set_tooltip_text("Like Song")
        self._like_btn.connect("toggled", self._on_like_toggled)
        meta_row.append(self._like_btn)

        self._playlist_btn = Gtk.Button.new_from_icon_name("list-add-symbolic")
        self._playlist_btn.add_css_class("flat")
        self._playlist_btn.add_css_class("circular")
        self._playlist_btn.add_css_class("cadence-np-circle-btn")
        self._playlist_btn.set_valign(Gtk.Align.CENTER)
        self._playlist_btn.set_tooltip_text("Add to Playlist…")
        self._playlist_btn.connect("clicked", self._on_add_to_playlist_clicked)
        meta_row.append(self._playlist_btn)

        self._download_btn = Gtk.Button.new_from_icon_name("folder-download-symbolic")
        self._download_btn.add_css_class("flat")
        self._download_btn.add_css_class("circular")
        self._download_btn.add_css_class("cadence-np-circle-btn")
        self._download_btn.set_valign(Gtk.Align.CENTER)
        self._download_btn.set_tooltip_text("Download for Offline")
        self._download_btn.connect("clicked", self._on_download_clicked)
        meta_row.append(self._download_btn)

        left_box.append(meta_row)

        # Metrolist "Slim-Cut" Seek Bar
        seek_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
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
        gesture.connect("released", self._on_seek_released)
        self._seek_scale.add_controller(gesture)
        self._seek_scale.connect("change-value", self._on_seek_change_value)
        seek_col.append(self._seek_scale)

        time_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._elapsed_label = Gtk.Label(label="0:00")
        self._elapsed_label.add_css_class("numeric")
        self._elapsed_label.add_css_class("caption")
        self._elapsed_label.add_css_class("dimmed")
        self._elapsed_label.set_hexpand(True)
        self._elapsed_label.set_xalign(0.0)
        time_row.append(self._elapsed_label)

        self._duration_label = Gtk.Label(label="0:00")
        self._duration_label.add_css_class("numeric")
        self._duration_label.add_css_class("caption")
        self._duration_label.add_css_class("dimmed")
        time_row.append(self._duration_label)
        seek_col.append(time_row)
        left_box.append(seek_col)

        # Expressive Transport Row
        transport = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        transport.set_halign(Gtk.Align.CENTER)

        self._shuffle_btn = Gtk.ToggleButton()
        self._shuffle_btn.set_icon_name("media-playlist-shuffle-symbolic")
        self._shuffle_btn.add_css_class("flat")
        self._shuffle_btn.add_css_class("circular")
        self._shuffle_btn.set_tooltip_text("Shuffle: Off")
        self._shuffle_btn.connect("toggled", self._on_shuffle_toggled)
        transport.append(self._shuffle_btn)

        prev_btn = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic")
        prev_btn.add_css_class("flat")
        prev_btn.add_css_class("circular")
        prev_btn.add_css_class("cadence-transport-btn")
        prev_btn.set_tooltip_text("Previous Track")
        prev_btn.connect("clicked", lambda _b: self._player.previous())
        transport.append(prev_btn)

        self._play_btn = Gtk.Button.new_from_icon_name("media-playback-start-symbolic")
        self._play_btn.add_css_class("cadence-np-play-pill")
        self._play_btn.add_css_class("cadence-metrolist-play-btn")
        self._play_btn.set_tooltip_text("Play (Space)")
        self._play_btn.connect("clicked", lambda _b: self._player.toggle_play_pause())
        transport.append(self._play_btn)

        next_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
        next_btn.add_css_class("flat")
        next_btn.add_css_class("circular")
        next_btn.add_css_class("cadence-transport-btn")
        next_btn.set_tooltip_text("Next Track")
        next_btn.connect("clicked", lambda _b: self._player.next())
        transport.append(next_btn)

        self._repeat_btn = Gtk.Button.new_from_icon_name("media-playlist-consecutive-symbolic")
        self._repeat_btn.add_css_class("flat")
        self._repeat_btn.add_css_class("circular")
        self._repeat_btn.set_tooltip_text("Repeat: Off")
        self._repeat_btn.connect("clicked", self._on_repeat_clicked)
        transport.append(self._repeat_btn)

        left_box.append(transport)

        # Inline Volume Row with Mute Toggle
        vol_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        vol_row.set_margin_top(4)

        self._vol_mute_btn = Gtk.Button.new_from_icon_name("audio-volume-low-symbolic")
        self._vol_mute_btn.add_css_class("flat")
        self._vol_mute_btn.add_css_class("circular")
        self._vol_mute_btn.set_tooltip_text("Mute / Unmute")
        self._vol_mute_btn.connect("clicked", self._on_mute_clicked)
        vol_row.append(self._vol_mute_btn)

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
        vol_high.add_css_class("dimmed")
        vol_row.append(vol_high)
        left_box.append(vol_row)

        self._left_clamp.set_child(left_box)
        self._left_stage.append(self._left_clamp)

        # --- Right Column: Seamless Apple Music-inspired Lyrics & Up Next ---
        self._right_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._right_wrap.set_margin_top(4)
        self._right_wrap.set_margin_bottom(12)
        self._right_wrap.set_margin_start(12)
        self._right_wrap.set_margin_end(20)
        self._right_wrap.add_css_class("cadence-np-panel")
        self._right_wrap.set_overflow(Gtk.Overflow.HIDDEN)
        self._right_wrap.set_hexpand(True)
        self._right_wrap.set_vexpand(True)

        self._side_pane = QueueLyricsPane(
            player=self._player,
            lyrics_service=self._lyrics_service,
            artwork_cache=self._artwork_cache,
            worker_pool=self._worker_pool,
            settings=self._settings,
            on_open_artist_ref=self._open_artist_from_now_playing,
            on_open_album_ref=self._open_album_from_now_playing,
            on_toast=self._on_toast,
            embedded=True,
        )
        self._side_pane.set_size_request(260, -1)
        self._side_pane.set_vexpand(True)
        self._side_pane.show_lyrics_tab()
        self._right_wrap.append(self._side_pane)

        # Wide (two-column Paned) vs Compact (single-column ViewStack) container
        self._layout_stack = Gtk.Stack()
        self._layout_stack.set_vhomogeneous(False)
        self._layout_stack.set_hhomogeneous(False)
        self._layout_stack.set_vexpand(True)

        self._paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self._paned.set_wide_handle(True)
        self._paned.set_resize_start_child(True)
        self._paned.set_resize_end_child(True)
        self._paned.set_shrink_start_child(True)
        self._paned.set_shrink_end_child(True)
        self._paned.set_position(460)
        self._paned.set_start_child(self._left_stage)
        self._paned.set_end_child(self._right_wrap)

        self._layout_stack.add_named(self._paned, "wide")
        self._layout_stack.add_named(self._compact_stack, "compact")
        self._layout_stack.set_visible_child_name("wide")

        fg_toolbar.set_content(self._layout_stack)
        self.add_overlay(fg_toolbar)
        self.set_clip_overlay(fg_toolbar, True)

        # Anchor Collapse button in the bottom-right corner to match PlayerBar's expand chevron
        self._collapse_btn = Gtk.Button.new_from_icon_name("pan-down-symbolic")
        self._collapse_btn.add_css_class("flat")
        self._collapse_btn.add_css_class("circular")
        self._collapse_btn.add_css_class("cadence-np-circle-btn")
        self._collapse_btn.set_tooltip_text("Close Now Playing (Esc)")
        self._collapse_btn.set_halign(Gtk.Align.END)
        self._collapse_btn.set_valign(Gtk.Align.END)
        self._collapse_btn.set_margin_end(14)
        self._collapse_btn.set_margin_bottom(12)
        self._collapse_btn.connect("clicked", lambda _b: self._on_collapse())
        self.add_overlay(self._collapse_btn)

    def _open_artist_from_now_playing(self, name: str, channel_id: str | None) -> None:
        self._on_collapse()
        if self._on_open_artist_ref is not None:
            self._on_open_artist_ref(name, channel_id)

    def _open_album_from_now_playing(
        self,
        title: str,
        album_id: str | None,
        artists: list[str] | None,
        thumb: str | None,
    ) -> None:
        self._on_collapse()
        if self._on_open_album_ref is not None:
            self._on_open_album_ref(title, album_id, artists, thumb)

    def _on_artist_chip_clicked(self, btn: Gtk.Button) -> None:
        track = self._current_track
        if track is None or self._on_open_artist_ref is None:
            return
        pairs = track.artist_pairs
        if not pairs:
            return
        from cadence.ui.views.detail import present_artist_chooser

        present_artist_chooser(btn, pairs, self._open_artist_from_now_playing)

    def _on_album_chip_clicked(self, _btn: Gtk.Button) -> None:
        track = self._current_track
        if track is None or not track.album or self._on_open_album_ref is None:
            return
        self._open_album_from_now_playing(
            track.album, track.album_id, list(track.artists), track.thumbnail_url
        )

    def set_scale(self, scale_factor: float) -> None:
        """Dynamically adjust maximum player stage clamp width when UI scale changes."""
        self._scale_factor = max(0.85, min(1.3, float(scale_factor)))
        self._left_clamp.set_maximum_size(int(round(390 * self._scale_factor)))

    def set_compact(self, compact: bool) -> None:
        """Switch between wide two-column layout and compact single-column ViewStack."""
        if compact == self._is_compact:
            return
        self._is_compact = compact
        if compact:
            self._paned.set_start_child(None)
            self._paned.set_end_child(None)
            self._compact_stack.add_titled_with_icon(
                self._left_stage, "player", "Player", "media-playback-start-symbolic"
            )
            self._compact_stack.add_titled_with_icon(
                self._right_wrap, "pane", "Lyrics & Queue", "format-justify-left-symbolic"
            )
            self._left_clamp.set_margin_start(16)
            self._left_clamp.set_margin_end(16)
            self._header_title_stack.set_visible_child_name("switcher")
            self._layout_stack.set_visible_child_name("compact")
        else:
            self._compact_stack.remove(self._left_stage)
            self._compact_stack.remove(self._right_wrap)
            self._paned.set_start_child(self._left_stage)
            self._paned.set_end_child(self._right_wrap)
            self._left_clamp.set_margin_start(28)
            self._left_clamp.set_margin_end(20)
            self._header_title_stack.set_visible_child_name("title")
            self._layout_stack.set_visible_child_name("wide")

    def set_fullscreen_state(self, is_fullscreen: bool) -> None:
        """Update fullscreen toggle button icon and tooltip."""
        if is_fullscreen:
            self._fullscreen_btn.set_icon_name("view-restore-symbolic")
            self._fullscreen_btn.set_tooltip_text("Exit Fullscreen (F11)")
        else:
            self._fullscreen_btn.set_icon_name("view-fullscreen-symbolic")
            self._fullscreen_btn.set_tooltip_text("Fullscreen (F11)")

    def open_tab(self, tab: str) -> None:
        """Open 'queue' or 'lyrics' inside Now Playing."""
        if tab == "lyrics":
            self._side_pane.show_lyrics_tab()
        else:
            self._side_pane.show_queue_tab()
        if self._is_compact:
            self._compact_stack.set_visible_child_name("pane")

    def _connect_signals(self) -> None:
        self._player.connect("track-changed", self._on_track_changed)
        self._player.connect("track-liked-changed", self._on_track_liked_changed)
        self._player.connect("state-changed", self._on_state_changed)
        self._player.connect("position-updated", self._on_position_updated)
        self._player.connect("duration-changed", self._on_duration_changed)
        self._player.connect("queue-changed", lambda _p: self._sync_queue_controls())
        self.connect("map", self._on_mapped)
        if self._settings is not None:
            self._settings.connect("changed::volume", self._on_settings_volume_changed)
            self._settings.connect(
                "changed::blurred-backdrop",
                lambda *_: self._refresh_backdrop(),
            )

    def _on_mapped(self, _widget: Gtk.Widget) -> None:
        self._apply_position_ui(self._latest_pos_sec, self._latest_dur_sec)

    def _on_track_liked_changed(self, _player: Any, video_id: str, liked: bool) -> None:
        if self._current_track is not None and self._current_track.video_id == video_id:
            self._syncing_controls = True
            try:
                self._like_btn.set_active(liked)
                self._apply_like_style(liked)
            finally:
                self._syncing_controls = False

    def _sync_initial_state(self) -> None:
        self._update_track_display(self._player.current_track)
        self._update_play_icon(self._player.state)
        self._sync_queue_controls()
        self._update_volume_icon(self._player.volume)

    def _refresh_backdrop(self) -> None:
        track = self._player.current_track
        if track is None or not track.thumbnail_url:
            self._backdrop_picture.set_paintable(None)
            return
        cached = self._artwork_cache.get_cached_path(track.thumbnail_url)
        if cached is not None:
            self._apply_artwork(cached, track.thumbnail_url)

    def _sync_queue_controls(self) -> None:
        self._syncing_controls = True
        try:
            shuf = self._player.queue.shuffle
            self._shuffle_btn.set_active(shuf)
            if shuf:
                self._shuffle_btn.add_css_class("accent")
                self._shuffle_btn.set_tooltip_text("Shuffle: On")
            else:
                self._shuffle_btn.remove_css_class("accent")
                self._shuffle_btn.set_tooltip_text("Shuffle: Off")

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
                self._repeat_btn.set_icon_name("media-playlist-consecutive-symbolic")
                self._repeat_btn.remove_css_class("accent")
                self._repeat_btn.set_tooltip_text("Repeat: Off")
        finally:
            self._syncing_controls = False

    def _apply_like_style(self, liked: bool) -> None:
        self._like_btn.set_icon_name(
            "emblem-favorite-symbolic" if liked else "non-starred-symbolic"
        )
        self._like_btn.set_tooltip_text("Remove from Liked Songs" if liked else "Like Song")
        if liked:
            self._like_btn.add_css_class("accent")
        else:
            self._like_btn.remove_css_class("accent")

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
                self._on_toast("Sign in to save Liked Songs")
            return
        liked = btn.get_active()
        rating = "LIKE" if liked else "INDIFFERENT"
        track.is_liked = liked
        self._apply_like_style(liked)
        self._player.notify_track_liked(track.video_id, liked)

        self._worker_pool.submit(
            self._ytm_client.rate_song,
            track.video_id,
            rating,
            on_success=lambda _ok: self._on_toast(
                "Added to Liked Songs" if liked else "Removed from Liked Songs"
            )
            if self._on_toast
            else None,
            on_error=lambda exc: self._on_toast(
                friendly_error_message(exc, context="like")
            )
            if self._on_toast
            else None,
        )

    def _on_add_to_playlist_clicked(self, _btn: Gtk.Button) -> None:
        track = self._player.current_track
        if track is None or self._ytm_client is None:
            return
        if not self._ytm_client.is_authenticated:
            if self._on_toast:
                self._on_toast("Sign in to add songs to playlists")
            return
        dlg = AddToPlaylistDialog(
            track=track,
            ytm_client=self._ytm_client,
            worker_pool=self._worker_pool,
            on_added=lambda title: self._on_toast(f"Added to '{title}'")
            if self._on_toast
            else None,
            on_error=lambda exc: self._on_toast(
                friendly_error_message(exc, context="playlist")
            )
            if self._on_toast
            else None,
        )
        root = self.get_root()
        dlg.present(root if isinstance(root, Gtk.Widget) else self)

    def _on_download_clicked(self, _btn: Gtk.Button) -> None:
        track = self._player.current_track
        if track is None or self._stream_resolver is None:
            return
        if self._on_toast:
            self._on_toast(f"Downloading '{track.title}'…")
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
            on_success=lambda _p: (
                self._sync_download_badge(track),
                self._on_toast(f"Downloaded '{track.title}'") if self._on_toast else None,
            ),
            on_error=lambda exc: self._on_toast(
                friendly_error_message(exc, context="download")
            )
            if self._on_toast
            else None,
        )

    def _sync_download_badge(self, track: Track | None) -> None:
        if track is None or self._storage is None:
            self._download_btn.set_icon_name("folder-download-symbolic")
            self._download_btn.remove_css_class("accent")
            self._download_btn.set_tooltip_text("Download for Offline")
            return
        has_local = (
            track.local_path is not None and track.local_path.is_file()
        ) or (self._storage.get_local_audio_path(track.video_id) is not None)
        if has_local:
            self._download_btn.set_icon_name("emblem-ok-symbolic")
            self._download_btn.add_css_class("accent")
            self._download_btn.set_tooltip_text("Downloaded for Offline")
        else:
            self._download_btn.set_icon_name("folder-download-symbolic")
            self._download_btn.remove_css_class("accent")
            self._download_btn.set_tooltip_text("Download for Offline")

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
        self._current_track = track
        if track is None:
            self._header_title.set_subtitle("")
            self._title_label.set_text("Nothing Playing")
            self._artist_label.set_text("")
            self._artist_chip.set_visible(False)
            self._sub_sep.set_visible(False)
            self._album_chip.set_visible(False)
            self._current_thumb_url = None
            self._art_stack.set_visible_child_name("placeholder")
            self._backdrop_picture.set_paintable(None)
            self._like_btn.set_sensitive(False)
            self._playlist_btn.set_sensitive(False)
            self._download_btn.set_sensitive(False)
            self._sync_download_badge(None)
            return

        self._like_btn.set_sensitive(True)
        self._playlist_btn.set_sensitive(self._ytm_client is not None)
        self._download_btn.set_sensitive(self._stream_resolver is not None)
        self._sync_download_badge(track)

        self._syncing_controls = True
        try:
            self._like_btn.set_active(bool(track.is_liked))
            self._apply_like_style(bool(track.is_liked))
        finally:
            self._syncing_controls = False

        self._header_title.set_subtitle("")
        self._title_label.set_text(track.title or "Unknown Title")
        self._artist_label.set_text(track.artist_display)
        has_artist = bool(track.artists)
        self._artist_chip.set_visible(has_artist)
        if track.album:
            self._album_label.set_text(track.album)
            self._sub_sep.set_visible(has_artist)
            self._album_chip.set_visible(True)
        else:
            self._sub_sep.set_visible(False)
            self._album_chip.set_visible(False)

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
        def _on_loaded(loaded: tuple[Gdk.Paintable, float] | None) -> None:
            if self._current_thumb_url != url or loaded is None:
                return
            paintable, aspect = loaded
            # Clamp extreme aspect ratios slightly while keeping full image uncropped
            self._art_aspect.set_ratio(max(0.65, min(1.85, aspect)))
            self._art_picture.set_paintable(paintable)
            self._art_stack.set_visible_child_name("image")

        self._artwork_cache.load_aspect_paintable_async(
            path, _on_loaded, max_pixel_size=900, logical_size=220
        )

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

        self._artwork_cache.load_blurred_texture_async(path, _on_blur)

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
            self._play_btn.add_css_class("playing")
        elif state == PlaybackState.BUFFERING:
            self._play_btn.set_icon_name("content-loading-symbolic")
            self._play_btn.set_tooltip_text("Buffering…")
            self._play_btn.remove_css_class("playing")
        else:
            self._play_btn.set_icon_name("media-playback-start-symbolic")
            self._play_btn.set_tooltip_text("Play (Space)")
            self._play_btn.remove_css_class("playing")

    def _on_duration_changed(self, _player: Any, duration_sec: float) -> None:
        if duration_sec > 0:
            self._latest_dur_sec = float(duration_sec)
            if self.get_mapped():
                self._apply_duration_ui(self._latest_dur_sec)

    def _apply_duration_ui(self, dur_sec: float) -> None:
        if dur_sec <= 0:
            return
        if abs(dur_sec - self._current_duration) > 0.05:
            self._current_duration = dur_sec
            self._seek_adj.set_upper(max(1.0, dur_sec))
        dur_text = format_duration(dur_sec)
        if dur_text != self._last_duration_text:
            self._last_duration_text = dur_text
            self._duration_label.set_text(dur_text)

    def _apply_position_ui(self, pos_sec: float, dur_sec: float) -> None:
        if dur_sec > 0:
            self._apply_duration_ui(dur_sec)
        if time.monotonic() >= self._user_scrub_until:
            self._seek_adj.set_value(max(0.0, min(pos_sec, self._seek_adj.get_upper())))
            elapsed_text = format_duration(pos_sec)
            if elapsed_text != self._last_elapsed_text:
                self._last_elapsed_text = elapsed_text
                self._elapsed_label.set_text(elapsed_text)

    def _on_position_updated(self, _player: Any, pos_sec: float, dur_sec: float) -> None:
        self._latest_pos_sec = float(pos_sec)
        if dur_sec > 0:
            self._latest_dur_sec = float(dur_sec)
        if not self.get_mapped():
            return
        self._apply_position_ui(self._latest_pos_sec, self._latest_dur_sec)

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

    def _on_volume_changed(self, adj: Gtk.Adjustment) -> None:
        if self._syncing_controls:
            return
        val = max(0.0, min(1.0, float(adj.get_value())))
        if val > 0.01:
            self._last_nonzero_vol = val
        self._update_volume_icon(val)
        self._player.set_volume(val)

    def _on_mute_clicked(self, _btn: Gtk.Button) -> None:
        cur = self._player.volume
        if cur > 0.01:
            self._last_nonzero_vol = cur
            self._player.set_volume(0.0)
            self._sync_volume_value(0.0)
        else:
            restore = self._last_nonzero_vol if self._last_nonzero_vol > 0.01 else 0.5
            self._player.set_volume(restore)
            self._sync_volume_value(restore)

    def _on_settings_volume_changed(self, _settings: Any, _key: str) -> None:
        if self._settings is None:
            return
        val = max(0.0, min(1.0, float(self._settings.get_double("volume"))))
        self._sync_volume_value(val)

    def _sync_volume_value(self, val: float) -> None:
        self._syncing_controls = True
        try:
            self._vol_adj.set_value(val)
            self._update_volume_icon(val)
        finally:
            self._syncing_controls = False

    def _update_volume_icon(self, volume: float) -> None:
        if volume <= 0.01:
            self._vol_mute_btn.set_icon_name("audio-volume-muted-symbolic")
            self._vol_mute_btn.set_tooltip_text("Unmute")
        else:
            self._vol_mute_btn.set_icon_name("audio-volume-low-symbolic")
            self._vol_mute_btn.set_tooltip_text("Mute")
