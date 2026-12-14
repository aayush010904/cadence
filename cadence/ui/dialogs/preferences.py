"""Preferences dialog wired to GSettings, CredentialStore, and Storage."""

from __future__ import annotations

import logging
from typing import Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gio, Gtk

from cadence.core.auth import KEY_LISTENBRAINZ_TOKEN, CredentialStore
from cadence.core.storage import Storage
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import YTMClient

logger = logging.getLogger("cadence.ui.preferences")

_THEME_OPTIONS: list[tuple[str, str]] = [
    ("system", "Follow System"),
    ("light", "Light"),
    ("dark", "Dark"),
    ("oled", "OLED True Black"),
]

_QUALITY_OPTIONS: list[tuple[str, str]] = [
    ("low", "Low (~64 kbps)"),
    ("normal", "Normal (~128 kbps)"),
    ("high", "High (~192 kbps)"),
    ("best", "Best (Premium / Opus)"),
]


def _format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024.0:.1f} KiB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024.0 * 1024.0):.1f} MiB"
    return f"{num_bytes / (1024.0 * 1024.0 * 1024.0):.2f} GiB"


class PreferencesDialog(Adw.PreferencesDialog):
    """Cadence settings dialog with explicit privacy descriptions and keyring token entry."""

    def __init__(
        self,
        *,
        settings: Gio.Settings,
        storage: Storage,
        credential_store: CredentialStore,
        ytm_client: YTMClient,
        worker_pool: WorkerPool,
        on_open_onboarding: Callable[[], None],
        on_sign_out: Callable[[], None],
        protected_video_ids_provider: Callable[[], set[str]] | None = None,
        on_cache_cleared: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.set_title("Preferences")

        self._settings = settings
        self._storage = storage
        self._credential_store = credential_store
        self._ytm_client = ytm_client
        self._worker_pool = worker_pool
        self._on_open_onboarding = on_open_onboarding
        self._on_sign_out = on_sign_out
        self._protected_ids_provider = protected_video_ids_provider
        self._on_cache_cleared = on_cache_cleared

        self._build_appearance_page()
        self._build_playback_page()
        self._build_storage_page()
        self._build_privacy_page()
        self._build_account_page()

    def _build_appearance_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title("Appearance")
        page.set_icon_name("applications-graphics-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title("Theme & Visual Polish")

        theme_row = Adw.ComboRow()
        theme_row.set_title("Theme Mode")
        theme_row.set_subtitle("Choose system Light/Dark or OLED True Black")
        theme_model = Gtk.StringList.new([label for _, label in _THEME_OPTIONS])
        theme_row.set_model(theme_model)
        current_mode = self._settings.get_string("theme-mode")
        mode_keys = [k for k, _ in _THEME_OPTIONS]
        theme_row.set_selected(
            mode_keys.index(current_mode) if current_mode in mode_keys else 0
        )
        theme_row.connect(
            "notify::selected",
            lambda row, _pspec: self._settings.set_string(
                "theme-mode", _THEME_OPTIONS[row.get_selected()][0]
            ),
        )
        group.add(theme_row)

        accent_row = Adw.SwitchRow()
        accent_row.set_title("Dynamic Artwork Accent")
        accent_row.set_subtitle(
            "Adapt interface accent colors from the active album cover"
        )
        self._settings.bind(
            "dynamic-accent", accent_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        group.add(accent_row)

        backdrop_row = Adw.SwitchRow()
        backdrop_row.set_title("Blurred Lyrics Backdrop")
        backdrop_row.set_subtitle(
            "Display an ambient blurred artwork backdrop behind synced lyrics"
        )
        self._settings.bind(
            "blurred-backdrop", backdrop_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        group.add(backdrop_row)

        page.add(group)
        self.add(page)

    def _build_playback_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title("Playback")
        page.set_icon_name("media-playback-start-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title("Audio & Background Behavior")

        quality_row = Adw.ComboRow()
        quality_row.set_title("Audio Quality")
        quality_row.set_subtitle("Preferred bitrate preset for streaming and downloads")
        quality_model = Gtk.StringList.new([label for _, label in _QUALITY_OPTIONS])
        quality_row.set_model(quality_model)
        cur_q = self._settings.get_string("audio-quality")
        q_keys = [k for k, _ in _QUALITY_OPTIONS]
        quality_row.set_selected(q_keys.index(cur_q) if cur_q in q_keys else 3)
        quality_row.connect(
            "notify::selected",
            lambda row, _pspec: self._settings.set_string(
                "audio-quality", _QUALITY_OPTIONS[row.get_selected()][0]
            ),
        )
        group.add(quality_row)

        gapless_row = Adw.SwitchRow()
        gapless_row.set_title("Gapless Playback")
        gapless_row.set_subtitle(
            "Pre-fetch the next track and hand over seamlessly before track end"
        )
        self._settings.bind(
            "gapless-playback", gapless_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        group.add(gapless_row)

        bg_row = Adw.SwitchRow()
        bg_row.set_title("Background Playback")
        bg_row.set_subtitle(
            "Keep audio playing in the background when the main window is closed"
        )
        self._settings.bind(
            "background-playback", bg_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        group.add(bg_row)

        page.add(group)
        self.add(page)

    def _build_storage_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title("Storage")
        page.set_icon_name("drive-harddisk-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title("Auto-Cache & Offline Storage")

        auto_cache_row = Adw.SwitchRow()
        auto_cache_row.set_title("Auto-Cache Streamed Tracks")
        auto_cache_row.set_subtitle(
            "Automatically cache streamed tracks locally for smoother replay"
        )
        self._settings.bind(
            "auto-cache-enabled", auto_cache_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        group.add(auto_cache_row)

        limit_row = Adw.SpinRow.new_with_range(128, 32768, 128)
        limit_row.set_title("Auto-Cache Limit (MiB)")
        limit_row.set_subtitle(
            "Least recently played cached tracks are evicted above this limit"
        )
        limit_row.set_value(float(self._settings.get_int("auto-cache-limit-mb")))
        limit_row.connect(
            "notify::value",
            lambda row, _pspec: self._settings.set_int(
                "auto-cache-limit-mb", int(round(row.get_value()))
            ),
        )
        group.add(limit_row)

        self._usage_row = Adw.ActionRow()
        self._usage_row.set_title("Local Audio Storage")
        self._refresh_storage_summary()

        clear_btn = Gtk.Button(label="Clear Auto-Cache")
        clear_btn.add_css_class("destructive-action")
        clear_btn.set_valign(Gtk.Align.CENTER)
        clear_btn.connect("clicked", self._on_clear_cache_clicked)
        self._usage_row.add_suffix(clear_btn)
        group.add(self._usage_row)

        page.add(group)
        self.add(page)

    def _refresh_storage_summary(self) -> None:
        def _compute() -> tuple[int, int]:
            return (
                self._storage.get_downloads_bytes(),
                self._storage.get_auto_cache_bytes(),
            )

        def _apply(sizes: tuple[int, int]) -> None:
            dl_bytes, cache_bytes = sizes
            self._usage_row.set_subtitle(
                f"Explicit downloads: {_format_bytes(dl_bytes)} • "
                f"Auto-cache: {_format_bytes(cache_bytes)}"
            )

        self._worker_pool.submit(_compute, on_success=_apply)

    def _on_clear_cache_clicked(self, _btn: Gtk.Button) -> None:
        protected = (
            frozenset(self._protected_ids_provider())
            if self._protected_ids_provider is not None
            else frozenset()
        )

        def _clear() -> int:
            return self._storage.clear_auto_cache(protected_video_ids=protected)

        def _done(evicted: int) -> None:
            self._refresh_storage_summary()
            if self._on_cache_cleared is not None:
                self._on_cache_cleared()
            self.add_toast(
                Adw.Toast.new(f"Cleared {evicted} auto-cached track(s)")
            )

        self._worker_pool.submit(_clear, on_success=_done)

    def _build_privacy_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title("Privacy")
        page.set_icon_name("security-high-symbolic")

        privacy_group = Adw.PreferencesGroup()
        privacy_group.set_title("External Services & Privacy")
        privacy_group.set_description(
            "Cadence contains zero telemetry, analytics, or update pings. "
            "Each toggle below explains what metadata leaves your computer when enabled."
        )

        ytm_history_row = Adw.SwitchRow()
        ytm_history_row.set_title("Sync Playback History to YouTube Music")
        ytm_history_row.set_subtitle(
            "On by default: reports played video IDs to music.youtube.com when signed in "
            "so your YTM History and Radio stay in sync."
        )
        self._settings.bind(
            "sync-ytm-history", ytm_history_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        privacy_group.add(ytm_history_row)

        lrclib_row = Adw.SwitchRow()
        lrclib_row.set_title("Fetch Synced Lyrics from LRCLIB")
        lrclib_row.set_subtitle(
            "Opt-in (off by default): sends track title, artist, album, and duration "
            "to lrclib.net to fetch time-synced lyrics. When off, zero requests are sent to lrclib.net."
        )
        self._settings.bind(
            "lrclib-enabled", lrclib_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        privacy_group.add(lrclib_row)

        lb_row = Adw.SwitchRow()
        lb_row.set_title("Scrobble Listens to ListenBrainz")
        lb_row.set_subtitle(
            "Opt-in (off by default): sends track metadata and timestamps to "
            "api.listenbrainz.org using your token. When off, zero requests or local scrobble queues are created."
        )
        self._settings.bind(
            "listenbrainz-enabled", lb_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        privacy_group.add(lb_row)
        page.add(privacy_group)

        lb_group = Adw.PreferencesGroup()
        lb_group.set_title("ListenBrainz Credentials")
        lb_group.set_description(
            "Stored securely in GNOME Keyring (or 0600 fallback file if keyring is unavailable)."
        )

        self._lb_token_row = Adw.PasswordEntryRow()
        self._lb_token_row.set_title("ListenBrainz User Token")
        self._lb_token_row.set_show_apply_button(True)
        self._lb_token_row.connect("apply", self._on_save_lb_token)
        lb_group.add(self._lb_token_row)

        # Load token asynchronously so UI never blocks on Secret Service
        def _load_token() -> str:
            return self._credential_store.get(KEY_LISTENBRAINZ_TOKEN) or ""

        self._worker_pool.submit(
            _load_token,
            on_success=lambda tok: self._lb_token_row.set_text(tok) if tok else None,
        )

        page.add(lb_group)
        self.add(page)

    def _on_save_lb_token(self, row: Adw.PasswordEntryRow) -> None:
        token = row.get_text().strip()

        def _save() -> bool:
            if token:
                self._credential_store.set(KEY_LISTENBRAINZ_TOKEN, token)
                return True
            self._credential_store.delete(KEY_LISTENBRAINZ_TOKEN)
            return False

        def _done(saved: bool) -> None:
            msg = "ListenBrainz token saved" if saved else "ListenBrainz token cleared"
            self.add_toast(Adw.Toast.new(msg))

        self._worker_pool.submit(
            _save,
            on_success=_done,
            on_error=lambda exc: self.add_toast(Adw.Toast.new(f"Failed to save token: {exc}")),
        )

    def _build_account_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title("Account")
        page.set_icon_name("avatar-default-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title("YouTube Music Account")

        self._account_status_row = Adw.ActionRow()
        self._account_status_row.set_title("Session Status")
        group.add(self._account_status_row)

        reimport_row = Adw.ActionRow()
        reimport_row.set_title("Connect / Re-import Browser Cookies")
        reimport_row.set_subtitle(
            "Import fresh cookies from Firefox/Chrome or paste headers"
        )
        reimport_btn = Gtk.Button(label="Import Cookies…")
        reimport_btn.add_css_class("suggested-action")
        reimport_btn.set_valign(Gtk.Align.CENTER)
        reimport_btn.connect("clicked", self._on_reimport_clicked)
        reimport_row.add_suffix(reimport_btn)
        reimport_row.set_activatable_widget(reimport_btn)
        group.add(reimport_row)

        self._sign_out_row = Adw.ActionRow()
        self._sign_out_row.set_title("Sign Out")
        self._sign_out_row.set_subtitle(
            "Remove saved YouTube Music credentials (keeps local downloads)"
        )
        sign_out_btn = Gtk.Button(label="Sign Out")
        sign_out_btn.add_css_class("destructive-action")
        sign_out_btn.set_valign(Gtk.Align.CENTER)
        sign_out_btn.connect("clicked", self._on_sign_out_clicked)
        self._sign_out_row.add_suffix(sign_out_btn)
        group.add(self._sign_out_row)

        self._sync_account_ui()
        page.add(group)
        self.add(page)

    def _sync_account_ui(self) -> None:
        authed = self._ytm_client.is_authenticated
        self._account_status_row.set_subtitle(
            "Signed in to YouTube Music"
            if authed
            else "Guest mode (public Home/Explore/Search only)"
        )
        self._sign_out_row.set_sensitive(authed)

    def _on_reimport_clicked(self, _btn: Gtk.Button) -> None:
        self.close()
        self._on_open_onboarding()

    def _on_sign_out_clicked(self, _btn: Gtk.Button) -> None:
        self._on_sign_out()
        self._sync_account_ui()
        self.add_toast(Adw.Toast.new("Signed out of YouTube Music"))
