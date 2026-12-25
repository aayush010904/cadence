"""Unified YouTube Music-inspired Album / Playlist / Artist detail view and shared builders."""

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
from gi.repository import Adw, Gio, GLib, Gtk, Pango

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

ArtistOpenCallback = Callable[[str, str | None], None]
AlbumOpenCallback = Callable[[str, str | None, list[str] | None, str | None], None]


def present_artist_chooser(
    anchor: Gtk.Widget,
    pairs: list[tuple[str, str | None]],
    on_open_artist_ref: ArtistOpenCallback,
) -> None:
    """Open artist directly when single, or show a clean picker popover for multi-artist tracks."""
    cleaned = [(name, cid) for name, cid in pairs if name]
    if not cleaned:
        return
    if len(cleaned) == 1:
        on_open_artist_ref(cleaned[0][0], cleaned[0][1])
        return

    popover = Gtk.Popover()
    popover.set_parent(anchor)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    box.set_margin_top(6)
    box.set_margin_bottom(6)
    box.set_margin_start(6)
    box.set_margin_end(6)

    hdr = Gtk.Label(label="Go to Artist")
    hdr.set_xalign(0.0)
    hdr.add_css_class("caption-heading")
    hdr.add_css_class("dimmed")
    hdr.set_margin_start(8)
    hdr.set_margin_bottom(4)
    box.append(hdr)

    for name, cid in cleaned:
        btn = Gtk.Button(label=name)
        btn.add_css_class("flat")
        child = btn.get_child()
        if isinstance(child, Gtk.Label):
            child.set_xalign(0.0)
        btn.connect(
            "clicked",
            lambda _b, n=name, c=cid: (popover.popdown(), on_open_artist_ref(n, c)),
        )
        box.append(btn)

    popover.set_child(box)
    popover.connect("closed", lambda p: p.unparent())
    popover.popup()


def load_picture_async(
    picture: Gtk.Picture,
    stack: Gtk.Stack | None,
    url: str | None,
    artwork_cache: ArtworkCache,
    size: int = 160,
    *,
    banner: bool = False,
) -> None:
    """Populate a Gtk.Picture from ArtworkCache using LRU cache and off-thread decode."""
    picture._expected_art_url = url  # type: ignore[attr-defined]
    if not url:
        if stack is not None:
            stack.set_visible_child_name("placeholder")
        return

    applied_sync = False

    def _apply_paintable(tex: Any) -> None:
        nonlocal applied_sync
        if getattr(picture, "_expected_art_url", None) != url:
            return
        if tex is not None:
            applied_sync = True
            picture.set_paintable(tex)
            if stack is not None:
                stack.set_visible_child_name("image")

    def _decode_path(path: Path) -> None:
        if banner:
            artwork_cache.load_banner_texture_async(path, _apply_paintable)
        else:
            artwork_cache.load_crisp_paintable_async(
                path, size, _apply_paintable, scale_factor=2
            )

    cached = artwork_cache.get_cached_path(url)
    if cached is not None:
        _decode_path(cached)
        if not applied_sync and stack is not None:
            stack.set_visible_child_name("placeholder")
        return

    if stack is not None:
        stack.set_visible_child_name("placeholder")

    def _on_ready(path: Path) -> None:
        if getattr(picture, "_expected_art_url", None) != url:
            return
        _decode_path(path)

    artwork_cache.fetch(url, _on_ready)


def make_art_box(
    *,
    size: int,
    url: str | None,
    artwork_cache: ArtworkCache,
    icon_name: str = "audio-x-generic-symbolic",
    circular: bool = False,
) -> Gtk.Box:
    """Create a strictly fixed-size rounded (or circular) crisp artwork container."""
    frame = Gtk.Box()
    frame.set_size_request(size, size)
    frame.set_halign(Gtk.Align.CENTER)
    frame.set_valign(Gtk.Align.CENTER)
    frame.set_hexpand(False)
    frame.set_vexpand(False)
    frame.add_css_class("cover-art-circle" if circular else "cover-art")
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


def make_card_grid() -> Gtk.FlowBox:
    """Create a responsive FlowBox whose children never stretch card hover backgrounds."""
    flow = Gtk.FlowBox()
    flow.add_css_class("cadence-card-grid")
    flow.set_selection_mode(Gtk.SelectionMode.NONE)
    flow.set_activate_on_single_click(False)
    flow.set_homogeneous(True)
    flow.set_column_spacing(10)
    flow.set_row_spacing(14)
    flow.set_min_children_per_line(2)
    flow.set_max_children_per_line(8)
    flow.set_valign(Gtk.Align.START)
    return flow


def append_media_card(flow: Gtk.FlowBox, card: Gtk.Widget) -> None:
    """Append a media card into a FlowBox without stretching its hover box."""
    child = Gtk.FlowBoxChild()
    child.set_focusable(False)
    child.set_halign(Gtk.Align.START)
    child.set_valign(Gtk.Align.START)
    child.set_hexpand(False)
    child.set_child(card)
    flow.append(child)


