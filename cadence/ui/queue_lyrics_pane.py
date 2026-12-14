"""Right-hand Queue (Up Next) and Synced Lyrics pane."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gio", "2.0")
gi.require_version("GObject", "2.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango

from cadence.audio.player import AudioPlayer
from cadence.core.lyrics import LyricsService, active_line_index
from cadence.core.models import Lyrics, RepeatMode, Track
from cadence.core.workers import WorkerPool
from cadence.ui.artwork import ArtworkCache

logger = logging.getLogger("cadence.ui.queue_lyrics")


def _create_blurred_texture(image_path: Path) -> Gdk.Texture | None:
    """Create a soft ambient blurred texture off the main thread."""
    try:
        from PIL import Image, ImageFilter  # type: ignore[import-not-found]

        with Image.open(image_path) as img:
            rgba = img.convert("RGBA")
            rgba.thumbnail((96, 96))
            blurred = rgba.filter(ImageFilter.GaussianBlur(radius=12))
            w, h = blurred.size
            data = GLib.Bytes.new(blurred.tobytes())
            return Gdk.MemoryTexture.new(
                w, h, Gdk.MemoryFormat.R8G8B8A8, data, w * 4
            )
    except Exception:
        pass

    try:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(image_path), 24, 24, True)
        if pixbuf is not None:
            return Gdk.Texture.new_for_pixbuf(pixbuf)
    except Exception as exc:
        logger.debug("Backdrop blur fallback failed for %s: %s", image_path, exc)
    return None


class QueueLyricsPane(Gtk.Box):
    """Collapsible side pane with Up Next queue management and BitChord-style synced lyrics."""

    def __init__(
        self,
        *,
        player: AudioPlayer,
        lyrics_service: LyricsService,
        artwork_cache: ArtworkCache,
        worker_pool: WorkerPool,
        settings: Gio.Settings | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_size_request(300, -1)

        self._player = player
        self._lyrics_service = lyrics_service
        self._artwork_cache = artwork_cache
        self._worker_pool = worker_pool
        self._settings = settings

        self._current_lyrics: Lyrics | None = None
        self._current_lyrics_video_id: str | None = None
        self._active_lyric_idx: int = -1
        self._lyric_buttons: list[Gtk.Button] = []
        self._lyric_labels: list[Gtk.Label] = []
        self._current_thumb_url: str | None = None
        self._syncing_controls = False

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
        self._view_stack.set_vexpand(True)

        self._switcher = Adw.ViewSwitcher()
        self._switcher.set_stack(self._view_stack)
        self._switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header_box.append(self._switcher)
        self.append(header_box)
        self.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # --- Page 1: Up Next Queue ---
        queue_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        controls.set_margin_top(8)
        controls.set_margin_bottom(4)
        controls.set_margin_start(12)
        controls.set_margin_end(12)

        self._shuffle_btn = Gtk.ToggleButton()
        self._shuffle_btn.set_icon_name("media-playlist-shuffle-symbolic")
        self._shuffle_btn.add_css_class("flat")
        self._shuffle_btn.set_tooltip_text("Shuffle")
        self._shuffle_btn.connect("toggled", self._on_shuffle_toggled)
        controls.append(self._shuffle_btn)

        self._repeat_btn = Gtk.Button.new_from_icon_name("media-playlist-consecutive-symbolic")
        self._repeat_btn.add_css_class("flat")
        self._repeat_btn.set_tooltip_text("Repeat: Off")
        self._repeat_btn.connect("clicked", self._on_repeat_clicked)
        controls.append(self._repeat_btn)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        controls.append(spacer)

        autoplay_lbl = Gtk.Label(label="Autoplay")
        autoplay_lbl.add_css_class("caption")
        autoplay_lbl.add_css_class("dim-label")
        controls.append(autoplay_lbl)

        self._autoplay_switch = Gtk.Switch()
        self._autoplay_switch.set_valign(Gtk.Align.CENTER)
        self._autoplay_switch.set_tooltip_text("Automatically queue related songs")
        self._autoplay_switch.connect("notify::active", self._on_autoplay_toggled)
        controls.append(self._autoplay_switch)

        clear_btn = Gtk.Button.new_from_icon_name("edit-clear-all-symbolic")
        clear_btn.add_css_class("flat")
        clear_btn.set_tooltip_text("Clear Queue")
        clear_btn.connect("clicked", self._on_clear_queue_clicked)
        controls.append(clear_btn)

        queue_page.append(controls)
        queue_page.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        queue_scroll = Gtk.ScrolledWindow()
        queue_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        queue_scroll.set_vexpand(True)

        self._queue_list = Gtk.ListBox()
        self._queue_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self._queue_list.add_css_class("navigation-sidebar")
        self._queue_list.connect("row-activated", self._on_queue_row_activated)
        queue_scroll.set_child(self._queue_list)
        queue_page.append(queue_scroll)

        self._view_stack.add_titled_with_icon(
            queue_page, "queue", "Up Next", "view-list-symbolic"
        )

        # --- Page 2: Synced Lyrics with Ambient Backdrop ---
        self._lyrics_overlay = Gtk.Overlay()
        self._lyrics_overlay.add_css_class("cadence-ambient")

        self._backdrop_picture = Gtk.Picture()
        self._backdrop_picture.set_content_fit(Gtk.ContentFit.COVER)
        self._backdrop_picture.set_can_shrink(True)
        self._backdrop_picture.set_opacity(0.28)
        self._backdrop_picture.set_visible(self._is_blurred_backdrop_enabled())
        self._lyrics_overlay.set_child(self._backdrop_picture)

        self._lyrics_scroll = Gtk.ScrolledWindow()
        self._lyrics_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._lyrics_scroll.set_vexpand(True)

        self._lyrics_container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=6
        )
        self._lyrics_container.set_margin_top(16)
        self._lyrics_container.set_margin_bottom(28)
        self._lyrics_container.set_margin_start(14)
        self._lyrics_container.set_margin_end(14)

        self._lyrics_source_lbl = Gtk.Label()
        self._lyrics_source_lbl.set_xalign(0.0)
        self._lyrics_source_lbl.add_css_class("caption")
        self._lyrics_source_lbl.add_css_class("dim-label")
        self._lyrics_source_lbl.set_visible(False)
        self._lyrics_container.append(self._lyrics_source_lbl)

        self._lyrics_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._lyrics_container.append(self._lyrics_body)

        self._lyrics_scroll.set_child(self._lyrics_container)
        self._lyrics_overlay.add_overlay(self._lyrics_scroll)

        self._view_stack.add_titled_with_icon(
            self._lyrics_overlay, "lyrics", "Lyrics", "music-note-symbolic"
        )
        self.append(self._view_stack)

    def _connect_signals(self) -> None:
        self._player.connect("queue-changed", lambda _p: self._on_queue_changed())
        self._player.connect("track-changed", self._on_track_changed)
        self._player.connect("position-updated", self._on_position_updated)
        if self._settings is not None:
            self._settings.connect(
                "changed::blurred-backdrop",
                lambda *_: self._update_backdrop_visibility(),
            )
            self._settings.connect(
                "changed::lrclib-enabled",
                lambda *_: self._reload_current_lyrics(),
            )

    def show_lyrics_tab(self) -> None:
        self._view_stack.set_visible_child_name("lyrics")

    def show_queue_tab(self) -> None:
        self._view_stack.set_visible_child_name("queue")

    def _is_blurred_backdrop_enabled(self) -> bool:
        if self._settings is None:
            return True
        try:
            return bool(self._settings.get_boolean("blurred-backdrop"))
        except Exception:
            return True

    def _update_backdrop_visibility(self) -> None:
        enabled = self._is_blurred_backdrop_enabled()
        self._backdrop_picture.set_visible(enabled)
        if enabled:
            self._update_backdrop_for_track(self._player.current_track)

    def _on_queue_changed(self) -> None:
        self._sync_playback_controls()
        self._refresh_queue_list()

    def _on_track_changed(self, _player: Any, track: Track | None) -> None:
        self._refresh_queue_list()
        self._load_lyrics_for_track(track)
        self._update_backdrop_for_track(track)

    def _sync_playback_controls(self) -> None:
        q = self._player.queue
        self._syncing_controls = True
        try:
            self._shuffle_btn.set_active(q.shuffle)
            self._autoplay_switch.set_active(q.autoplay)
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
        self._player.queue.set_shuffle(btn.get_active())
        self._player.emit("queue-changed")

    def _on_repeat_clicked(self, _btn: Gtk.Button) -> None:
        cur = self._player.queue.repeat_mode
        order = [RepeatMode.OFF, RepeatMode.ALL, RepeatMode.ONE]
        nxt = order[(order.index(cur) + 1) % len(order)]
        self._player.queue.repeat_mode = nxt
        self._player.emit("queue-changed")

    def _on_autoplay_toggled(self, sw: Gtk.Switch, _pspec: Any) -> None:
        if self._syncing_controls:
            return
        self._player.queue.autoplay = sw.get_active()
        self._player.emit("queue-changed")

    def _on_clear_queue_clicked(self, _btn: Gtk.Button) -> None:
        self._player.stop()
        self._player.queue.set_queue([], start_index=0)
        self._player.emit("queue-changed")
        self._player.emit("track-changed", None)

    def _refresh_queue_list(self) -> None:
        while True:
            child = self._queue_list.get_first_child()
            if child is None:
                break
            self._queue_list.remove(child)

        tracks = self._player.queue.tracks
        cur_idx = self._player.queue.current_index

        if not tracks:
            empty = Adw.StatusPage()
            empty.set_icon_name("view-list-symbolic")
            empty.set_title("Queue Empty")
            empty.set_description("Play any song, album, or playlist to fill Up Next.")
            self._queue_list.append(empty)
            return

        for idx, track in enumerate(tracks):
            row = Gtk.ListBoxRow()
            row.set_activatable(True)
            row._queue_index = idx  # type: ignore[attr-defined]

            hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            hbox.set_margin_top(6)
            hbox.set_margin_bottom(6)
            hbox.set_margin_start(8)
            hbox.set_margin_end(6)

            is_current = idx == cur_idx
            idx_widget: Gtk.Widget
            if is_current:
                icon = Gtk.Image.new_from_icon_name("media-playback-start-symbolic")
                icon.add_css_class("accent")
                idx_widget = icon
            else:
                num_lbl = Gtk.Label(label=str(idx + 1))
                num_lbl.add_css_class("dim-label")
                num_lbl.add_css_class("numeric")
                num_lbl.set_size_request(20, -1)
                idx_widget = num_lbl
            hbox.append(idx_widget)

            text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            text_box.set_hexpand(True)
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
            a_lbl.add_css_class("dim-label")
            a_lbl.add_css_class("caption")
            text_box.append(a_lbl)
            hbox.append(text_box)

            up_btn = Gtk.Button.new_from_icon_name("go-up-symbolic")
            up_btn.add_css_class("flat")
            up_btn.set_sensitive(idx > 0)
            up_btn.set_tooltip_text("Move Up")
            up_btn.connect("clicked", self._on_move_item, idx, idx - 1)
            hbox.append(up_btn)

            down_btn = Gtk.Button.new_from_icon_name("go-down-symbolic")
            down_btn.add_css_class("flat")
            down_btn.set_sensitive(idx + 1 < len(tracks))
            down_btn.set_tooltip_text("Move Down")
            down_btn.connect("clicked", self._on_move_item, idx, idx + 1)
            hbox.append(down_btn)

            rm_btn = Gtk.Button.new_from_icon_name("list-remove-symbolic")
            rm_btn.add_css_class("flat")
            rm_btn.set_tooltip_text("Remove from Queue")
            rm_btn.connect("clicked", self._on_remove_item, idx)
            hbox.append(rm_btn)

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

    def _on_move_item(self, _btn: Gtk.Button, from_idx: int, to_idx: int) -> None:
        self._player.queue.move(from_idx, to_idx)
        self._player.emit("queue-changed")

    def _on_remove_item(self, _btn: Gtk.Button, idx: int) -> None:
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
        q = self._player.queue
        tracks = q.tracks
        if not (0 <= idx < len(tracks)):
            return
        if idx > 0:
            q.jump_to(idx - 1)
            self._player.next()
            self._player.emit("queue-changed")
            return
        if not q.shuffle:
            self._player.play_queue(tracks, start_index=0)
            return
        # Preserve existing shuffled order while starting at index 0
        was_shuffle = q.shuffle
        orig_order = list(q._original_order)  # noqa: SLF001
        q._shuffle = False  # noqa: SLF001 - avoid re-shuffling active list
        try:
            self._player.play_queue(tracks, start_index=0)
        finally:
            q._shuffle = was_shuffle  # noqa: SLF001
            q._original_order = orig_order  # noqa: SLF001
        self._player.emit("queue-changed")

    # ------------------------------------------------------------------
    # Lyrics & Ambient Backdrop
    # ------------------------------------------------------------------

    def _update_backdrop_for_track(self, track: Track | None) -> None:
        if track is None or not track.thumbnail_url or not self._is_blurred_backdrop_enabled():
            self._current_thumb_url = None
            self._backdrop_picture.set_paintable(None)
            return

        thumb = track.thumbnail_url
        self._current_thumb_url = thumb

        def _render(path: Path) -> None:
            self._worker_pool.submit(
                _create_blurred_texture,
                path,
                on_success=lambda tex: (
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

        if track is None:
            self._current_lyrics_video_id = None
            empty = Adw.StatusPage()
            empty.set_icon_name("music-note-symbolic")
            empty.set_title("No Track Playing")
            empty.set_description("Lyrics will appear here during playback.")
            self._lyrics_body.append(empty)
            return

        self._current_lyrics_video_id = track.video_id
        loading = Gtk.Spinner()
        loading.set_spinning(True)
        loading.set_halign(Gtk.Align.CENTER)
        loading.set_margin_top(24)
        self._lyrics_body.append(loading)

        expected_id = track.video_id

        def _on_loaded(lyrics: Lyrics | None) -> None:
            if self._current_lyrics_video_id != expected_id:
                return
            self._render_lyrics(lyrics)

        def _on_error(_exc: Exception) -> None:
            if self._current_lyrics_video_id != expected_id:
                return
            self._render_lyrics(None)

        self._worker_pool.submit(
            self._lyrics_service.get_lyrics,
            track,
            on_success=_on_loaded,
            on_error=_on_error,
            cancel_key="lyrics-fetch",
        )

    def _render_lyrics(self, lyrics: Lyrics | None) -> None:
        self._clear_lyrics_body()
        self._current_lyrics = lyrics

        if lyrics is None or (not lyrics.synced_lines and not lyrics.plain_text):
            self._lyrics_source_lbl.set_visible(False)
            empty = Adw.StatusPage()
            empty.set_icon_name("music-note-symbolic")
            empty.set_title("No Lyrics Found")
            empty.set_description("Lyrics are unavailable for this track.")
            self._lyrics_body.append(empty)
            return

        source_name = "LRCLIB" if lyrics.source == "lrclib" else "YouTube Music"
        mode_tag = "Synced Lyrics" if lyrics.is_synced else "Lyrics"
        self._lyrics_source_lbl.set_text(f"{mode_tag} • {source_name}")
        self._lyrics_source_lbl.set_visible(True)

        if lyrics.is_synced:
            for idx, line in enumerate(lyrics.synced_lines):
                btn = Gtk.Button()
                btn.add_css_class("flat")
                btn.add_css_class("lyric-line")
                btn.add_css_class("lyric-line-dimmed")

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

            self._sync_active_lyric_line(self._player.position)
        elif lyrics.plain_text:
            plain_lbl = Gtk.Label(label=lyrics.plain_text)
            plain_lbl.set_wrap(True)
            plain_lbl.set_xalign(0.0)
            plain_lbl.set_selectable(True)
            plain_lbl.add_css_class("lyric-line")
            self._lyrics_body.append(plain_lbl)

    def _on_lyric_clicked(self, _btn: Gtk.Button, time_sec: float) -> None:
        self._player.seek(time_sec)

    def _on_position_updated(
        self, _player: Any, pos_sec: float, _dur_sec: float
    ) -> None:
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
        if 0 <= idx < len(self._lyric_buttons):
            cur_btn = self._lyric_buttons[idx]
            cur_btn.remove_css_class("lyric-line-dimmed")
            cur_btn.add_css_class("lyric-line-active")
            self._scroll_lyric_into_view(cur_btn)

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
        vadj.set_value(max(0.0, min(target_y, max_val)))
