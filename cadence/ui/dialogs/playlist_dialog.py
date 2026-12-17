"""Create/Edit Playlist and Add-to-Playlist dialogs."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gtk

from cadence.core.models import Playlist, Track
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import AuthExpiredError, NetworkOfflineError, YTMClient
from cadence.ui.errors import friendly_error_message

_PRIVACY_OPTIONS: list[tuple[str, str]] = [
    ("PRIVATE", "Private"),
    ("UNLISTED", "Unlisted"),
    ("PUBLIC", "Public"),
]


class PlaylistFormDialog(Adw.Dialog):
    """Dialog for creating a new YouTube Music playlist or editing an existing one."""

    def __init__(
        self,
        *,
        playlist: Playlist | None = None,
        on_submit: Callable[[str, str, str], None],
    ) -> None:
        super().__init__()
        self._is_edit = playlist is not None
        self._on_submit = on_submit

        title_text = "Edit Playlist" if self._is_edit else "New Playlist"
        self.set_title(title_text)
        self.set_content_width(420)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(False)
        header.set_show_start_title_buttons(False)
        header.set_title_widget(Adw.WindowTitle.new(title_text, ""))

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda _b: self.close())
        header.pack_start(cancel_btn)

        self._save_btn = Gtk.Button(label="Save" if self._is_edit else "Create")
        self._save_btn.add_css_class("suggested-action")
        self._save_btn.connect("clicked", self._on_save_clicked)
        header.pack_end(self._save_btn)
        toolbar.add_top_bar(header)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(400)
        clamp.set_margin_top(18)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(18)
        clamp.set_margin_end(18)

        group = Adw.PreferencesGroup()

        self._title_row = Adw.EntryRow()
        self._title_row.set_title("Title")
        if playlist is not None:
            self._title_row.set_text(playlist.title)
        self._title_row.connect("changed", self._on_title_changed)
        group.add(self._title_row)

        self._desc_row = Adw.EntryRow()
        self._desc_row.set_title("Description")
        if playlist is not None and playlist.description:
            self._desc_row.set_text(playlist.description)
        group.add(self._desc_row)

        self._privacy_row: Adw.ComboRow | None = None
        if not self._is_edit:
            self._privacy_row = Adw.ComboRow()
            self._privacy_row.set_title("Visibility")
            self._privacy_row.set_model(
                Gtk.StringList.new([label for _, label in _PRIVACY_OPTIONS])
            )
            self._privacy_row.set_selected(0)
            group.add(self._privacy_row)

        self._on_title_changed(self._title_row)
        clamp.set_child(group)
        toolbar.set_content(clamp)
        self.set_child(toolbar)

    def _on_title_changed(self, row: Adw.EntryRow) -> None:
        self._save_btn.set_sensitive(bool(row.get_text().strip()))

    def _on_save_clicked(self, _btn: Gtk.Button) -> None:
        title = self._title_row.get_text().strip()
        if not title:
            return
        desc = self._desc_row.get_text().strip()
        privacy = "PRIVATE"
        if self._privacy_row is not None:
            privacy = _PRIVACY_OPTIONS[self._privacy_row.get_selected()][0]
        self.close()
        self._on_submit(title, desc, privacy)


class AddToPlaylistDialog(Adw.Dialog):
    """Picker dialog for adding a track to an existing or newly created playlist."""

    def __init__(
        self,
        *,
        track: Track,
        ytm_client: YTMClient,
        worker_pool: WorkerPool,
        on_added: Callable[[str], None],
        on_error: Callable[[Exception], None],
    ) -> None:
        super().__init__()
        self.set_title("Add to Playlist")
        self.set_content_width(420)
        self.set_content_height(460)

        self._track = track
        self._ytm_client = ytm_client
        self._worker_pool = worker_pool
        self._on_added = on_added
        self._on_error = on_error

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(
            Adw.WindowTitle.new("Add to Playlist", track.title)
        )
        toolbar.add_top_bar(header)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(12)
        box.set_margin_bottom(18)
        box.set_margin_start(14)
        box.set_margin_end(14)

        new_group = Adw.PreferencesGroup()
        new_row = Adw.ActionRow()
        new_row.set_title("New Playlist…")
        new_row.set_subtitle("Create a new playlist with this track")
        new_row.add_prefix(Gtk.Image.new_from_icon_name("list-add-symbolic"))
        new_row.set_activatable(True)
        new_row.connect("activated", self._on_new_playlist_activated)
        new_group.add(new_row)
        box.append(new_group)

        self._list_group = Adw.PreferencesGroup()
        self._list_group.set_title("Your Playlists")
        self._rows: list[Gtk.Widget] = []

        loading_row = Adw.ActionRow()
        loading_row.set_title("Loading playlists…")
        self._rows.append(loading_row)
        self._list_group.add(loading_row)
        box.append(self._list_group)

        scroll.set_child(box)
        toolbar.set_content(scroll)
        self.set_child(toolbar)

        self._load_playlists()

    def _load_playlists(self) -> None:
        self._worker_pool.submit(
            self._ytm_client.get_library_playlists,
            on_success=self._populate_playlists,
            on_error=self._handle_load_error,
        )

    def _clear_rows(self) -> None:
        for row in self._rows:
            self._list_group.remove(row)
        self._rows.clear()

    def _populate_playlists(self, playlists: list[Playlist]) -> None:
        self._clear_rows()
        # Exclude "Liked Music" pseudo-playlist (LM) if present
        editable = [p for p in playlists if p.playlist_id and p.playlist_id != "LM"]
        if not editable:
            empty_row = Adw.ActionRow()
            empty_row.set_title("No playlists found")
            empty_row.set_subtitle("Create a new playlist above.")
            self._list_group.add(empty_row)
            self._rows.append(empty_row)
            return

        for pl in editable:
            row = Adw.ActionRow()
            row.set_title(pl.title)
            if pl.track_count > 0:
                row.set_subtitle(f"{pl.track_count} tracks")
            row.set_activatable(True)
            row.add_suffix(Gtk.Image.new_from_icon_name("list-add-symbolic"))
            row.connect("activated", self._on_playlist_selected, pl)
            self._list_group.add(row)
            self._rows.append(row)

    def _handle_load_error(self, exc: Exception) -> None:
        self._clear_rows()
        err_row = Adw.ActionRow()
        if isinstance(exc, AuthExpiredError):
            err_row.set_title("Sign in required")
            err_row.set_subtitle("Connect your YouTube Music account to access playlists.")
        elif isinstance(exc, NetworkOfflineError):
            err_row.set_title("Offline")
            err_row.set_subtitle("Connect to the internet to modify playlists.")
        else:
            err_row.set_title("Could not load playlists")
            err_row.set_subtitle(friendly_error_message(exc, context="playlist"))
        self._list_group.add(err_row)
        self._rows.append(err_row)

    def _on_playlist_selected(self, _row: Adw.ActionRow, playlist: Playlist) -> None:
        self.set_sensitive(False)

        def _add() -> bool:
            return self._ytm_client.add_playlist_items(
                playlist.playlist_id, [self._track.video_id]
            )

        def _done(_ok: bool) -> None:
            self.close()
            self._on_added(playlist.title)

        def _err(exc: Exception) -> None:
            self.set_sensitive(True)
            self._on_error(exc)

        self._worker_pool.submit(_add, on_success=_done, on_error=_err)

    def _on_new_playlist_activated(self, _row: Adw.ActionRow) -> None:
        def _create_and_add(title: str, desc: str, privacy: str) -> None:
            self.set_sensitive(False)

            def _work() -> str:
                pid = self._ytm_client.create_playlist(
                    title, description=desc, privacy_status=privacy
                )
                self._ytm_client.add_playlist_items(pid, [self._track.video_id])
                return title

            def _done(pl_title: str) -> None:
                self.close()
                self._on_added(pl_title)

            def _err(exc: Exception) -> None:
                self.set_sensitive(True)
                self._on_error(exc)

            self._worker_pool.submit(_work, on_success=_done, on_error=_err)

        form = PlaylistFormDialog(on_submit=_create_and_add)
        root = self.get_root()
        form.present(root if isinstance(root, Gtk.Widget) else self)