def make_media_card(
    item: Track | Album | Playlist | Artist,
    *,
    artwork_cache: ArtworkCache,
    on_open: Callable[[Track | Album | Playlist | Artist], None],
    on_play: Callable[[Track | Album | Playlist | Artist], None] | None = None,
    on_open_artist_ref: ArtistOpenCallback | None = None,
    on_warm_track: Callable[[Track], None] | None = None,
    art_size: int = 152,
) -> Gtk.Widget:
    """Create a minimal rounded cover card with hover-only play pill and snug hover bounds."""
    is_artist = isinstance(item, Artist)
    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
    card.add_css_class("album-card")
    card.set_halign(Gtk.Align.START)
    card.set_valign(Gtk.Align.START)
    card.set_hexpand(False)
    card.set_size_request(art_size + 16, -1)

    artist_pairs: list[tuple[str, str | None]] = []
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
        for idx, name in enumerate(item.artists):
            if name:
                cid = item.artist_ids[idx] if idx < len(item.artist_ids) else None
                artist_pairs.append((name, cid))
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
        artist_pairs = item.artist_pairs

    overlay = Gtk.Overlay()
    overlay.set_halign(Gtk.Align.CENTER)
    overlay.set_valign(Gtk.Align.CENTER)
    overlay.set_hexpand(False)
    overlay.set_vexpand(False)
    art_box = make_art_box(
        size=art_size,
        url=thumb_url,
        artwork_cache=artwork_cache,
        icon_name=icon_name,
        circular=is_artist,
    )
    overlay.set_child(art_box)

    if on_play is not None and not is_artist:
        play_btn = Gtk.Button.new_from_icon_name("media-playback-start-symbolic")
        play_btn.add_css_class("hover-play-btn")
        play_btn.set_halign(Gtk.Align.END)
        play_btn.set_valign(Gtk.Align.END)
        play_btn.set_margin_end(10)
        play_btn.set_margin_bottom(10)
        play_btn.set_tooltip_text("Play")
        play_btn.connect("clicked", lambda _b, obj=item: on_play(obj))
        overlay.add_overlay(play_btn)

    # Hover reveals play pill cleanly and pre-warms tracks for instant playback
    motion = Gtk.EventControllerMotion()
    warm_timer: list[int | None] = [None]

    def _on_enter(_ctrl: Gtk.EventControllerMotion, _x: float, _y: float) -> None:
        card.add_css_class("card-hovered")
        if isinstance(item, Track) and on_warm_track is not None:
            def _fire_warm() -> bool:
                warm_timer[0] = None
                on_warm_track(item)
                return False
            if warm_timer[0] is not None:
                GLib.source_remove(warm_timer[0])
            warm_timer[0] = GLib.timeout_add(140, _fire_warm)

    def _on_leave(_ctrl: Gtk.EventControllerMotion) -> None:
        card.remove_css_class("card-hovered")
        if warm_timer[0] is not None:
            GLib.source_remove(warm_timer[0])
            warm_timer[0] = None

    motion.connect("enter", _on_enter)
    motion.connect("leave", _on_leave)
    card.add_controller(motion)

    # Clicking cover art opens (or plays for Track)
    click = Gtk.GestureClick()
    click.connect("released", lambda _g, _n, _x, _y, obj=item: on_open(obj))
    overlay.add_controller(click)
    card.append(overlay)

    title_btn = Gtk.Button()
    title_btn.add_css_class("flat")
    title_btn.add_css_class("cadence-title-link")
    title_btn.set_halign(Gtk.Align.CENTER if is_artist else Gtk.Align.START)
    title_btn.set_hexpand(False)
    title_lbl = Gtk.Label(label=title_text)
    title_lbl.set_xalign(0.5 if is_artist else 0.0)
    title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
    title_lbl.set_max_width_chars(16)
    title_lbl.add_css_class("heading")
    title_btn.set_child(title_lbl)
    title_btn.connect("clicked", lambda _b, obj=item: on_open(obj))
    card.append(title_btn)

    if artist_pairs and on_open_artist_ref is not None and not is_artist:
        sub_btn = Gtk.Button()
        sub_btn.add_css_class("flat")
        sub_btn.add_css_class("cadence-inline-link")
        sub_btn.set_halign(Gtk.Align.START)
        sub_btn.set_hexpand(False)
        sub_btn.set_tooltip_text("View Artist")
        sub_lbl = Gtk.Label(label=subtitle_text)
        sub_lbl.set_xalign(0.0)
        sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        sub_lbl.set_max_width_chars(18)
        sub_lbl.add_css_class("caption")
        sub_btn.set_child(sub_lbl)
        sub_btn.connect(
            "clicked",
            lambda b, p=artist_pairs: present_artist_chooser(b, p, on_open_artist_ref),
        )
        card.append(sub_btn)
    else:
        sub_lbl = Gtk.Label(label=subtitle_text)
        sub_lbl.set_xalign(0.5 if is_artist else 0.0)
        sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        sub_lbl.set_max_width_chars(18)
        sub_lbl.add_css_class("dimmed")
        sub_lbl.add_css_class("caption")
        card.append(sub_lbl)

    clamp = Adw.Clamp()
    clamp.set_maximum_size(art_size + 16)
    clamp.set_tightening_threshold(art_size + 16)
    clamp.set_halign(Gtk.Align.START)
    clamp.set_valign(Gtk.Align.START)
    clamp.set_hexpand(False)
    clamp.set_child(card)
    return clamp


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
    show_artwork: bool = True,
    downloaded_ids: set[str] | None = None,
    on_play: Callable[[Track], None],
    on_open_album: Callable[[Album], None] | None = None,
    on_open_artist_ref: ArtistOpenCallback | None = None,
    on_open_album_ref: AlbumOpenCallback | None = None,
    on_auth_expired: Callable[[], None] | None = None,
    on_toast: Callable[[str], None] | None = None,
    on_removed_from_playlist: Callable[[Track], None] | None = None,
    on_download_changed: Callable[[Track], None] | None = None,
) -> Gtk.ListBoxRow:
    """Create a minimal track row with clickable artist/album links, active state, and actions."""
    row = Gtk.ListBoxRow()
    row.set_activatable(True)
    row._track = track  # type: ignore[attr-defined]

    current = player.current_track
    is_active = current is not None and current.video_id == track.video_id
    if is_active:
        row.add_css_class("playing-active")

    # Warm stream URL on brief hover for millisecond playback when clicked
    motion = Gtk.EventControllerMotion()
    hover_tid: list[int | None] = [None]

    def _on_row_enter(_ctrl: Gtk.EventControllerMotion, _x: float, _y: float) -> None:
        def _warm() -> bool:
            hover_tid[0] = None
            player.warm_track(track)
            return False

        if hover_tid[0] is not None:
            GLib.source_remove(hover_tid[0])
        hover_tid[0] = GLib.timeout_add(140, _warm)

    def _on_row_leave(_ctrl: Gtk.EventControllerMotion) -> None:
        if hover_tid[0] is not None:
            GLib.source_remove(hover_tid[0])
            hover_tid[0] = None

    motion.connect("enter", _on_row_enter)
    motion.connect("leave", _on_row_leave)
    row.add_controller(motion)

    hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    hbox.set_margin_top(5)
    hbox.set_margin_bottom(5)
    hbox.set_margin_start(10)
    hbox.set_margin_end(8)

    if index is not None:
        if is_active:
            idx_widget: Gtk.Widget = Gtk.Image.new_from_icon_name("media-playback-start-symbolic")
            idx_widget.add_css_class("accent")
            idx_widget.set_size_request(24, -1)
        else:
            idx_lbl = Gtk.Label(label=str(index + 1))
            idx_lbl.add_css_class("dimmed")
            idx_lbl.add_css_class("numeric")
            idx_lbl.set_size_request(24, -1)
            idx_widget = idx_lbl
        hbox.append(idx_widget)

    if show_artwork:
        art = make_art_box(size=42, url=track.thumbnail_url, artwork_cache=artwork_cache)
        hbox.append(art)

    meta_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    meta_box.set_hexpand(True)
    meta_box.set_valign(Gtk.Align.CENTER)

    title_lbl = Gtk.Label(label=track.title)
    title_lbl.set_xalign(0.0)
    title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
    title_lbl.add_css_class("heading")
    if is_active:
        title_lbl.add_css_class("accent")
    meta_box.append(title_lbl)

    # Interactive Artist • Album links
    sub_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
    sub_row.set_hexpand(True)

    artist_pairs = track.artist_pairs
    if artist_pairs and on_open_artist_ref is not None:
        artist_btn = Gtk.Button()
        artist_btn.add_css_class("flat")
        artist_btn.add_css_class("cadence-inline-link")
        artist_btn.set_tooltip_text("View Artist")
        a_lbl = Gtk.Label(label=track.artist_display)
        a_lbl.set_xalign(0.0)
        a_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        a_lbl.add_css_class("caption")
        artist_btn.set_child(a_lbl)
        artist_btn.connect(
            "clicked",
            lambda b, p=artist_pairs: present_artist_chooser(b, p, on_open_artist_ref),
        )
        sub_row.append(artist_btn)
    else:
        a_lbl = Gtk.Label(label=track.artist_display)
        a_lbl.set_xalign(0.0)
        a_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        a_lbl.add_css_class("dimmed")
        a_lbl.add_css_class("caption")
        sub_row.append(a_lbl)

    if track.album:
        sep = Gtk.Label(label="•")
        sep.add_css_class("dimmed")
        sep.add_css_class("caption")
        sub_row.append(sep)

        if on_open_album_ref is not None or (track.album_id and on_open_album is not None):
            alb_btn = Gtk.Button()
            alb_btn.add_css_class("flat")
            alb_btn.add_css_class("cadence-inline-link")
            alb_btn.set_tooltip_text("View Album")
            alb_lbl = Gtk.Label(label=track.album)
            alb_lbl.set_xalign(0.0)
            alb_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            alb_lbl.add_css_class("caption")
            alb_btn.set_child(alb_lbl)

            def _open_alb(_b: Gtk.Button) -> None:
                if track.album_id and on_open_album is not None:
                    on_open_album(
                        Album(
                            browse_id=track.album_id,
                            title=track.album or "Album",
                            artists=list(track.artists),
                            artist_ids=list(track.artist_ids),
                            thumbnail_url=track.thumbnail_url,
                        )
                    )
                elif on_open_album_ref is not None and track.album:
                    on_open_album_ref(
                        track.album, track.album_id, list(track.artists), track.thumbnail_url
                    )

            alb_btn.connect("clicked", _open_alb)
            sub_row.append(alb_btn)
        else:
            alb_lbl = Gtk.Label(label=track.album)
            alb_lbl.set_xalign(0.0)
            alb_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            alb_lbl.add_css_class("dimmed")
            alb_lbl.add_css_class("caption")
            sub_row.append(alb_lbl)

    meta_box.append(sub_row)
    hbox.append(meta_box)

    if downloaded_ids is not None:
        is_local = (
            (track.local_path is not None and track.local_path.is_file())
            or (track.video_id in downloaded_ids)
        )
    else:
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

    def _apply_like_visual(liked: bool) -> None:
        like_btn.set_icon_name(
            "emblem-favorite-symbolic" if liked else "non-starred-symbolic"
        )
        like_btn.set_tooltip_text("Unlike" if liked else "Like")
        if liked:
            like_btn.add_css_class("accent")
        else:
            like_btn.remove_css_class("accent")

    def _toggle_like(_btn: Gtk.Button | None = None) -> None:
        new_liked = not track.is_liked
        rating = "LIKE" if new_liked else "INDIFFERENT"

        def _done(_ok: bool) -> None:
            track.is_liked = new_liked
            _apply_like_visual(new_liked)
            player.notify_track_liked(track.video_id, new_liked)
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

    dl_action_btn_ref: list[Gtk.Button | None] = [None]

    def _sync_dl_btn_label() -> None:
        has_file = storage.get_local_audio_path(track.video_id) is not None
        btn = dl_action_btn_ref[0]
        if btn is not None:
            btn.set_label("Delete Download" if has_file else "Download Offline")
        dl_badge.set_visible(has_file)

    def _build_track_popover(btn: Gtk.MenuButton) -> None:
        if btn.get_popover() is not None:
            _sync_dl_btn_label()
            return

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
        _add_menu_action("Like / Unlike", lambda: _toggle_like())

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
        dl_action_btn_ref[0] = dl_action_btn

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

        if artist_pairs and on_open_artist_ref is not None:
            if len(artist_pairs) == 1:
                _add_menu_action(
                    f"Go to Artist ({artist_pairs[0][0]})",
                    lambda: on_open_artist_ref(artist_pairs[0][0], artist_pairs[0][1]),
                )
            else:
                for a_name, a_cid in artist_pairs[:3]:
                    _add_menu_action(
                        f"Go to Artist: {a_name}",
                        lambda n=a_name, c=a_cid: on_open_artist_ref(n, c),
                    )

        if (track.album_id and on_open_album is not None) or (
            track.album and on_open_album_ref is not None
        ):
            def _go_album() -> None:
                if track.album_id and on_open_album is not None:
                    on_open_album(
                        Album(
                            browse_id=track.album_id,
                            title=track.album or "Album",
                            artists=list(track.artists),
                            artist_ids=list(track.artist_ids),
                            thumbnail_url=track.thumbnail_url,
                        )
                    )
                elif track.album and on_open_album_ref is not None:
                    on_open_album_ref(
                        track.album, track.album_id, list(track.artists), track.thumbnail_url
                    )

            _add_menu_action("Go to Album", _go_album)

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
        btn.set_popover(popover)

    menu_btn.set_create_popup_func(_build_track_popover)
    hbox.append(menu_btn)

    row.set_child(hbox)
    return row


