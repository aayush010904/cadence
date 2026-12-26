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
from cadence.ui.errors import friendly_error_message

logger = logging.getLogger("cadence.ui.preferences")

_THEME_OPTIONS: list[tuple[str, str]] = [
    ("system", "Follow System"),
    ("light", "Light"),
    ("dark", "Dark"),
    ("oled", "OLED True Black"),
]

_SCALE_OPTIONS: list[tuple[str, str]] = [
    ("85", "85% — Compact"),
    ("100", "100% — Default"),
    ("115", "115% — Comfortable"),
    ("125", "125% — Large"),
    ("140", "140% — Extra Large"),
]

_DENSITY_OPTIONS: list[tuple[str, str]] = [
    ("default", "Default"),
    ("compact", "Compact"),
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
        group.set_title("Theme &amp; Visual Polish")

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
            "Show a soft blurred album cover behind lyrics and Now Playing"
        )
        self._settings.bind(
            "blurred-backdrop", backdrop_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        group.add(backdrop_row)

        autoscroll_row = Adw.SwitchRow()
        autoscroll_row.set_title("Auto-Scroll Synced Lyrics")
        autoscroll_row.set_subtitle(
            "Follow the active line automatically while reading synced lyrics"
        )
        schema = self._settings.get_property("settings-schema")
        if schema is None or schema.has_key("lyrics-auto-scroll"):
            self._settings.bind(
                "lyrics-auto-scroll", autoscroll_row, "active", Gio.SettingsBindFlags.DEFAULT
            )
        else:
            autoscroll_row.set_active(True)
            autoscroll_row.set_sensitive(False)
        group.add(autoscroll_row)

        page.add(group)

        scale_group = Adw.PreferencesGroup()
        scale_group.set_title("Display &amp; Scaling")
        scale_group.set_description(
            "Adjust interface zoom and spacing. You can also press Ctrl++ / Ctrl+- / Ctrl+0."
        )

        scale_row = Adw.ComboRow()
        scale_row.set_title("Interface Scale")
        scale_row.set_subtitle("Scales text, artwork, and spacing across the app")
        scale_model = Gtk.StringList.new([label for _, label in _SCALE_OPTIONS])
        scale_row.set_model(scale_model)
        scale_keys = [k for k, _ in _SCALE_OPTIONS]
        if schema is None or schema.has_key("ui-scale"):
            cur_scale = self._settings.get_string("ui-scale")
            scale_row.set_selected(
                scale_keys.index(cur_scale) if cur_scale in scale_keys else 1
            )
            scale_row.connect(
                "notify::selected",
                lambda row, _pspec: self._settings.set_string(
                    "ui-scale", _SCALE_OPTIONS[row.get_selected()][0]
                ),
            )
        else:
            scale_row.set_selected(1)
            scale_row.set_sensitive(False)
        scale_group.add(scale_row)

        density_row = Adw.ComboRow()
        density_row.set_title("Layout Density")
        density_row.set_subtitle("Tighter rows and cards or comfortable default spacing")
        density_model = Gtk.StringList.new([label for _, label in _DENSITY_OPTIONS])
        density_row.set_model(density_model)
        density_keys = [k for k, _ in _DENSITY_OPTIONS]
        if schema is None or schema.has_key("ui-density"):
            cur_density = self._settings.get_string("ui-density")
            density_row.set_selected(
                density_keys.index(cur_density) if cur_density in density_keys else 0
            )
            density_row.connect(
                "notify::selected",
                lambda row, _pspec: self._settings.set_string(
                    "ui-density", _DENSITY_OPTIONS[row.get_selected()][0]
                ),
            )
        else:
            density_row.set_selected(0)
            density_row.set_sensitive(False)
        scale_group.add(density_row)

        page.add(scale_group)
        self.add(page)

    def _build_playback_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title("Playback")
        page.set_icon_name("media-playback-start-symbolic")

        group = Adw.PreferencesGroup()
        group.set_title("Audio &amp; Background Behavior")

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
            "Keep playing when the window is closed (reopen from app launcher or press Ctrl+Q to quit)"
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
        group.set_title("Auto-Cache &amp; Offline Storage")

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
        limit_row.set_title("Auto-Cache Limit (MB)")
        limit_row.set_subtitle(
            "Older cached songs are cleared automatically when the limit is reached"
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
        alert = Adw.AlertDialog()
        alert.set_heading("Clear Cached Songs?")
        alert.set_body(
            "This removes automatically cached songs to free up disk space. "
            "Songs you explicitly downloaded for offline listening will be kept."
        )
        alert.add_response("cancel", "Cancel")
        alert.add_response("clear", "Clear Cache")
        alert.set_response_appearance("clear", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("cancel")
        alert.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response != "clear":
                return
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
                    Adw.Toast.new(f"Cleared {evicted} cached song(s)")
                )

            self._worker_pool.submit(_clear, on_success=_done)

        alert.connect("response", _on_response)
        alert.present(self)

    def _build_privacy_page(self) -> None:
        page = Adw.PreferencesPage()
        page.set_title("Privacy")
        page.set_icon_name("security-high-symbolic")

        privacy_group = Adw.PreferencesGroup()
        privacy_group.set_title("External Services &amp; Privacy")
        privacy_group.set_description(
            "Cadence contains zero telemetry, analytics, or update pings. "
            "Each toggle below explains what metadata leaves your computer when enabled."
        )

        ytm_history_row = Adw.SwitchRow()
        ytm_history_row.set_title("Sync Playback History to YouTube Music")
        ytm_history_row.set_subtitle(
            "On by default: keeps your YouTube Music History and Radio stations up to date when signed in."
        )
        self._settings.bind(
            "sync-ytm-history", ytm_history_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        privacy_group.add(ytm_history_row)

        lrclib_row = Adw.SwitchRow()
        lrclib_row.set_title("Fetch Synced Lyrics from LRCLIB")
        lrclib_row.set_subtitle(
            "Off by default: looks up time-synced lyrics on lrclib.net using song title and artist."
        )
        self._settings.bind(
            "lrclib-enabled", lrclib_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        privacy_group.add(lrclib_row)

        lb_row = Adw.SwitchRow()
        lb_row.set_title("Scrobble Listens to ListenBrainz")
        lb_row.set_subtitle(
            "Off by default: sends what you listen to to ListenBrainz using your personal token."
        )
        self._settings.bind(
            "listenbrainz-enabled", lb_row, "active", Gio.SettingsBindFlags.DEFAULT
        )
        privacy_group.add(lb_row)
        page.add(privacy_group)

        lb_group = Adw.PreferencesGroup()
        lb_group.set_title("ListenBrainz Account")
        lb_group.set_description(
            "Your token is stored securely on your computer."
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
            on_error=lambda exc: self.add_toast(
                Adw.Toast.new(friendly_error_message(exc, context="token"))
            ),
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
        reimport_row.set_title("Sign In / Switch Account")
        reimport_row.set_subtitle(
            "Connect or update your YouTube Music session via your browser"
        )
        reimport_btn = Gtk.Button(label="Sign In…")
        reimport_btn.add_css_class("suggested-action")
        reimport_btn.set_valign(Gtk.Align.CENTER)
        reimport_btn.connect("clicked", self._on_reimport_clicked)
        reimport_row.add_suffix(reimport_btn)
        reimport_row.set_activatable_widget(reimport_btn)
        group.add(reimport_row)

        self._sign_out_row = Adw.ActionRow()
        self._sign_out_row.set_title("Sign Out")
        self._sign_out_row.set_subtitle(
            "Disconnect your account (keeps downloaded songs)"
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
        alert = Adw.AlertDialog()
        alert.set_heading("Sign out of YouTube Music?")
        alert.set_body(
            "You'll switch back to guest browsing. Your downloaded songs will stay on this computer."
        )
        alert.add_response("cancel", "Cancel")
        alert.add_response("signout", "Sign Out")
        alert.set_response_appearance("signout", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("cancel")
        alert.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response != "signout":
                return
            self._on_sign_out()
            self._sync_account_ui()
            self.add_toast(Adw.Toast.new("Signed out of YouTube Music"))

        alert.connect("response", _on_response)
        alert.present(self)
