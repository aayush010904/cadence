"""Unified Album / Playlist / Artist detail view and shared card/track-row builders."""

from __future__ import annotations

import logging
import random
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gio, Gtk, Pango

from cadence.audio.player import AudioPlayer
from cadence.core.models import Album, Artist, AudioQuality, Playlist, Track
from cadence.core.storage import Storage
from cadence.core.stream_resolver import StreamResolver
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import AuthExpiredError, NetworkOfflineError, YTMClient
from cadence.ui.artwork import ArtworkCache
from cadence.ui.dialogs.playlist_dialog import AddToPlaylistDialog, PlaylistFormDialog
from cadence.ui.errors import friendly_error_message
from cadence.ui.player_bar import format_duration

logger = logging.getLogger("cadence.ui.detail")


def load_picture_async(
    picture: Gtk.Picture,
    stack: Gtk.Stack | None,
    url: str | None,
    artwork_cache: ArtworkCache,
    size: int = 160,
) -> None:
    """Populate a Gtk.Picture from ArtworkCache bounded strictly to `size` px."""
    picture._expected_art_url = url  # type: ignore[attr-defined]
    if not url:
        if stack is not None:
            stack.set_visible_child_name("placeholder")
        return

    cached = artwork_cache.get_cached_path(url)
    if cached is not None:
        tex = ArtworkCache.load_scaled_texture(cached, size)
        if tex is not None:
            picture.set_paintable(tex)
            if stack is not None:
                stack.set_visible_child_name("image")
            return

    if stack is not None:
        stack.set_visible_child_name("placeholder")

    def _on_ready(path: Path) -> None:
        if getattr(picture, "_expected_art_url", None) != url:
            return
        tex = ArtworkCache.load_scaled_texture(path, size)
        if tex is not None:
            picture.set_paintable(tex)
            if stack is not None:
                stack.set_visible_child_name("image")

    artwork_cache.fetch(url, _on_ready)


