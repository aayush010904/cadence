"""UI module import, application instantiation, and display-conditional smoke tests."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import gi
import pytest

gi.require_version("Gdk", "4.0")
from gi.repository import Gdk

UI_MODULES = [
    "cadence.main",
    "cadence.__main__",
    "cadence.ui.window",
    "cadence.ui.player_bar",
    "cadence.ui.now_playing",
    "cadence.ui.profile_button",
    "cadence.ui.skeletons",
    "cadence.ui.errors",
    "cadence.ui.queue_lyrics_pane",
    "cadence.ui.views.home",
    "cadence.ui.views.search",
    "cadence.ui.views.library",
    "cadence.ui.views.detail",
    "cadence.ui.dialogs.app_dialogs",
    "cadence.ui.dialogs.onboarding",
    "cadence.ui.dialogs.preferences",
    "cadence.ui.dialogs.playlist_dialog",
]


def _has_live_display() -> bool:
    has_env = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return has_env and Gdk.Display.get_default() is not None


@pytest.mark.parametrize("module_name", UI_MODULES)
def test_ui_module_imports_cleanly(module_name: str) -> None:
    mod = importlib.import_module(module_name)
    assert mod is not None


def test_cadence_application_headless_instantiation_and_xdg_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_data = Path(__file__).resolve().parent.parent / "build" / "data"
    if build_data.is_dir():
        monkeypatch.setenv("GSETTINGS_SCHEMA_DIR", str(build_data))
        gresource = build_data / "cadence.gresource"
        if gresource.is_file():
            monkeypatch.setenv("CADENCE_GRESOURCE_PATH", str(gresource))

    from cadence.main import APP_ID, CadenceApplication, _xdg_dir
    from cadence.ui.player_bar import format_duration

    assert format_duration(0) == "0:00"
    assert format_duration(65) == "1:05"
    assert format_duration(3661) == "1:01:01"

    old_umask = os.umask(0o022)
    try:
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
        d = _xdg_dir("XDG_DATA_HOME", Path(".local/share"))
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
    finally:
        os.umask(old_umask)

    app = CadenceApplication()
    assert app.get_application_id() == APP_ID


def test_window_and_dialogs_smoke_when_display_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not _has_live_display():
        pytest.skip("Requires live DISPLAY or WAYLAND_DISPLAY with accessible Gdk.Display")

    build_data = Path(__file__).resolve().parent.parent / "build" / "data"
    if build_data.is_dir():
        monkeypatch.setenv("GSETTINGS_SCHEMA_DIR", str(build_data))
        gresource = build_data / "cadence.gresource"
        if gresource.is_file():
            monkeypatch.setenv("CADENCE_GRESOURCE_PATH", str(gresource))

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    from cadence.main import CadenceApplication
    from cadence.ui.dialogs.onboarding import OnboardingDialog
    from cadence.ui.dialogs.playlist_dialog import PlaylistFormDialog
    from cadence.ui.dialogs.preferences import PreferencesDialog

    app = CadenceApplication()
    app._ensure_services()

    assert app._settings is not None
    assert app._storage is not None
    assert app._credential_store is not None
    assert app._ytm_client is not None
    assert app._worker_pool is not None

    try:
        app.do_activate()
        assert app._window is not None
        assert app._window.get_title() == "Cadence"

        prefs = PreferencesDialog(
            settings=app._settings,
            storage=app._storage,
            credential_store=app._credential_store,
            ytm_client=app._ytm_client,
            worker_pool=app._worker_pool,
            on_open_onboarding=lambda: None,
            on_sign_out=lambda: None,
        )
        assert prefs.get_title() == "Preferences"

        onboard = OnboardingDialog(
            worker_pool=app._worker_pool,
            on_authenticated=lambda _c: None,
        )
        assert onboard.get_title() == "Sign in to YouTube Music"

        pl_dlg = PlaylistFormDialog(on_submit=lambda _t, _d, _p: None)
        assert pl_dlg.get_title() == "New Playlist"
    finally:
        app.do_shutdown()


def test_home_view_exposes_invalidate_and_resets_loaded_state() -> None:
    from cadence.ui.views.home import HomeView

    assert callable(getattr(HomeView, "invalidate", None))
    fake_view = SimpleNamespace(_loaded=True, _loading=True, _generation=3)
    HomeView.invalidate(fake_view)  # type: ignore[arg-type]
    assert fake_view._loaded is False
    assert fake_view._loading is False
    assert fake_view._generation == 4


def test_do_shutdown_shuts_down_worker_pool_before_closing_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build_data = Path(__file__).resolve().parent.parent / "build" / "data"
    if build_data.is_dir():
        monkeypatch.setenv("GSETTINGS_SCHEMA_DIR", str(build_data))
        gresource = build_data / "cadence.gresource"
        if gresource.is_file():
            monkeypatch.setenv("CADENCE_GRESOURCE_PATH", str(gresource))

    from gi.repository import Adw
    from cadence.main import CadenceApplication

    app = CadenceApplication()
    events: list[str] = []

    app._mpris = SimpleNamespace(shutdown=lambda: events.append("mpris.shutdown"))  # type: ignore[assignment]
    app._player = SimpleNamespace(shutdown=lambda: events.append("player.shutdown"))  # type: ignore[assignment]
    app._worker_pool = SimpleNamespace(  # type: ignore[assignment]
        shutdown=lambda wait=True: events.append(f"worker_pool.shutdown(wait={wait})")
    )
    app._storage = SimpleNamespace(close=lambda: events.append("storage.close"))  # type: ignore[assignment]

    monkeypatch.setattr(Adw.Application, "do_shutdown", lambda _self: events.append("adw.do_shutdown"))

    app.do_shutdown()

    assert "worker_pool.shutdown(wait=True)" in events
    assert "storage.close" in events
    assert events.index("player.shutdown") < events.index("worker_pool.shutdown(wait=True)")
    assert events.index("worker_pool.shutdown(wait=True)") < events.index("storage.close")
    assert events.index("storage.close") < events.index("adw.do_shutdown")


def test_friendly_error_message_hides_technical_jargon() -> None:
    from cadence.core.ytm_client import AuthExpiredError, NetworkOfflineError
    from cadence.ui.errors import friendly_error_message

    offline_msg = friendly_error_message(NetworkOfflineError("ConnectionError: [Errno -2]"))
    assert "offline" in offline_msg.lower()
    assert "Errno" not in offline_msg

    auth_msg = friendly_error_message(AuthExpiredError("HTTP 401 SAPISID missing"), context="auth")
    assert "SAPISID" not in auth_msg
    assert "401" not in auth_msg

    generic_msg = friendly_error_message(RuntimeError("KeyError: 'videoRenderer'"), context="search")
    assert "KeyError" not in generic_msg
    assert "videoRenderer" not in generic_msg


def test_compiled_gschema_contains_all_xml_keys() -> None:
    import xml.etree.ElementTree as ET
    from gi.repository import Gio

    root_dir = Path(__file__).resolve().parent.parent
    compiled = root_dir / "build" / "data" / "gschemas.compiled"
    if not compiled.is_file():
        pytest.skip("build/data/gschemas.compiled not built")

    xml_path = root_dir / "data" / "io.github.cadence_music.Cadence.gschema.xml"
    tree = ET.parse(xml_path)
    expected_keys = {el.attrib["name"] for el in tree.findall(".//key")}
    assert expected_keys

    src = Gio.SettingsSchemaSource.new_from_directory(
        str(compiled.parent), Gio.SettingsSchemaSource.get_default(), False
    )
    schema = src.lookup("io.github.cadence_music.Cadence", True)
    assert schema is not None
    for key in expected_keys:
        assert schema.has_key(key), f"Compiled GSchema missing key: {key}"