def _format_total_duration(tracks: list[Track]) -> str | None:
    total = sum(max(0, t.duration_sec) for t in tracks)
    if total <= 0:
        return None
    hours, rem = divmod(total, 3600)
    mins = max(1, round(rem / 60))
    if hours > 0:
        return f"{hours} hr {mins} min"
    return f"{mins} min"


class DetailView(Gtk.Box):
    """Adaptive YouTube Music mobile-inspired Album, Playlist, and Artist detail view."""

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
        on_open_artist: Callable[[Artist], None] | None = None,
        on_open_artist_ref: ArtistOpenCallback | None = None,
        on_open_album_ref: AlbumOpenCallback | None = None,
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
        self._on_open_artist = on_open_artist
        self._on_open_artist_ref = on_open_artist_ref
        self._on_open_album_ref = on_open_album_ref
        self._on_open_downloads = on_open_downloads
        self._on_auth_expired = on_auth_expired
        self._on_network_offline = on_network_offline
        self._on_toast = on_toast
        self._on_playlist_deleted = on_playlist_deleted

        self._current_item: Album | Playlist | Artist | None = None
        self._load_generation = 0
        self._is_compact = False
        self._scale_factor = 1.0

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
        self._clamp.set_maximum_size(1060)
        self._clamp.set_tightening_threshold(620)
        self._clamp.set_margin_top(14)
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

    def set_compact(self, compact: bool) -> None:
        """Dynamically adapt hero proportions and padding when window resizes."""
        if compact == self._is_compact:
            return
        self._is_compact = compact
        margin = 10 if compact else 18
        self._clamp.set_margin_start(margin)
        self._clamp.set_margin_end(margin)
        self._rerender_current_if_loaded()

    def set_scale(self, scale_factor: float) -> None:
        """Update artwork sizes when UI scale changes in Preferences."""
        clamped = max(0.85, min(1.4, float(scale_factor)))
        if abs(clamped - self._scale_factor) < 0.01:
            return
        self._scale_factor = clamped
        self._rerender_current_if_loaded()

    def _rerender_current_if_loaded(self) -> None:
        if self._view_stack.get_visible_child_name() != "content":
            return
        item = self._current_item
        if isinstance(item, Album) and item.tracks:
            self._render_album(item)
        elif isinstance(item, Artist) and (item.top_songs or item.albums or item.name):
            self._render_artist(item)
        elif isinstance(item, Playlist) and (item.tracks or item.title):
            self._render_playlist(item)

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

    # ------------------------------------------------------------------
    # YouTube Music Mobile-Inspired Album View
    # ------------------------------------------------------------------

    def _render_album(self, album: Album) -> None:
        self._clear_body()
        self._view_stack.set_visible_child_name("content")
        self._scroll.get_vadjustment().set_value(0.0)

        hero_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        hero_box.add_css_class("cadence-album-hero")
        hero_box.set_halign(Gtk.Align.FILL)

        cover_sz = int(round((164 if self._is_compact else 208) * self._scale_factor))
        cover = make_art_box(
            size=cover_sz,
            url=album.thumbnail_url,
            artwork_cache=self._artwork_cache,
            icon_name="media-optical-symbolic",
        )
        cover.set_halign(Gtk.Align.CENTER)
        hero_box.append(cover)

        title_lbl = Gtk.Label(label=album.title or "Album")
        title_lbl.add_css_class("title-1")
        title_lbl.set_wrap(True)
        title_lbl.set_justify(Gtk.Justification.CENTER)
        title_lbl.set_halign(Gtk.Align.CENTER)
        hero_box.append(title_lbl)

        # Clickable Artist chip (YouTube Music mobile style)
        artist_pairs: list[tuple[str, str | None]] = []
        for idx, name in enumerate(album.artists):
            if name:
                cid = album.artist_ids[idx] if idx < len(album.artist_ids) else None
                artist_pairs.append((name, cid))

        if artist_pairs:
            chip_btn = Gtk.Button()
            chip_btn.add_css_class("flat")
            chip_btn.add_css_class("cadence-entity-chip")
            chip_btn.set_halign(Gtk.Align.CENTER)
            chip_btn.set_tooltip_text("View Artist")

            chip_inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            chip_icon = Gtk.Image.new_from_icon_name("avatar-default-symbolic")
            chip_icon.set_pixel_size(14)
            chip_inner.append(chip_icon)
            chip_lbl = Gtk.Label(label=", ".join(n for n, _ in artist_pairs))
            chip_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            chip_lbl.set_max_width_chars(32)
            chip_inner.append(chip_lbl)
            chip_btn.set_child(chip_inner)

            if self._on_open_artist_ref is not None:
                chip_btn.connect(
                    "clicked",
                    lambda b, p=artist_pairs: present_artist_chooser(
                        b, p, self._on_open_artist_ref  # type: ignore[arg-type]
                    ),
                )
            hero_box.append(chip_btn)

        meta_parts = ["Album"]
        if album.year:
            meta_parts.append(album.year)
        if album.tracks:
            meta_parts.append(
                f"{len(album.tracks)} song" if len(album.tracks) == 1 else f"{len(album.tracks)} songs"
            )
        dur_text = album.duration_text or _format_total_duration(album.tracks)
        if dur_text:
            meta_parts.append(dur_text)
        meta_lbl = Gtk.Label(label=" • ".join(meta_parts))
        meta_lbl.add_css_class("dimmed")
        meta_lbl.add_css_class("caption")
        meta_lbl.set_halign(Gtk.Align.CENTER)
        hero_box.append(meta_lbl)

        # Signature YouTube Music circular action strip: Download | Save | PLAY | Shuffle | More
        action_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        action_row.set_halign(Gtk.Align.CENTER)
        action_row.set_margin_top(4)

        dl_btn = Gtk.Button.new_from_icon_name("folder-download-symbolic")
        dl_btn.add_css_class("flat")
        dl_btn.add_css_class("cadence-ytm-circle-action")
        dl_btn.set_tooltip_text("Download Album")
        dl_btn.set_sensitive(bool(album.tracks))
        dl_btn.connect(
            "clicked", lambda _b: self._download_tracks_batch(album.tracks, album.title)
        )
        action_row.append(dl_btn)

        save_btn = Gtk.Button.new_from_icon_name(
            "emblem-ok-symbolic" if album.is_saved else "list-add-symbolic"
        )
        save_btn.add_css_class("flat")
        save_btn.add_css_class("cadence-ytm-circle-action")
        save_btn.set_tooltip_text(
            "Remove from Library" if album.is_saved else "Save Album to Library"
        )
        if album.is_saved:
            save_btn.add_css_class("accent")

        def _toggle_save(_b: Gtk.Button) -> None:
            target = not album.is_saved
            rating = "LIKE" if target else "INDIFFERENT"
            target_id = album.audio_playlist_id or album.browse_id
            self._worker_pool.submit(
                self._ytm_client.rate_playlist,
                target_id,
                rating,
                on_success=lambda _ok: (
                    setattr(album, "is_saved", target),
                    save_btn.set_icon_name(
                        "emblem-ok-symbolic" if target else "list-add-symbolic"
                    ),
                    save_btn.set_tooltip_text(
                        "Remove from Library" if target else "Save Album to Library"
                    ),
                    save_btn.add_css_class("accent")
                    if target
                    else save_btn.remove_css_class("accent"),
                    self._on_toast(
                        "Saved album to library" if target else "Removed album from library"
                    ),
                ),
                on_error=self._handle_mutation_error,
            )

        save_btn.connect("clicked", _toggle_save)
        action_row.append(save_btn)

        play_btn = Gtk.Button.new_from_icon_name("media-playback-start-symbolic")
        play_btn.add_css_class("cadence-ytm-play-circle")
        play_btn.set_tooltip_text("Play Album")
        play_btn.set_sensitive(bool(album.tracks))
        play_btn.connect(
            "clicked", lambda _b: self._player.play_queue(album.tracks, start_index=0)
        )
        action_row.append(play_btn)

        shuffle_btn = Gtk.Button.new_from_icon_name("media-playlist-shuffle-symbolic")
        shuffle_btn.add_css_class("flat")
        shuffle_btn.add_css_class("cadence-ytm-circle-action")
        shuffle_btn.set_tooltip_text("Shuffle Album")
        shuffle_btn.set_sensitive(bool(album.tracks))
        shuffle_btn.connect("clicked", lambda _b: self._play_shuffled(album.tracks))
        action_row.append(shuffle_btn)

        more_btn = Gtk.MenuButton()
        more_btn.set_icon_name("view-more-symbolic")
        more_btn.add_css_class("flat")
        more_btn.add_css_class("cadence-ytm-circle-action")
        more_btn.set_tooltip_text("More Options")

        more_pop = Gtk.Popover()
        more_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        more_box.set_margin_top(6)
        more_box.set_margin_bottom(6)
        more_box.set_margin_start(6)
        more_box.set_margin_end(6)

        def _add_more(label: str, cb: Callable[[], None]) -> None:
            b = Gtk.Button(label=label)
            b.add_css_class("flat")
            lbl = b.get_child()
            if isinstance(lbl, Gtk.Label):
                lbl.set_xalign(0.0)
            b.connect("clicked", lambda _btn: (more_pop.popdown(), cb()))
            more_box.append(b)

        _add_more(
            "Add All to Queue",
            lambda: (
                self._player.queue.extend_queue(album.tracks),
                self._player.emit("queue-changed"),
                self._on_toast(f"Added {len(album.tracks)} tracks to queue"),
            ),
        )
        if artist_pairs and self._on_open_artist_ref is not None:
            _add_more(
                f"Go to Artist ({artist_pairs[0][0]})",
                lambda: self._on_open_artist_ref(artist_pairs[0][0], artist_pairs[0][1]),  # type: ignore[misc]
            )
        more_pop.set_child(more_box)
        more_btn.set_popover(more_pop)
        action_row.append(more_btn)

        hero_box.append(action_row)
        self._root_box.append(hero_box)

        # Warm first track for instant Play click
        if album.tracks:
            self._player.warm_track(album.tracks[0])

        self._append_track_list(album.tracks, show_artwork=False)

    # ------------------------------------------------------------------
    # Artist View (Artist photo cleanly on the LEFT, details & actions on the RIGHT)
    # ------------------------------------------------------------------

    def _render_artist(self, artist: Artist) -> None:
        self._clear_body()
        self._view_stack.set_visible_child_name("content")
        self._scroll.get_vadjustment().set_value(0.0)

        orient = Gtk.Orientation.VERTICAL if self._is_compact else Gtk.Orientation.HORIZONTAL
        hero_card = Gtk.Box(orientation=orient, spacing=24 if not self._is_compact else 16)
        hero_card.add_css_class("cadence-artist-card")
        hero_card.set_halign(Gtk.Align.FILL)
        hero_card.set_valign(Gtk.Align.START)

        # LEFT: Crisp, uncropped Artist Photo clearly visible
        photo_sz = int(round((140 if self._is_compact else 184) * self._scale_factor))
        photo_box = make_art_box(
            size=photo_sz,
            url=artist.thumbnail_url,
            artwork_cache=self._artwork_cache,
            icon_name="avatar-default-symbolic",
            circular=False,
        )
        photo_box.set_valign(Gtk.Align.CENTER)
        photo_box.set_halign(Gtk.Align.CENTER if self._is_compact else Gtk.Align.START)
        hero_card.append(photo_box)

        # RIGHT: Artist Name, stats, expandable bio, and YTM pill action buttons
        details_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        details_box.set_hexpand(True)
        details_box.set_valign(Gtk.Align.CENTER)

        name_lbl = Gtk.Label(label=artist.name or "Artist")
        name_lbl.set_xalign(0.5 if self._is_compact else 0.0)
        name_lbl.set_wrap(True)
        name_lbl.add_css_class("cadence-artist-hero-title")
        details_box.append(name_lbl)

        stat_parts = []
        if artist.subscribers:
            sub_txt = artist.subscribers
            if "sub" not in sub_txt.lower():
                sub_txt = f"{sub_txt} subscribers"
            stat_parts.append(sub_txt)
        if artist.monthly_audience:
            stat_parts.append(artist.monthly_audience)
        if stat_parts:
            stat_lbl = Gtk.Label(label=" • ".join(stat_parts))
            stat_lbl.set_xalign(0.5 if self._is_compact else 0.0)
            stat_lbl.set_wrap(True)
            stat_lbl.add_css_class("cadence-artist-hero-sub")
            stat_lbl.add_css_class("caption")
            details_box.append(stat_lbl)

        if artist.description:
            bio_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            bio_lbl = Gtk.Label(label=artist.description)
            bio_lbl.set_xalign(0.5 if self._is_compact else 0.0)
            bio_lbl.set_wrap(True)
            bio_lbl.set_lines(3)
            bio_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            bio_lbl.add_css_class("cadence-artist-hero-sub")
            bio_lbl.add_css_class("caption")
            bio_box.append(bio_lbl)

            if len(artist.description) > 150:
                expanded = [False]
                more_bio_btn = Gtk.Button(label="More")
                more_bio_btn.add_css_class("flat")
                more_bio_btn.add_css_class("cadence-inline-link")
                more_bio_btn.add_css_class("caption")
                more_bio_btn.set_halign(
                    Gtk.Align.CENTER if self._is_compact else Gtk.Align.START
                )

                def _toggle_bio(_b: Gtk.Button) -> None:
                    expanded[0] = not expanded[0]
                    if expanded[0]:
                        bio_lbl.set_lines(-1)
                        bio_lbl.set_ellipsize(Pango.EllipsizeMode.NONE)
                        more_bio_btn.set_label("Less")
                    else:
                        bio_lbl.set_lines(3)
                        bio_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                        more_bio_btn.set_label("More")

                more_bio_btn.connect("clicked", _toggle_bio)
                bio_box.append(more_bio_btn)

            details_box.append(bio_box)

        # Signature YouTube Music pill action bar: Shuffle | Radio | Subscribe
        pill_row = Gtk.FlowBox()
        pill_row.set_selection_mode(Gtk.SelectionMode.NONE)
        pill_row.set_homogeneous(False)
        pill_row.set_column_spacing(8)
        pill_row.set_row_spacing(8)
        pill_row.set_min_children_per_line(1)
        pill_row.set_max_children_per_line(4)
        pill_row.set_margin_top(6)
        pill_row.set_halign(Gtk.Align.CENTER if self._is_compact else Gtk.Align.START)

        shuffle_btn = Gtk.Button()
        shuffle_btn.add_css_class("cadence-ytm-pill-primary")
        shuf_in = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        shuf_in.append(Gtk.Image.new_from_icon_name("media-playlist-shuffle-symbolic"))
        shuf_in.append(Gtk.Label(label="Shuffle"))
        shuffle_btn.set_child(shuf_in)
        shuffle_btn.set_sensitive(bool(artist.top_songs))
        shuffle_btn.connect("clicked", lambda _b: self._play_shuffled(artist.top_songs))
        pill_row.append(shuffle_btn)

        radio_btn = Gtk.Button()
        radio_btn.add_css_class("cadence-ytm-pill-tonal")
        rad_in = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        rad_in.append(Gtk.Image.new_from_icon_name("audio-input-microphone-symbolic"))
        rad_in.append(Gtk.Label(label="Radio"))
        radio_btn.set_child(rad_in)
        radio_btn.set_sensitive(bool(artist.top_songs))

        def _start_artist_radio(_b: Gtk.Button) -> None:
            if not artist.top_songs:
                return
            seed = artist.top_songs[0]
            self._on_toast(f"Starting {artist.name} radio…")

            def _done(tracks: list[Track]) -> None:
                combined = [seed] + [t for t in tracks if t.video_id != seed.video_id]
                self._player.play_queue(combined, start_index=0)

            self._worker_pool.submit(
                self._ytm_client.get_watch_playlist,
                seed.video_id,
                25,
                on_success=_done,
                on_error=self._handle_mutation_error,
            )

        radio_btn.connect("clicked", _start_artist_radio)
        pill_row.append(radio_btn)

        sub_btn = Gtk.Button(
            label="✓ Subscribed" if artist.is_subscribed else "Subscribe"
        )
        sub_btn.add_css_class("cadence-ytm-pill-outline")
        if artist.is_subscribed:
            sub_btn.add_css_class("subscribed")

        def _toggle_sub(_b: Gtk.Button) -> None:
            target = not artist.is_subscribed
            self._worker_pool.submit(
                self._ytm_client.subscribe_artist,
                artist.channel_id,
                target,
                on_success=lambda _ok: (
                    setattr(artist, "is_subscribed", target),
                    sub_btn.set_label("✓ Subscribed" if target else "Subscribe"),
                    sub_btn.add_css_class("subscribed")
                    if target
                    else sub_btn.remove_css_class("subscribed"),
                    self._on_toast(
                        f"Subscribed to {artist.name}"
                        if target
                        else f"Unsubscribed from {artist.name}"
                    ),
                ),
                on_error=self._handle_mutation_error,
            )

        sub_btn.connect("clicked", _toggle_sub)
        pill_row.append(sub_btn)

        details_box.append(pill_row)
        hero_card.append(details_box)
        self._root_box.append(hero_card)

        # Songs section with "Play all" pill
        if artist.top_songs:
            self._player.warm_track(artist.top_songs[0])
            songs_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            s_lbl = Gtk.Label(label="Songs")
            s_lbl.set_xalign(0.0)
            s_lbl.set_hexpand(True)
            s_lbl.add_css_class("title-2")
            songs_hdr.append(s_lbl)

            play_all_btn = Gtk.Button(label="Play all")
            play_all_btn.add_css_class("cadence-ytm-pill-sm")
            play_all_btn.set_valign(Gtk.Align.CENTER)
            play_all_btn.connect(
                "clicked",
                lambda _b: self._player.play_queue(artist.top_songs, start_index=0),
            )
            songs_hdr.append(play_all_btn)
            self._root_box.append(songs_hdr)
            self._append_track_list(artist.top_songs)

        # Separate Albums vs Singles & EPs (falling back cleanly to artist.albums)
        albums_list = artist.studio_albums if artist.studio_albums else artist.albums
        if albums_list:
            self._append_album_grid("Albums", albums_list)
        if artist.singles and artist.studio_albums:
            self._append_album_grid("Singles & EPs", artist.singles)

        # Fans might also like (circular artist avatars)
        if artist.related_artists:
            rel_lbl = Gtk.Label(label="Fans might also like")
            rel_lbl.set_xalign(0.0)
            rel_lbl.add_css_class("title-2")
            self._root_box.append(rel_lbl)

            art_sz = int(round((128 if self._is_compact else 144) * self._scale_factor))
            rel_flow = make_card_grid()
            for rel_artist in artist.related_artists:
                append_media_card(
                    rel_flow,
                    make_media_card(
                        rel_artist,
                        artwork_cache=self._artwork_cache,
                        on_open=lambda item: self._on_open_artist(item)
                        if isinstance(item, Artist) and self._on_open_artist
                        else None,
                        on_play=None,
                        art_size=art_sz,
                    ),
                )
            self._root_box.append(rel_flow)

    def _append_album_grid(self, heading: str, albums: list[Album]) -> None:
        lbl = Gtk.Label(label=heading)
        lbl.set_xalign(0.0)
        lbl.add_css_class("title-2")
        self._root_box.append(lbl)

        art_sz = int(round((132 if self._is_compact else 152) * self._scale_factor))
        flow = make_card_grid()
        for album in albums:
            append_media_card(
                flow,
                make_media_card(
                    album,
                    artwork_cache=self._artwork_cache,
                    on_open=lambda item: self._on_open_album(item)
                    if isinstance(item, Album)
                    else None,
                    on_play=self._play_album_card,
                    on_open_artist_ref=self._on_open_artist_ref,
                    art_size=art_sz,
                ),
            )
        self._root_box.append(flow)

    def _play_album_card(self, item: Track | Album | Playlist | Artist) -> None:
        if not isinstance(item, Album):
            return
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

    # ------------------------------------------------------------------
    # Playlist View (Adaptive Hero)
    # ------------------------------------------------------------------

    def _build_playlist_header(
        self,
        *,
        title: str,
        subtitle: str,
        description: str | None,
        thumb_url: str | None,
        icon_name: str,
        actions: list[Gtk.Widget],
    ) -> None:
        orient = Gtk.Orientation.VERTICAL if self._is_compact else Gtk.Orientation.HORIZONTAL
        hero = Gtk.Box(orientation=orient, spacing=20)
        hero.add_css_class("cadence-album-hero")
        hero.set_valign(Gtk.Align.START)

        art_sz = int(round((156 if self._is_compact else 178) * self._scale_factor))
        art = make_art_box(
            size=art_sz,
            url=thumb_url,
            artwork_cache=self._artwork_cache,
            icon_name=icon_name,
        )
        if self._is_compact:
            art.set_halign(Gtk.Align.CENTER)
        hero.append(art)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        info.set_hexpand(True)
        info.set_valign(Gtk.Align.CENTER)

        t_lbl = Gtk.Label(label=title)
        t_lbl.set_xalign(0.5 if self._is_compact else 0.0)
        t_lbl.set_wrap(True)
        t_lbl.add_css_class("title-1")
        info.append(t_lbl)

        if subtitle:
            s_lbl = Gtk.Label(label=subtitle)
            s_lbl.set_xalign(0.5 if self._is_compact else 0.0)
            s_lbl.set_wrap(True)
            s_lbl.add_css_class("dimmed")
            info.append(s_lbl)

        if description:
            d_lbl = Gtk.Label(label=description)
            d_lbl.set_xalign(0.5 if self._is_compact else 0.0)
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
        if self._is_compact:
            action_wrap.set_halign(Gtk.Align.CENTER)
        for btn in actions:
            action_wrap.append(btn)
        info.append(action_wrap)

        hero.append(info)
        self._root_box.append(hero)

    def _render_playlist(self, playlist: Playlist) -> None:
        self._clear_body()
        self._view_stack.set_visible_child_name("content")
        self._scroll.get_vadjustment().set_value(0.0)
        subtitle_parts = []
        if playlist.author:
            subtitle_parts.append(playlist.author)
        subtitle_parts.append(f"{len(playlist.tracks)} tracks")
        dur_text = _format_total_duration(playlist.tracks)
        if dur_text:
            subtitle_parts.append(dur_text)

        play_btn = Gtk.Button(label="Play")
        play_btn.add_css_class("cadence-ytm-pill-primary")
        play_btn.set_sensitive(bool(playlist.tracks))
        play_btn.connect(
            "clicked", lambda _b: self._player.play_queue(playlist.tracks, start_index=0)
        )

        shuffle_btn = Gtk.Button(label="Shuffle")
        shuffle_btn.add_css_class("cadence-ytm-pill-tonal")
        shuffle_btn.set_sensitive(bool(playlist.tracks))
        shuffle_btn.connect(
            "clicked", lambda _b: self._play_shuffled(playlist.tracks)
        )

        dl_btn = Gtk.Button(label="Download")
        dl_btn.add_css_class("cadence-ytm-pill-outline")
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
            edit_btn.add_css_class("cadence-ytm-pill-outline")
            edit_btn.connect("clicked", lambda _b: self._open_edit_playlist(playlist))
            actions.append(edit_btn)

            del_btn = Gtk.Button(label="Delete")
            del_btn.add_css_class("pill")
            del_btn.add_css_class("destructive-action")
            del_btn.connect("clicked", lambda _b: self._confirm_delete_playlist(playlist))
            actions.append(del_btn)
        else:
            save_btn = Gtk.Button(label="Save Playlist")
            save_btn.add_css_class("cadence-ytm-pill-outline")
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

        self._build_playlist_header(
            title=playlist.title,
            subtitle=" • ".join(subtitle_parts),
            description=playlist.description,
            thumb_url=playlist.thumbnail_url,
            icon_name="view-list-symbolic",
            actions=actions,
        )
        if playlist.tracks:
            self._player.warm_track(playlist.tracks[0])
        self._append_track_list(
            playlist.tracks,
            owned_playlist_id=playlist.playlist_id if playlist.is_owned else None,
            playlist_ref=playlist,
        )

    def _append_track_list(
        self,
        tracks: list[Track],
        *,
        owned_playlist_id: str | None = None,
        playlist_ref: Playlist | None = None,
        show_artwork: bool = True,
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
        downloaded_ids = self._storage.get_downloaded_video_ids()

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
                show_artwork=show_artwork,
                downloaded_ids=downloaded_ids,
                on_play=lambda t, lst=tracks: self._player.play_queue(
                    lst, start_index=lst.index(t) if t in lst else 0
                ),
                on_open_album=self._on_open_album,
                on_open_artist_ref=self._on_open_artist_ref,
                on_open_album_ref=self._on_open_album_ref,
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