def make_art_box(
    *,
    size: int,
    url: str | None,
    artwork_cache: ArtworkCache,
    icon_name: str = "audio-x-generic-symbolic",
) -> Gtk.Box:
    """Create a strictly fixed-size rounded artwork container with placeholder fallback."""
    frame = Gtk.Box()
    frame.set_size_request(size, size)
    frame.set_halign(Gtk.Align.CENTER)
    frame.set_valign(Gtk.Align.CENTER)
    frame.set_hexpand(False)
    frame.set_vexpand(False)
    frame.add_css_class("cover-art")
    frame.set_overflow(Gtk.Overflow.HIDDEN)

    stack = Gtk.Stack()
    stack.set_size_request(size, size)

    placeholder = Gtk.Image.new_from_icon_name(icon_name)
    placeholder.set_pixel_size(max(18, size // 3))
    placeholder.add_css_class("dimmed")
    stack.add_named(placeholder, "placeholder")

    picture = Gtk.Picture()
    picture.set_size_request(size, size)
    picture.set_content_fit(Gtk.ContentFit.COVER)
    picture.set_can_shrink(True)
    stack.add_named(picture, "image")
    frame.append(stack)

    load_picture_async(picture, stack, url, artwork_cache, size=size)
    return frame


def make_media_card(
    item: Track | Album | Playlist | Artist,
    *,
    artwork_cache: ArtworkCache,
    on_open: Callable[[Track | Album | Playlist | Artist], None],
    on_play: Callable[[Track | Album | Playlist | Artist], None] | None = None,
) -> Gtk.Box:
    """Create a BitChord-style rounded cover card for a Track, Album, Playlist, or Artist."""
    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    card.add_css_class("album-card")
    card.set_size_request(164, -1)

    if isinstance(item, Artist):
        thumb_url = item.thumbnail_url
        title_text = item.name
        subtitle_text = item.subscribers or "Artist"
        icon_name = "avatar-default-symbolic"
    elif isinstance(item, Album):
        thumb_url = item.thumbnail_url
        title_text = item.title
        parts = [", ".join(item.artists)] if item.artists else []
        if item.year:
            parts.append(item.year)
        subtitle_text = " • ".join(p for p in parts if p) or "Album"
        icon_name = "media-optical-symbolic"
    elif isinstance(item, Playlist):
        thumb_url = item.thumbnail_url
        title_text = item.title
        subtitle_text = item.author or (
            f"{item.track_count} tracks" if item.track_count else "Playlist"
        )
        icon_name = "view-list-symbolic"
    else:
        thumb_url = item.thumbnail_url
        title_text = item.title
        subtitle_text = item.artist_display
        icon_name = "audio-x-generic-symbolic"

    overlay = Gtk.Overlay()
    art_box = make_art_box(
        size=144,
        url=thumb_url,
        artwork_cache=artwork_cache,
        icon_name=icon_name,
    )
    overlay.set_child(art_box)

    if on_play is not None and not isinstance(item, Artist):
        play_btn = Gtk.Button.new_from_icon_name("media-playback-start-symbolic")
        play_btn.add_css_class("hover-play-btn")
        play_btn.set_halign(Gtk.Align.END)
        play_btn.set_valign(Gtk.Align.END)
        play_btn.set_margin_end(8)
        play_btn.set_margin_bottom(8)
        play_btn.set_tooltip_text("Play")
        play_btn.connect("clicked", lambda _b, obj=item: on_play(obj))
        overlay.add_overlay(play_btn)

    # Clicking the card/cover opens (or plays for Track)
    click = Gtk.GestureClick()
    click.connect("released", lambda _g, _n, _x, _y, obj=item: on_open(obj))
    card.add_controller(click)
    card.append(overlay)

    title_lbl = Gtk.Label(label=title_text)
    title_lbl.set_xalign(0.0)
    title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
    title_lbl.set_max_width_chars(18)
    title_lbl.add_css_class("heading")
    card.append(title_lbl)

    sub_lbl = Gtk.Label(label=subtitle_text)
    sub_lbl.set_xalign(0.0)
    sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
    sub_lbl.set_max_width_chars(20)
    sub_lbl.add_css_class("dimmed")
    sub_lbl.add_css_class("caption")
    card.append(sub_lbl)

    return card


def _quality_from_settings(settings: Gio.Settings | None) -> AudioQuality:
    if settings is None:
        return AudioQuality.BEST
    try:
        return AudioQuality(settings.get_string("audio-quality"))
    except Exception:
        return AudioQuality.BEST


def make_track_row(
    track: Track,
    *,
    index: int | None = None,
    artwork_cache: ArtworkCache,
    storage: Storage,
    ytm_client: YTMClient,
    stream_resolver: StreamResolver,
    player: AudioPlayer,
    worker_pool: WorkerPool,
    settings: Gio.Settings | None = None,
    owned_playlist_id: str | None = None,
    on_play: Callable[[Track], None],
    on_open_album: Callable[[Album], None] | None = None,
    on_auth_expired: Callable[[], None] | None = None,
    on_toast: Callable[[str], None] | None = None,
    on_removed_from_playlist: Callable[[Track], None] | None = None,
    on_download_changed: Callable[[Track], None] | None = None,
) -> Gtk.ListBoxRow:
    """Create a rich track row with artwork, local badge, like button, and context menu."""
    row = Gtk.ListBoxRow()
    row.set_activatable(True)
    row._track = track  # type: ignore[attr-defined]

    hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    hbox.set_margin_top(6)
    hbox.set_margin_bottom(6)
    hbox.set_margin_start(10)
    hbox.set_margin_end(10)

    if index is not None:
        idx_lbl = Gtk.Label(label=str(index + 1))
        idx_lbl.add_css_class("dimmed")
        idx_lbl.add_css_class("numeric")
        idx_lbl.set_size_request(26, -1)
        hbox.append(idx_lbl)

    art = make_art_box(size=44, url=track.thumbnail_url, artwork_cache=artwork_cache)
    hbox.append(art)

    meta_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    meta_box.set_hexpand(True)
    meta_box.set_valign(Gtk.Align.CENTER)

    title_lbl = Gtk.Label(label=track.title)
    title_lbl.set_xalign(0.0)
    title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
    title_lbl.add_css_class("heading")
    meta_box.append(title_lbl)

    sub_parts = [track.artist_display]
    if track.album:
        sub_parts.append(track.album)
    sub_lbl = Gtk.Label(label=" • ".join(sub_parts))
    sub_lbl.set_xalign(0.0)
    sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
    sub_lbl.add_css_class("dimmed")
    sub_lbl.add_css_class("caption")
    meta_box.append(sub_lbl)
    hbox.append(meta_box)

    is_local = (
        track.local_path is not None and track.local_path.is_file()
    ) or (storage.get_local_audio_path(track.video_id) is not None)
    dl_badge = Gtk.Image.new_from_icon_name("emblem-ok-symbolic")
    dl_badge.set_tooltip_text("Available offline")
    dl_badge.add_css_class("accent")
    dl_badge.set_visible(is_local)
    hbox.append(dl_badge)

    dur_lbl = Gtk.Label(
        label=format_duration(track.duration_sec) if track.duration_sec > 0 else ""
    )
    dur_lbl.add_css_class("dimmed")
    dur_lbl.add_css_class("numeric")
    dur_lbl.add_css_class("caption")
    hbox.append(dur_lbl)

    like_btn = Gtk.Button.new_from_icon_name(
        "emblem-favorite-symbolic" if track.is_liked else "non-starred-symbolic"
    )
    like_btn.add_css_class("flat")
    like_btn.add_css_class("circular")
    like_btn.set_tooltip_text("Unlike" if track.is_liked else "Like")
    if track.is_liked:
        like_btn.add_css_class("accent")

    def _toggle_like(_btn: Gtk.Button | None = None) -> None:
        new_liked = not track.is_liked
        rating = "LIKE" if new_liked else "INDIFFERENT"

        def _done(_ok: bool) -> None:
            track.is_liked = new_liked
            like_btn.set_icon_name(
                "emblem-favorite-symbolic" if new_liked else "non-starred-symbolic"
            )
            like_btn.set_tooltip_text("Unlike" if new_liked else "Like")
            if new_liked:
                like_btn.add_css_class("accent")
            else:
                like_btn.remove_css_class("accent")
            if on_toast is not None:
                on_toast("Added to Liked Songs" if new_liked else "Removed from Liked Songs")

        def _err(exc: Exception) -> None:
            if isinstance(exc, AuthExpiredError) and on_auth_expired is not None:
                on_auth_expired()
            elif on_toast is not None:
                on_toast(friendly_error_message(exc, context="like"))

        worker_pool.submit(
            ytm_client.rate_song,
            track.video_id,
            rating,
            on_success=_done,
            on_error=_err,
        )

    like_btn.connect("clicked", _toggle_like)
    hbox.append(like_btn)

    menu_btn = Gtk.MenuButton()
    menu_btn.set_icon_name("view-more-symbolic")
    menu_btn.add_css_class("flat")
    menu_btn.add_css_class("circular")
    menu_btn.set_tooltip_text("Track Actions")

    popover = Gtk.Popover()
    pop_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    pop_box.set_margin_top(6)
    pop_box.set_margin_bottom(6)
    pop_box.set_margin_start(6)
    pop_box.set_margin_end(6)

    def _add_menu_action(label: str, cb: Callable[[], None]) -> Gtk.Button:
        b = Gtk.Button(label=label)
        b.add_css_class("flat")
        lbl = b.get_child()
        if isinstance(lbl, Gtk.Label):
            lbl.set_xalign(0.0)
        b.connect("clicked", lambda _btn: (popover.popdown(), cb()))
        pop_box.append(b)
        return b

    _add_menu_action("Play Now", lambda: on_play(track))
    _add_menu_action(
        "Play Next",
        lambda: (
            player.queue.play_next(track),
            player.emit("queue-changed"),
            on_toast(f"Playing '{track.title}' next") if on_toast else None,
        ),
    )
    _add_menu_action(
        "Add to Queue",
        lambda: (
            player.queue.add_to_queue(track),
            player.emit("queue-changed"),
            on_toast(f"Added '{track.title}' to queue") if on_toast else None,
        ),
    )
    _add_menu_action(
        "Like / Unlike",
        lambda: _toggle_like(),
    )

    def _open_add_to_playlist() -> None:
        dlg = AddToPlaylistDialog(
            track=track,
            ytm_client=ytm_client,
            worker_pool=worker_pool,
            on_added=lambda title: (
                on_toast(f"Added to '{title}'") if on_toast else None
            ),
            on_error=lambda exc: (
                on_auth_expired()
                if isinstance(exc, AuthExpiredError) and on_auth_expired
                else (
                    on_toast(friendly_error_message(exc, context="playlist"))
                    if on_toast
                    else None
                )
            ),
        )
        root = row.get_root()
        dlg.present(root if isinstance(root, Gtk.Widget) else row)

    _add_menu_action("Add to Playlist…", _open_add_to_playlist)

    dl_action_btn = Gtk.Button()
    dl_action_btn.add_css_class("flat")
    dl_lbl = dl_action_btn.get_child()
    if isinstance(dl_lbl, Gtk.Label):
        dl_lbl.set_xalign(0.0)

    def _sync_dl_btn_label() -> None:
        has_file = storage.get_local_audio_path(track.video_id) is not None
        dl_action_btn.set_label("Delete Download" if has_file else "Download Offline")
        dl_badge.set_visible(has_file)

    def _on_download_toggle(_b: Gtk.Button) -> None:
        popover.popdown()
        has_file = storage.get_local_audio_path(track.video_id) is not None
        if has_file:
            def _delete() -> None:
                storage.delete_download(track.video_id)
                track.local_path = None
                track.is_explicit_download = False

            def _deleted(_res: Any) -> None:
                _sync_dl_btn_label()
                if on_download_changed is not None:
                    on_download_changed(track)
                if on_toast is not None:
                    on_toast(f"Removed download for '{track.title}'")

            worker_pool.submit(_delete, on_success=_deleted)
        else:
            quality = _quality_from_settings(settings)
            if on_toast is not None:
                on_toast(f"Downloading '{track.title}'…")

            def _dl() -> Path:
                return stream_resolver.download_track(
                    track, quality=quality, explicit=True
                )

            def _done(path: Path) -> None:
                track.local_path = path
                track.is_explicit_download = True
                _sync_dl_btn_label()
                if on_download_changed is not None:
                    on_download_changed(track)
                if on_toast is not None:
                    on_toast(f"Downloaded '{track.title}'")

            def _err(exc: Exception) -> None:
                if on_toast is not None:
                    on_toast(friendly_error_message(exc, context="download"))

            worker_pool.submit(_dl, on_success=_done, on_error=_err)

    _sync_dl_btn_label()
    dl_action_btn.connect("clicked", _on_download_toggle)
    pop_box.append(dl_action_btn)

    def _start_radio() -> None:
        def _fetch() -> list[Track]:
            return ytm_client.get_watch_playlist(track.video_id, limit=25)

        def _done(radio_tracks: list[Track]) -> None:
            combined = [track] + [
                t for t in radio_tracks if t.video_id != track.video_id
            ]
            player.play_queue(combined, start_index=0)
            if on_toast is not None:
                on_toast(f"Started radio from '{track.title}'")

        def _err(exc: Exception) -> None:
            if isinstance(exc, NetworkOfflineError) and on_toast is not None:
                on_toast("Radio requires an internet connection")
            elif on_toast is not None:
                on_toast(friendly_error_message(exc, context="radio"))

        worker_pool.submit(_fetch, on_success=_done, on_error=_err)

    _add_menu_action("Start Radio", _start_radio)

    if track.album_id and on_open_album is not None:
        _add_menu_action(
            "Go to Album",
            lambda: on_open_album(
                Album(
                    browse_id=track.album_id or "",
                    title=track.album or "Album",
                    artists=list(track.artists),
                    thumbnail_url=track.thumbnail_url,
                )
            ),
        )

    if owned_playlist_id and track.set_video_id:
        def _remove_from_pl() -> None:
            item = {
                "videoId": track.video_id,
                "setVideoId": track.set_video_id or "",
            }

            def _done(_ok: bool) -> None:
                if on_removed_from_playlist is not None:
                    on_removed_from_playlist(track)
                if on_toast is not None:
                    on_toast(f"Removed '{track.title}' from playlist")

            worker_pool.submit(
                ytm_client.remove_playlist_items,
                owned_playlist_id,
                [item],
                on_success=_done,
                on_error=lambda exc: (
                    on_auth_expired()
                    if isinstance(exc, AuthExpiredError) and on_auth_expired
                    else (
                        on_toast(friendly_error_message(exc, context="playlist"))
                        if on_toast
                        else None
                    )
                ),
            )

        _add_menu_action("Remove from Playlist", _remove_from_pl)

    popover.set_child(pop_box)
    menu_btn.set_popover(popover)
    hbox.append(menu_btn)

    row.set_child(hbox)
    return row


class DetailView(Gtk.Box):
    """Unified Album, Playlist, and Artist detail view."""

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
        on_back: Callable[[], None],
        on_open_album: Callable[[Album], None],
        on_open_downloads: Callable[[], None],
        on_auth_expired: Callable[[], None],
        on_network_offline: Callable[[], None],
        on_toast: Callable[[str], None],
        on_playlist_deleted: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self._ytm_client = ytm_client
        self._storage = storage
        self._stream_resolver = stream_resolver
        self._player = player
        self._artwork_cache = artwork_cache
        self._worker_pool = worker_pool
        self._settings = settings
        self._on_back = on_back
        self._on_open_album = on_open_album
        self._on_open_downloads = on_open_downloads
        self._on_auth_expired = on_auth_expired
        self._on_network_offline = on_network_offline
        self._on_toast = on_toast
        self._on_playlist_deleted = on_playlist_deleted

        self._current_item: Album | Playlist | Artist | None = None
        self._load_generation = 0

        self._view_stack = Gtk.Stack()
        self._view_stack.set_vhomogeneous(False)
        self._view_stack.set_hhomogeneous(False)
        self._view_stack.set_vexpand(True)

        self._scroll = Gtk.ScrolledWindow()
        self._scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._scroll.set_propagate_natural_height(False)
        self._scroll.set_propagate_natural_width(False)
        self._scroll.set_vexpand(True)

        self._clamp = Adw.Clamp()
        self._clamp.set_maximum_size(960)
        self._clamp.set_margin_top(16)
        self._clamp.set_margin_bottom(28)
        self._clamp.set_margin_start(18)
        self._clamp.set_margin_end(18)

        self._root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        self._clamp.set_child(self._root_box)
        self._scroll.set_child(self._clamp)
        self._view_stack.add_named(self._scroll, "content")

        self._status_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._status_box.set_vexpand(True)
        self._view_stack.add_named(self._status_box, "status")

        self.append(self._view_stack)

    def _clear_body(self) -> None:
        for box in (self._root_box, self._status_box):
            while True:
                child = box.get_first_child()
                if child is None:
                    break
                box.remove(child)

    def _show_loading(self, title: str) -> None:
        self._clear_body()
        self._view_stack.set_visible_child_name("status")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        box.set_vexpand(True)
        spinner = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner()
        if hasattr(spinner, "set_spinning"):
            spinner.set_spinning(True)
        spinner.set_size_request(32, 32)
        box.append(spinner)
        lbl = Gtk.Label(label=f"Loading {title}…")
        lbl.add_css_class("dimmed")
        box.append(lbl)
        self._status_box.append(box)

    def show_album(self, album: Album) -> None:
        self._load_generation += 1
        gen = self._load_generation
        self._current_item = album
        if album.tracks:
            self._render_album(album)
            return

        self._show_loading(album.title or "Album")

        def _done(full: Album) -> None:
            if gen != self._load_generation:
                return
            self._current_item = full
            self._render_album(full)

        def _err(exc: Exception) -> None:
            if gen != self._load_generation:
                return
            self._render_error(exc)

        self._worker_pool.submit(
            self._ytm_client.get_album,
            album.browse_id,
            on_success=_done,
            on_error=_err,
        )

    def show_playlist(self, playlist: Playlist) -> None:
        self._load_generation += 1
        gen = self._load_generation
        self._current_item = playlist
        if playlist.tracks and playlist.is_downloaded:
            self._render_playlist(playlist)
            return

        self._show_loading(playlist.title or "Playlist")

        def _done(full: Playlist) -> None:
            if gen != self._load_generation:
                return
            self._current_item = full
            self._render_playlist(full)

        def _err(exc: Exception) -> None:
            if gen != self._load_generation:
                return
            if playlist.tracks:
                self._render_playlist(playlist)
            else:
                self._render_error(exc)

        self._worker_pool.submit(
            self._ytm_client.get_playlist,
            playlist.playlist_id,
            on_success=_done,
            on_error=_err,
        )

    def show_artist(self, artist: Artist) -> None:
        self._load_generation += 1
        gen = self._load_generation
        self._current_item = artist
        if artist.top_songs or artist.albums:
            self._render_artist(artist)
            return

        self._show_loading(artist.name or "Artist")

        def _done(full: Artist) -> None:
            if gen != self._load_generation:
                return
            self._current_item = full
            self._render_artist(full)

        def _err(exc: Exception) -> None:
            if gen != self._load_generation:
                return
            self._render_error(exc)

        self._worker_pool.submit(
            self._ytm_client.get_artist,
            artist.channel_id,
            on_success=_done,
            on_error=_err,
        )

    def _retry_current(self) -> None:
        item = self._current_item
        if isinstance(item, Album):
            self.show_album(item)
        elif isinstance(item, Playlist):
            self.show_playlist(item)
        elif isinstance(item, Artist):
            self.show_artist(item)

    def _render_error(self, exc: Exception) -> None:
        self._clear_body()
        self._view_stack.set_visible_child_name("status")

        status = Adw.StatusPage()
        if isinstance(exc, NetworkOfflineError):
            self._on_network_offline()
            status.set_icon_name("network-offline-symbolic")
            status.set_title("You're Offline")
            status.set_description(
                "Connect to the internet to load this page, or listen to your Downloads."
            )
            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            btn_box.set_halign(Gtk.Align.CENTER)
            dl_btn = Gtk.Button(label="Open Downloads")
            dl_btn.add_css_class("suggested-action")
            dl_btn.add_css_class("pill")
            dl_btn.connect("clicked", lambda _b: self._on_open_downloads())
            retry_btn = Gtk.Button(label="Retry")
            retry_btn.add_css_class("pill")
            retry_btn.connect("clicked", lambda _b: self._retry_current())
            btn_box.append(dl_btn)
            btn_box.append(retry_btn)
            status.set_child(btn_box)
        elif isinstance(exc, AuthExpiredError):
            self._on_auth_expired()
            status.set_icon_name("dialog-password-symbolic")
            status.set_title("Sign In Required")
            status.set_description("Reconnect your YouTube Music account to view this item.")
        else:
            status.set_icon_name("dialog-error-symbolic")
            status.set_title("Couldn't Load Page")
            status.set_description(friendly_error_message(exc, context="detail"))
            retry_btn = Gtk.Button(label="Retry")
            retry_btn.add_css_class("pill")
            retry_btn.add_css_class("suggested-action")
            retry_btn.set_halign(Gtk.Align.CENTER)
            retry_btn.connect("clicked", lambda _b: self._retry_current())
            status.set_child(retry_btn)
        self._status_box.append(status)

    def _build_header(
        self,
        *,
        title: str,
        subtitle: str,
        description: str | None,
        thumb_url: str | None,
        icon_name: str,
        actions: list[Gtk.Widget],
    ) -> None:
        hero = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=20)
        hero.set_valign(Gtk.Align.START)

        art = make_art_box(
            size=168,
            url=thumb_url,
            artwork_cache=self._artwork_cache,
            icon_name=icon_name,
        )
        hero.append(art)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)

        t_lbl = Gtk.Label(label=title)
        t_lbl.set_xalign(0.0)
        t_lbl.set_wrap(True)
        t_lbl.add_css_class("title-1")
        info.append(t_lbl)

        if subtitle:
            s_lbl = Gtk.Label(label=subtitle)
            s_lbl.set_xalign(0.0)
            s_lbl.set_wrap(True)
            s_lbl.add_css_class("dimmed")
            info.append(s_lbl)

        if description:
            d_lbl = Gtk.Label(label=description)
            d_lbl.set_xalign(0.0)
            d_lbl.set_wrap(True)
            d_lbl.set_lines(3)
            d_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            d_lbl.add_css_class("caption")
            info.append(d_lbl)

        action_wrap = Gtk.FlowBox()
        action_wrap.set_selection_mode(Gtk.SelectionMode.NONE)
        action_wrap.set_column_spacing(8)
        action_wrap.set_row_spacing(8)
        action_wrap.set_min_children_per_line(1)
        action_wrap.set_max_children_per_line(6)
        for btn in actions:
            action_wrap.append(btn)
        info.append(action_wrap)

        hero.append(info)
        self._root_box.append(hero)

    def _download_tracks_batch(self, tracks: list[Track], label: str) -> None:
        if not tracks:
            return
        quality = _quality_from_settings(self._settings)
        self._on_toast(f"Downloading {len(tracks)} track(s) from {label}…")

        def _work() -> int:
            count = 0
            for t in tracks:
                self._stream_resolver.download_track(t, quality=quality, explicit=True)
                count += 1
            return count

        self._worker_pool.submit(
            _work,
            on_success=lambda n: self._on_toast(f"Downloaded {n} track(s) from {label}"),
            on_error=lambda exc: self._on_toast(
                friendly_error_message(exc, context="download")
            ),
        )

    def _render_album(self, album: Album) -> None:
        self._clear_body()
        self._view_stack.set_visible_child_name("content")
        subtitle_parts = [", ".join(album.artists)] if album.artists else []
        if album.year:
            subtitle_parts.append(album.year)
        subtitle_parts.append(f"{len(album.tracks)} tracks")

        play_btn = Gtk.Button(label="Play")
        play_btn.add_css_class("suggested-action")
        play_btn.add_css_class("pill")
        play_btn.set_sensitive(bool(album.tracks))
        play_btn.connect(
            "clicked", lambda _b: self._player.play_queue(album.tracks, start_index=0)
        )

        shuffle_btn = Gtk.Button(label="Shuffle")
        shuffle_btn.add_css_class("pill")
        shuffle_btn.set_sensitive(bool(album.tracks))
        shuffle_btn.connect(
            "clicked", lambda _b: self._play_shuffled(album.tracks)
        )

        dl_btn = Gtk.Button(label="Download")
        dl_btn.add_css_class("pill")
        dl_btn.set_sensitive(bool(album.tracks))
        dl_btn.connect(
            "clicked", lambda _b: self._download_tracks_batch(album.tracks, album.title)
        )

        save_btn = Gtk.Button(label="Saved" if album.is_saved else "Save Album")
        save_btn.add_css_class("pill")

        def _toggle_save(_b: Gtk.Button) -> None:
            target = not album.is_saved
            rating = "LIKE" if target else "INDIFFERENT"
            self._worker_pool.submit(
                self._ytm_client.rate_playlist,
                album.browse_id,
                rating,
                on_success=lambda _ok: (
                    setattr(album, "is_saved", target),
                    save_btn.set_label("Saved" if target else "Save Album"),
                    self._on_toast("Saved album to library" if target else "Removed album from library"),
                ),
                on_error=self._handle_mutation_error,
            )

        save_btn.connect("clicked", _toggle_save)

        self._build_header(
            title=album.title,
            subtitle=" • ".join(p for p in subtitle_parts if p),
            description=None,
            thumb_url=album.thumbnail_url,
            icon_name="media-optical-symbolic",
            actions=[play_btn, shuffle_btn, dl_btn, save_btn],
        )
        self._append_track_list(album.tracks)

    def _render_playlist(self, playlist: Playlist) -> None:
        self._clear_body()
        self._view_stack.set_visible_child_name("content")
        subtitle_parts = []
        if playlist.author:
            subtitle_parts.append(playlist.author)
        subtitle_parts.append(f"{len(playlist.tracks)} tracks")

        play_btn = Gtk.Button(label="Play")
        play_btn.add_css_class("suggested-action")
        play_btn.add_css_class("pill")
        play_btn.set_sensitive(bool(playlist.tracks))
        play_btn.connect(
            "clicked", lambda _b: self._player.play_queue(playlist.tracks, start_index=0)
        )

        shuffle_btn = Gtk.Button(label="Shuffle")
        shuffle_btn.add_css_class("pill")
        shuffle_btn.set_sensitive(bool(playlist.tracks))
        shuffle_btn.connect(
            "clicked", lambda _b: self._play_shuffled(playlist.tracks)
        )

        dl_btn = Gtk.Button(label="Download")
        dl_btn.add_css_class("pill")
        dl_btn.set_sensitive(bool(playlist.tracks))

        def _download_playlist(_b: Gtk.Button) -> None:
            quality = _quality_from_settings(self._settings)
            self._on_toast(f"Syncing offline playlist '{playlist.title}'…")

            def _work() -> int:
                to_dl, _removed = self._storage.sync_downloaded_playlist(
                    playlist, playlist.tracks
                )
                for t in to_dl:
                    self._stream_resolver.download_track(t, quality=quality, explicit=True)
                return len(to_dl)

            self._worker_pool.submit(
                _work,
                on_success=lambda n: self._on_toast(
                    f"Playlist '{playlist.title}' ready offline ({n} new track(s))"
                ),
                on_error=lambda exc: self._on_toast(
                    friendly_error_message(exc, context="download")
                ),
            )

        dl_btn.connect("clicked", _download_playlist)

        actions: list[Gtk.Widget] = [play_btn, shuffle_btn, dl_btn]

        if playlist.is_owned:
            edit_btn = Gtk.Button(label="Edit")
            edit_btn.add_css_class("pill")
            edit_btn.connect("clicked", lambda _b: self._open_edit_playlist(playlist))
            actions.append(edit_btn)

            del_btn = Gtk.Button(label="Delete")
            del_btn.add_css_class("pill")
            del_btn.add_css_class("destructive-action")
            del_btn.connect("clicked", lambda _b: self._confirm_delete_playlist(playlist))
            actions.append(del_btn)
        else:
            save_btn = Gtk.Button(label="Save Playlist")
            save_btn.add_css_class("pill")
            save_btn.connect(
                "clicked",
                lambda _b: self._worker_pool.submit(
                    self._ytm_client.rate_playlist,
                    playlist.playlist_id,
                    "LIKE",
                    on_success=lambda _ok: self._on_toast("Saved playlist to library"),
                    on_error=self._handle_mutation_error,
                ),
            )
            actions.append(save_btn)

        self._build_header(
            title=playlist.title,
            subtitle=" • ".join(subtitle_parts),
            description=playlist.description,
            thumb_url=playlist.thumbnail_url,
            icon_name="view-list-symbolic",
            actions=actions,
        )
        self._append_track_list(
            playlist.tracks,
            owned_playlist_id=playlist.playlist_id if playlist.is_owned else None,
            playlist_ref=playlist,
        )

    def _render_artist(self, artist: Artist) -> None:
        self._clear_body()
        self._view_stack.set_visible_child_name("content")
        play_btn = Gtk.Button(label="Play Top Songs")
        play_btn.add_css_class("suggested-action")
        play_btn.add_css_class("pill")
        play_btn.set_sensitive(bool(artist.top_songs))
        play_btn.connect(
            "clicked",
            lambda _b: self._player.play_queue(artist.top_songs, start_index=0),
        )

        sub_btn = Gtk.Button(
            label="Subscribed" if artist.is_subscribed else "Subscribe"
        )
        sub_btn.add_css_class("pill")

        def _toggle_sub(_b: Gtk.Button) -> None:
            target = not artist.is_subscribed
            self._worker_pool.submit(
                self._ytm_client.subscribe_artist,
                artist.channel_id,
                target,
                on_success=lambda _ok: (
                    setattr(artist, "is_subscribed", target),
                    sub_btn.set_label("Subscribed" if target else "Subscribe"),
                    self._on_toast(
                        f"Subscribed to {artist.name}"
                        if target
                        else f"Unsubscribed from {artist.name}"
                    ),
                ),
                on_error=self._handle_mutation_error,
            )

        sub_btn.connect("clicked", _toggle_sub)

        self._build_header(
            title=artist.name,
            subtitle=artist.subscribers or "Artist",
            description=artist.description,
            thumb_url=artist.thumbnail_url,
            icon_name="avatar-default-symbolic",
            actions=[play_btn, sub_btn],
        )

        if artist.top_songs:
            lbl = Gtk.Label(label="Top Songs")
            lbl.set_xalign(0.0)
            lbl.add_css_class("title-3")
            self._root_box.append(lbl)
            self._append_track_list(artist.top_songs)

        if artist.albums:
            lbl = Gtk.Label(label="Albums & Singles")
            lbl.set_xalign(0.0)
            lbl.add_css_class("title-3")
            self._root_box.append(lbl)

            flow = Gtk.FlowBox()
            flow.set_selection_mode(Gtk.SelectionMode.NONE)
            flow.set_homogeneous(True)
            flow.set_column_spacing(12)
            flow.set_row_spacing(12)
            flow.set_min_children_per_line(2)
            flow.set_max_children_per_line(6)
            for album in artist.albums:
                flow.append(
                    make_media_card(
                        album,
                        artwork_cache=self._artwork_cache,
                        on_open=lambda item: self._on_open_album(item)
                        if isinstance(item, Album)
                        else None,
                        on_play=None,
                    )
                )
            self._root_box.append(flow)

    def _append_track_list(
        self,
        tracks: list[Track],
        *,
        owned_playlist_id: str | None = None,
        playlist_ref: Playlist | None = None,
    ) -> None:
        if not tracks:
            empty = Adw.StatusPage()
            empty.set_icon_name("audio-x-generic-symbolic")
            empty.set_title("No Tracks")
            empty.set_description("This collection does not contain any tracks.")
            self._root_box.append(empty)
            return

        listbox = Gtk.ListBox()
        listbox.add_css_class("cadence-track-list")
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)

        def _on_row_activated(_lb: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
            tr = getattr(row, "_track", None)
            if tr is not None:
                idx = tracks.index(tr) if tr in tracks else 0
                self._player.play_queue(tracks, start_index=idx)

        listbox.connect("row-activated", _on_row_activated)

        for idx, track in enumerate(tracks):
            def _on_removed(removed_track: Track, pl: Playlist | None = playlist_ref) -> None:
                if removed_track in tracks:
                    tracks.remove(removed_track)
                if pl is not None:
                    self._render_playlist(pl)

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
                owned_playlist_id=owned_playlist_id,
                on_play=lambda t, lst=tracks: self._player.play_queue(
                    lst, start_index=lst.index(t) if t in lst else 0
                ),
                on_open_album=self._on_open_album,
                on_auth_expired=self._on_auth_expired,
                on_toast=self._on_toast,
                on_removed_from_playlist=_on_removed,
            )
            listbox.append(row)

        self._root_box.append(listbox)

    def _play_shuffled(self, tracks: list[Track]) -> None:
        if not tracks:
            return
        shuffled = list(tracks)
        random.shuffle(shuffled)
        self._player.play_queue(shuffled, start_index=0)

    def _handle_mutation_error(self, exc: Exception) -> None:
        if isinstance(exc, AuthExpiredError):
            self._on_auth_expired()
        elif isinstance(exc, NetworkOfflineError):
            self._on_network_offline()
            self._on_toast("Action requires an internet connection")
        else:
            self._on_toast(friendly_error_message(exc, context="playlist"))

    def _open_edit_playlist(self, playlist: Playlist) -> None:
        def _submit(title: str, desc: str, _privacy: str) -> None:
            def _done(_ok: bool) -> None:
                playlist.title = title
                playlist.description = desc or None
                self._render_playlist(playlist)
                self._on_toast("Playlist updated")

            self._worker_pool.submit(
                self._ytm_client.edit_playlist,
                playlist.playlist_id,
                title=title,
                description=desc,
                on_success=_done,
                on_error=self._handle_mutation_error,
            )

        dlg = PlaylistFormDialog(playlist=playlist, on_submit=_submit)
        root = self.get_root()
        dlg.present(root if isinstance(root, Gtk.Widget) else self)

    def _confirm_delete_playlist(self, playlist: Playlist) -> None:
        alert = Adw.AlertDialog()
        alert.set_heading(f"Delete '{playlist.title}'?")
        alert.set_body("This permanently removes the playlist from your YouTube Music account.")
        alert.add_response("cancel", "Cancel")
        alert.add_response("delete", "Delete")
        alert.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("cancel")
        alert.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response != "delete":
                return

            def _done(_ok: bool) -> None:
                self._on_toast(f"Deleted playlist '{playlist.title}'")
                if self._on_playlist_deleted is not None:
                    self._on_playlist_deleted(playlist.playlist_id)
                self._on_back()

            self._worker_pool.submit(
                self._ytm_client.delete_playlist,
                playlist.playlist_id,
                on_success=_done,
                on_error=self._handle_mutation_error,
            )

        alert.connect("response", _on_response)
        root = self.get_root()
        alert.present(root if isinstance(root, Gtk.Widget) else self)
