"""Cadence AdwApplication lifecycle, resource loading, background portal, and wiring."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import sys
from typing import Any

import gi

# Unset GTK_THEME before Libadwaita initializes: even an empty GTK_THEME=""
# prevents Adw.init() from setting gtk-theme-name="Adwaita-empty", causing
# GTK4's legacy Adwaita CSS to layer on top of Libadwaita.
os.environ.pop("GTK_THEME", None)

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from cadence.audio.mpris import MprisService
from cadence.audio.player import AudioPlayer, PlaybackState
from cadence.core.auth import (
    KEY_LISTENBRAINZ_TOKEN,
    KEY_YTM_AUTH,
    AuthCredentials,
    CredentialStore,
    FileCredentialStore,
    KeyringCredentialStore,
    cleanup_ephemeral_cookies,
    get_credential_store,
)
from cadence.core.logging_utils import configure_logging
from cadence.core.lyrics import LyricsService
from cadence.core.queue import QueueManager
from cadence.core.scrobbler import ListenBrainzScrobbler
from cadence.core.storage import Storage, ensure_secure_dir
from cadence.core.stream_resolver import StreamResolver
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import YTMClient
from cadence.ui.artwork import ArtworkCache
from cadence.ui.dialogs.app_dialogs import show_about_dialog, show_shortcuts_dialog
from cadence.ui.dialogs.preferences import PreferencesDialog
from cadence.ui.theme import ThemeManager
from cadence.ui.window import CadenceWindow

APP_ID = "io.github.cadence_music.Cadence"
RESOURCE_PREFIX = "/io/github/cadence_music/Cadence"

logger = logging.getLogger("cadence.main")


def _xdg_dir(env_var: str, default_rel: Path) -> Path:
    raw = os.environ.get(env_var)
    base = Path(raw) if raw else (Path.home() / default_rel)
    return ensure_secure_dir(base / "cadence")


def _load_gsettings() -> Gio.Settings | None:
    """Load Gio.Settings respecting GSETTINGS_SCHEMA_DIR with safe dev/system fallbacks."""
    candidate_dirs: list[Path] = []
    env_dir = os.environ.get("GSETTINGS_SCHEMA_DIR")
    if env_dir:
        candidate_dirs.append(Path(env_dir))
    repo_build_data = Path(__file__).resolve().parent.parent / "build" / "data"
    if repo_build_data.is_dir():
        candidate_dirs.append(repo_build_data)

    default_source = Gio.SettingsSchemaSource.get_default()
    for schema_dir in candidate_dirs:
        if not (schema_dir / "gschemas.compiled").is_file():
            continue
        try:
            src = Gio.SettingsSchemaSource.new_from_directory(
                str(schema_dir), default_source, False
            )
            schema = src.lookup(APP_ID, True)
            if schema is not None:
                return Gio.Settings.new_full(schema, None, None)
        except Exception as exc:
            logger.debug("Could not load GSettings schema from %s: %s", schema_dir, exc)

    if default_source is not None:
        schema = default_source.lookup(APP_ID, True)
        if schema is not None:
            return Gio.Settings.new_full(schema, None, None)

    logger.warning("GSettings schema %s not found; using built-in defaults", APP_ID)
    return None


def _register_gresource() -> bool:
    """Load and register Cadence GResource bundle from CADENCE_GRESOURCE_PATH or fallback."""
    candidates: list[Path] = []
    env_path = os.environ.get("CADENCE_GRESOURCE_PATH")
    if env_path:
        candidates.append(Path(env_path))
    repo_bundle = (
        Path(__file__).resolve().parent.parent / "build" / "data" / "cadence.gresource"
    )
    candidates.append(repo_bundle)
    candidates.append(Path.home() / ".local" / "share" / "cadence" / "cadence.gresource")
    candidates.append(Path("/usr/share/cadence/cadence.gresource"))
    candidates.append(Path("/app/share/cadence/cadence.gresource"))

    for bundle_path in candidates:
        if bundle_path.is_file():
            try:
                resource = Gio.Resource.load(str(bundle_path))
                Gio.resources_register(resource)
                return True
            except Exception as exc:
                logger.debug("Failed to load GResource %s: %s", bundle_path, exc)
    return False


class CadenceApplication(Adw.Application):
    """Main Cadence GTK4/Libadwaita application."""

    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.FLAGS_NONE,
        )
        configure_logging()
        self._resource_loaded = _register_gresource()
        self._settings = _load_gsettings()

        self._initialized = False
        self._holding_background = False
        self._onboarded_this_session = False

        self._worker_pool: WorkerPool | None = None
        self._artwork_pool: WorkerPool | None = None
        self._storage: Storage | None = None
        self._config_dir: Path | None = None
        self._credential_store: CredentialStore | None = None
        self._creds: AuthCredentials | None = None
        self._ytm_client: YTMClient | None = None
        self._stream_resolver: StreamResolver | None = None
        self._lyrics_service: LyricsService | None = None
        self._scrobbler: ListenBrainzScrobbler | None = None
        self._queue: QueueManager | None = None
        self._player: AudioPlayer | None = None
        self._artwork_cache: ArtworkCache | None = None
        self._theme_manager: ThemeManager | None = None
        self._mpris: MprisService | None = None
        self._window: CadenceWindow | None = None

    def _get_bool_setting(self, key: str, default: bool) -> bool:
        if self._settings is None:
            return default
        try:
            return bool(self._settings.get_boolean(key))
        except Exception:
            return default

    def _ensure_services(self) -> None:
        if self._initialized:
            return

        data_dir = _xdg_dir("XDG_DATA_HOME", Path(".local/share"))
        cache_dir = _xdg_dir("XDG_CACHE_HOME", Path(".cache"))
        config_dir = _xdg_dir("XDG_CONFIG_HOME", Path(".config"))
        self._config_dir = config_dir

        self._worker_pool = WorkerPool(max_workers=8)
        self._artwork_pool = WorkerPool(max_workers=4)
        self._storage = Storage(data_dir=data_dir, cache_dir=cache_dir)
        self._credential_store = get_credential_store(config_dir=config_dir)

        raw_auth: str | None = None
        try:
            raw_auth = self._credential_store.get(KEY_YTM_AUTH)
        except Exception as exc:
            logger.warning("Failed to read stored YTM credentials: %s", exc)
        if not raw_auth and isinstance(self._credential_store, KeyringCredentialStore):
            try:
                raw_auth = FileCredentialStore(config_dir).get(KEY_YTM_AUTH)
            except Exception as exc:
                logger.warning("Failed to read fallback YTM credentials: %s", exc)

        if raw_auth:
            try:
                self._creds = AuthCredentials.from_json(raw_auth)
            except Exception as exc:
                logger.warning("Stored YTM credentials invalid: %s", exc)
                self._creds = None

        self._ytm_client = YTMClient(creds=self._creds)
        self._stream_resolver = StreamResolver(
            storage=self._storage,
            creds_provider=lambda: self._creds,
        )
        self._lyrics_service = LyricsService(
            ytm_client=self._ytm_client,
            lrclib_enabled=lambda: self._get_bool_setting("lrclib-enabled", False),
        )
        self._scrobbler = ListenBrainzScrobbler(
            storage=self._storage,
            token_provider=self._read_listenbrainz_token,
            enabled_provider=lambda: self._get_bool_setting(
                "listenbrainz-enabled", False
            ),
        )

        saved_state = self._storage.load_playback_state()
        if saved_state and isinstance(saved_state.get("queue"), dict):
            try:
                self._queue = QueueManager.from_dict(saved_state["queue"])
            except Exception as exc:
                logger.debug("Could not restore queue state: %s", exc)
                self._queue = QueueManager(autoplay=True)
        else:
            self._queue = QueueManager(autoplay=True)

        self._player = AudioPlayer(
            queue=self._queue,
            resolver=self._stream_resolver,
            storage=self._storage,
            worker_pool=self._worker_pool,
            ytm_client=self._ytm_client,
            scrobbler=self._scrobbler,
            settings=self._settings,
        )
        self._player.connect("state-changed", self._on_player_state_changed)

        self._artwork_cache = ArtworkCache(
            cache_dir=cache_dir / "artwork",
            worker_pool=self._artwork_pool,
        )
        self._theme_manager = ThemeManager(settings=self._settings)
        self._mpris = MprisService(
            player=self._player,
            app=self,
            artwork_cache=self._artwork_cache,
        )

        self._load_app_stylesheet_and_icons()
        self._setup_actions()
        self._schedule_background_sync()
        self._initialized = True

    def _read_listenbrainz_token(self) -> str | None:
        if self._credential_store is None:
            return None
        try:
            return self._credential_store.get(KEY_LISTENBRAINZ_TOKEN)
        except Exception:
            return None

    def _load_app_stylesheet_and_icons(self) -> None:
        Gtk.Window.set_default_icon_name(APP_ID)
        display = Gdk.Display.get_default()
        if display is None:
            return

        try:
            icon_theme = Gtk.IconTheme.get_for_display(display)
            if self._resource_loaded:
                icon_theme.add_resource_path(f"{RESOURCE_PREFIX}/icons")
            repo_icons = Path(__file__).resolve().parent.parent / "data" / "icons"
            if repo_icons.is_dir():
                icon_theme.add_search_path(str(repo_icons))
            user_icons = Path.home() / ".local" / "share" / "icons"
            if user_icons.is_dir():
                icon_theme.add_search_path(str(user_icons))
        except Exception as exc:
            logger.debug("Failed to register icon paths: %s", exc)

        provider = Gtk.CssProvider()
        loaded_css = False
        if self._resource_loaded:
            try:
                provider.load_from_resource(f"{RESOURCE_PREFIX}/style.css")
                loaded_css = True
            except Exception as exc:
                logger.debug("Failed to load CSS from GResource: %s", exc)

        if not loaded_css:
            fallback_css = Path(__file__).resolve().parent.parent / "data" / "style.css"
            if fallback_css.is_file():
                provider.load_from_path(str(fallback_css))
                loaded_css = True

        if loaded_css:
            Gtk.StyleContext.add_provider_for_display(
                display,
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

    def _setup_actions(self) -> None:
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda _a, _p: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Primary>q"])

        prefs_action = Gio.SimpleAction.new("preferences", None)
        prefs_action.connect("activate", lambda _a, _p: self._open_preferences())
        self.add_action(prefs_action)
        self.set_accels_for_action("app.preferences", ["<Primary>comma"])

        shortcuts_action = Gio.SimpleAction.new("shortcuts", None)
        shortcuts_action.connect(
            "activate", lambda _a, _p: show_shortcuts_dialog(self._window)
        )
        self.add_action(shortcuts_action)
        self.set_accels_for_action("app.shortcuts", ["<Primary>question"])

        about_action = Gio.SimpleAction.new("about", None)
        about_action.connect(
            "activate", lambda _a, _p: show_about_dialog(self._window)
        )
        self.add_action(about_action)

    def _schedule_background_sync(self) -> None:
        if (
            self._worker_pool is None
            or self._scrobbler is None
            or self._storage is None
            or self._ytm_client is None
        ):
            return

        scrobbler = self._scrobbler
        storage = self._storage
        ytm_client = self._ytm_client
        resolver = self._stream_resolver
        player = self._player
        restored_track = self._queue.current_track if self._queue is not None else None
        if player is not None and restored_track is not None:
            player.warm_track(restored_track)

        def _startup_sync() -> None:
            try:
                scrobbler.flush_pending()
            except Exception as exc:
                logger.debug("Startup scrobble flush skipped: %s", exc)

            if not ytm_client.is_authenticated:
                return
            try:
                for pl in storage.list_downloaded_playlists():
                    remote = ytm_client.get_playlist(pl.playlist_id, limit=None)
                    to_dl, _removed = storage.sync_downloaded_playlist(
                        remote, remote.tracks
                    )
                    if resolver is not None:
                        for track in to_dl:
                            resolver.download_track(track, explicit=True)
            except Exception as exc:
                logger.debug("Downloaded playlist background sync skipped: %s", exc)

        self._worker_pool.submit(_startup_sync)

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self._ensure_services()

    def do_activate(self) -> None:
        self._ensure_services()
        self._release_background_hold()

        if self._window is None:
            assert self._player is not None
            assert self._ytm_client is not None
            assert self._storage is not None
            assert self._stream_resolver is not None
            assert self._lyrics_service is not None
            assert self._artwork_cache is not None
            assert self._theme_manager is not None
            assert self._worker_pool is not None

            self._window = CadenceWindow(
                application=self,
                player=self._player,
                ytm_client=self._ytm_client,
                storage=self._storage,
                stream_resolver=self._stream_resolver,
                lyrics_service=self._lyrics_service,
                artwork_cache=self._artwork_cache,
                theme_manager=self._theme_manager,
                worker_pool=self._worker_pool,
                settings=self._settings,
                on_authenticated=self._on_authenticated,
                on_sign_out=self._on_sign_out,
            )
            self._window.connect("close-request", self._on_window_close_request)

        self._window.present()

        if (
            self._creds is None
            and not self._onboarded_this_session
        ):
            self._onboarded_this_session = True
            self._window.show_onboarding()

    def _persist_credential(self, key: str, value: str | None) -> None:
        store = self._credential_store
        if store is not None:
            try:
                if value is None:
                    store.delete(key)
                else:
                    store.set(key, value)
                if value is None and isinstance(store, KeyringCredentialStore) and self._config_dir is not None:
                    FileCredentialStore(self._config_dir).delete(key)
                return
            except Exception as exc:
                logger.warning("Primary credential store write failed (%s); using file fallback", exc)
        if self._config_dir is not None:
            fallback = FileCredentialStore(self._config_dir)
            if value is None:
                fallback.delete(key)
            else:
                fallback.set(key, value)

    def _on_authenticated(self, creds: AuthCredentials) -> None:
        self._creds = creds
        if self._ytm_client is not None:
            self._ytm_client.update_credentials(creds)
        if self._stream_resolver is not None:
            self._stream_resolver.clear_cache()
        if self._worker_pool is not None:
            self._worker_pool.submit(
                self._persist_credential,
                KEY_YTM_AUTH,
                creds.to_json(),
                on_error=lambda exc: logger.warning("Failed to persist YTM credentials: %s", exc),
            )

    def _on_sign_out(self) -> None:
        self._creds = None
        if self._ytm_client is not None:
            self._ytm_client.update_credentials(None)
        if self._stream_resolver is not None:
            self._stream_resolver.clear_cache()
        if self._worker_pool is not None:
            self._worker_pool.submit(
                self._persist_credential,
                KEY_YTM_AUTH,
                None,
                on_error=lambda exc: logger.warning("Failed to clear YTM credentials: %s", exc),
            )
        if self._window is not None:
            self._window.refresh_after_auth_change()

    def _open_preferences(self) -> None:
        if (
            self._settings is None
            or self._storage is None
            or self._credential_store is None
            or self._ytm_client is None
            or self._worker_pool is None
        ):
            return

        def _protected_ids() -> set[str]:
            if self._player is None:
                return set()
            ids: set[str] = set()
            cur = self._player.current_track
            if cur is not None:
                ids.add(cur.video_id)
            nxt = self._player.queue.peek_next()
            if nxt is not None:
                ids.add(nxt.video_id)
            return ids

        dlg = PreferencesDialog(
            settings=self._settings,
            storage=self._storage,
            credential_store=self._credential_store,
            ytm_client=self._ytm_client,
            worker_pool=self._worker_pool,
            on_open_onboarding=lambda: (
                self._window.show_onboarding() if self._window is not None else None
            ),
            on_sign_out=self._on_sign_out,
            protected_video_ids_provider=_protected_ids,
        )
        if self._window is not None:
            dlg.present(self._window)

    def _on_window_close_request(self, window: Gtk.Window) -> bool:
        bg_enabled = self._get_bool_setting("background-playback", False)
        is_playing = (
            self._player is not None
            and self._player.state in (PlaybackState.PLAYING, PlaybackState.BUFFERING)
        )
        if bg_enabled and is_playing:
            self._request_background_portal(window)
            self._ensure_background_hold()
            self._notify_background_playback()
            window.set_visible(False)
            return True
        return False

    def _notify_background_playback(self) -> None:
        """Inform the user when Cadence hides to background without a tray icon."""
        try:
            notif = Gio.Notification.new("Cadence is playing in the background")
            notif.set_body("Reopen Cadence from your apps menu, or press Ctrl+Q while focused to quit.")
            self.send_notification("background-playback", notif)
        except Exception as exc:
            logger.debug("Background playback notification unavailable: %s", exc)

    def _ensure_background_hold(self) -> None:
        if not self._holding_background:
            self.hold()
            self._holding_background = True

    def _release_background_hold(self) -> None:
        if self._holding_background:
            self._holding_background = False
            self.release()

    def _on_player_state_changed(self, _player: Any, state_str: str) -> None:
        if (
            state_str == PlaybackState.STOPPED.value
            and self._window is not None
            and not self._window.get_visible()
        ):
            self._release_background_hold()

    def _request_background_portal(self, window: Gtk.Window) -> None:
        """Request background permission via XDG Desktop Portal safely."""
        try:
            gi.require_version("Xdp", "1.0")
            from gi.repository import Xdp

            portal = Xdp.Portal()
            xdp_parent: Any = None
            try:
                gi.require_version("XdpGtk4", "1.0")
                from gi.repository import XdpGtk4

                xdp_parent = XdpGtk4.parent_new_gtk(window)
            except Exception:
                xdp_parent = None

            def _on_done(p: Xdp.Portal, result: Gio.AsyncResult) -> None:
                try:
                    p.request_background_finish(result)
                except Exception as exc:
                    logger.debug("Background portal request declined/unavailable: %s", exc)

            portal.request_background(
                xdp_parent,
                "Keep music playing in the background",
                None,
                Xdp.BackgroundFlags.NONE,
                None,
                _on_done,
            )
        except Exception as exc:
            logger.debug("Xdp.Portal background request unavailable: %s", exc)

    def do_shutdown(self) -> None:
        try:
            if self._mpris is not None:
                self._mpris.shutdown()
        except Exception as exc:
            logger.debug("MPRIS shutdown error: %s", exc)

        try:
            if self._player is not None:
                self._player.shutdown()
        except Exception as exc:
            logger.debug("Player shutdown error: %s", exc)

        try:
            cleanup_ephemeral_cookies()
        except Exception:
            pass

        try:
            if self._worker_pool is not None:
                self._worker_pool.shutdown(wait=True)
        except Exception as exc:
            logger.debug("WorkerPool shutdown error: %s", exc)

        try:
            if self._artwork_pool is not None:
                self._artwork_pool.shutdown(wait=False)
        except Exception as exc:
            logger.debug("ArtworkPool shutdown error: %s", exc)

        try:
            if self._storage is not None:
                self._storage.close()
        except Exception as exc:
            logger.debug("Storage close error: %s", exc)

        Adw.Application.do_shutdown(self)


def main(argv: list[str] | None = None) -> int:
    """Entry point for Cadence desktop application."""
    app = CadenceApplication()
    return int(app.run(sys.argv if argv is None else argv))
