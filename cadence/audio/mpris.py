"""MPRIS2 D-Bus media player service for Cadence."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gi.repository import Gio, GLib  # type: ignore[import-not-found]

from cadence.audio.player import AudioPlayer, PlaybackState
from cadence.core.models import RepeatMode, Track

if TYPE_CHECKING:
    from cadence.ui.artwork import ArtworkCache

logger = logging.getLogger("cadence.audio.mpris")

MPRIS_BUS_NAME = "org.mpris.MediaPlayer2.io.github.aayush010904.Cadence"
MPRIS_OBJECT_PATH = "/org/mpris/MediaPlayer2"
MPRIS_ROOT_IFACE = "org.mpris.MediaPlayer2"
MPRIS_PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
NO_TRACK_PATH = "/org/mpris/MediaPlayer2/TrackList/NoTrack"

_MPRIS_INTROSPECTION_XML = """
<node>
  <interface name="org.mpris.MediaPlayer2">
    <method name="Raise"/>
    <method name="Quit"/>
    <property name="CanQuit" type="b" access="read"/>
    <property name="CanRaise" type="b" access="read"/>
    <property name="HasTrackList" type="b" access="read"/>
    <property name="Identity" type="s" access="read"/>
    <property name="DesktopEntry" type="s" access="read"/>
    <property name="SupportedUriSchemes" type="as" access="read"/>
    <property name="SupportedMimeTypes" type="as" access="read"/>
  </interface>
  <interface name="org.mpris.MediaPlayer2.Player">
    <method name="Next"/>
    <method name="Previous"/>
    <method name="Pause"/>
    <method name="PlayPause"/>
    <method name="Stop"/>
    <method name="Play"/>
    <method name="Seek">
      <arg direction="in" name="Offset" type="x"/>
    </method>
    <method name="SetPosition">
      <arg direction="in" name="TrackId" type="o"/>
      <arg direction="in" name="Position" type="x"/>
    </method>
    <method name="OpenUri">
      <arg direction="in" name="Uri" type="s"/>
    </method>
    <signal name="Seeked">
      <arg name="Position" type="x"/>
    </signal>
    <property name="PlaybackStatus" type="s" access="read"/>
    <property name="LoopStatus" type="s" access="readwrite"/>
    <property name="Rate" type="d" access="readwrite"/>
    <property name="Shuffle" type="b" access="readwrite"/>
    <property name="Metadata" type="a{sv}" access="read"/>
    <property name="Volume" type="d" access="readwrite"/>
    <property name="Position" type="x" access="read"/>
    <property name="MinimumRate" type="d" access="read"/>
    <property name="MaximumRate" type="d" access="read"/>
    <property name="CanGoNext" type="b" access="read"/>
    <property name="CanGoPrevious" type="b" access="read"/>
    <property name="CanPlay" type="b" access="read"/>
    <property name="CanPause" type="b" access="read"/>
    <property name="CanSeek" type="b" access="read"/>
    <property name="CanControl" type="b" access="read"/>
  </interface>
</node>
"""

_REPEAT_TO_MPRIS: dict[RepeatMode, str] = {
    RepeatMode.OFF: "None",
    RepeatMode.ONE: "Track",
    RepeatMode.ALL: "Playlist",
}
_MPRIS_TO_REPEAT: dict[str, RepeatMode] = {v: k for k, v in _REPEAT_TO_MPRIS.items()}


def mpris_track_id(video_id: str | None) -> str:
    """Encode video_id into a deterministic D-Bus object path containing only [A-Za-z0-9_]."""
    if not video_id:
        return NO_TRACK_PATH

    parts: list[str] = []
    for byte in video_id.encode("utf-8"):
        ch = chr(byte)
        if ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ("0" <= ch <= "9"):
            parts.append(ch)
        else:
            parts.append(f"_{byte:02x}_")
    return f"/org/mpris/MediaPlayer2/Track/{''.join(parts)}"


def build_mpris_metadata(
    track: Track | None,
    art_path: Path | None = None,
) -> dict[str, GLib.Variant]:
    """Build an MPRIS2 a{sv} metadata dictionary of GLib.Variants."""
    if track is None:
        return {
            "mpris:trackid": GLib.Variant("o", mpris_track_id(None)),
        }

    artists = [a for a in track.artists if a] or ["Unknown Artist"]
    length_us = max(0, int(track.duration_sec)) * 1_000_000

    metadata: dict[str, GLib.Variant] = {
        "mpris:trackid": GLib.Variant("o", mpris_track_id(track.video_id)),
        "xesam:title": GLib.Variant("s", track.title),
        "xesam:artist": GLib.Variant("as", artists),
        "xesam:album": GLib.Variant("s", track.album or ""),
        "mpris:length": GLib.Variant("x", length_us),
    }

    if art_path is not None:
        resolved = Path(art_path)
        if resolved.exists():
            metadata["mpris:artUrl"] = GLib.Variant("s", resolved.resolve().as_uri())

    return metadata


class MprisService:
    """Exports org.mpris.MediaPlayer2 and org.mpris.MediaPlayer2.Player on session D-Bus."""

    def __init__(
        self,
        player: AudioPlayer,
        app: Any,
        artwork_cache: ArtworkCache | None = None,
    ) -> None:
        self._player = player
        self._app = app
        self._artwork_cache = artwork_cache

        self._node_info = Gio.DBusNodeInfo.new_for_xml(_MPRIS_INTROSPECTION_XML)
        self._connection: Gio.DBusConnection | None = None
        self._owner_id: int = 0
        self._registration_ids: list[int] = []
        self._signal_ids: list[int] = []
        self._last_art_track_id: str | None = None
        self._current_art_path: Path | None = None

        self._connect_player_signals()
        self._register_dbus()

    def _connect_player_signals(self) -> None:
        self._signal_ids.append(
            self._player.connect("track-changed", self._on_track_changed)
        )
        self._signal_ids.append(
            self._player.connect("state-changed", self._on_state_changed)
        )
        self._signal_ids.append(
            self._player.connect("queue-changed", self._on_queue_changed)
        )
        self._signal_ids.append(
            self._player.connect("duration-changed", self._on_duration_changed)
        )
        self._player.add_seek_listener(self._on_player_seeked)

    def _register_dbus(self) -> None:
        try:
            self._connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as exc:
            logger.debug("Session D-Bus unavailable for MPRIS2: %s", exc)
            self._connection = None
            return

        for iface in self._node_info.interfaces:
            try:
                reg_id = self._connection.register_object(
                    MPRIS_OBJECT_PATH,
                    iface,
                    self._on_method_call,
                    self._on_get_property,
                    self._on_set_property,
                )
            except GLib.Error as exc:
                logger.debug("MPRIS2 interface %s already exported or unavailable: %s", iface.name, exc)
                continue
            if reg_id:
                self._registration_ids.append(reg_id)

        self._owner_id = Gio.bus_own_name_on_connection(
            self._connection,
            MPRIS_BUS_NAME,
            Gio.BusNameOwnerFlags.NONE,
            None,
            None,
        )

    # ------------------------------------------------------------------
    # Artwork resolution (duck-typed against ArtworkCache)
    # ------------------------------------------------------------------

    def _resolve_artwork_for_track(self, track: Track | None) -> Path | None:
        if track is None or self._artwork_cache is None or not track.thumbnail_url:
            return None

        cached = self._artwork_cache.get_cached_path(track.thumbnail_url)
        if cached is not None:
            self._current_art_path = cached
            return cached

        if self._last_art_track_id != track.video_id:
            self._last_art_track_id = track.video_id
            self._current_art_path = None
            expected_id = track.video_id

            def _on_art_ready(path: Path) -> None:
                cur = self._player.current_track
                if cur is None or cur.video_id != expected_id:
                    return
                self._current_art_path = path
                self._emit_properties_changed({"Metadata": self.get_property(MPRIS_PLAYER_IFACE, "Metadata")})

            self._artwork_cache.fetch(track.thumbnail_url, _on_art_ready)

        return self._current_art_path

    # ------------------------------------------------------------------
    # Player signal handlers & D-Bus signal emitters
    # ------------------------------------------------------------------

    def _on_track_changed(self, _player: Any, track: Track | None) -> None:
        self._current_art_path = None
        if track is not None and self._artwork_cache is not None and track.thumbnail_url:
            self._current_art_path = self._artwork_cache.get_cached_path(track.thumbnail_url)
            self._resolve_artwork_for_track(track)
        self._emit_properties_changed(
            {
                "Metadata": self.get_property(MPRIS_PLAYER_IFACE, "Metadata"),
                "CanGoNext": self.get_property(MPRIS_PLAYER_IFACE, "CanGoNext"),
                "CanGoPrevious": self.get_property(MPRIS_PLAYER_IFACE, "CanGoPrevious"),
                "CanPlay": self.get_property(MPRIS_PLAYER_IFACE, "CanPlay"),
                "CanPause": self.get_property(MPRIS_PLAYER_IFACE, "CanPause"),
                "CanSeek": self.get_property(MPRIS_PLAYER_IFACE, "CanSeek"),
            }
        )

    def _on_state_changed(self, _player: Any, _state: str) -> None:
        self._emit_properties_changed(
            {
                "PlaybackStatus": self.get_property(MPRIS_PLAYER_IFACE, "PlaybackStatus"),
                "CanPlay": self.get_property(MPRIS_PLAYER_IFACE, "CanPlay"),
                "CanPause": self.get_property(MPRIS_PLAYER_IFACE, "CanPause"),
            }
        )

    def _on_queue_changed(self, _player: Any) -> None:
        self._emit_properties_changed(
            {
                "CanGoNext": self.get_property(MPRIS_PLAYER_IFACE, "CanGoNext"),
                "CanGoPrevious": self.get_property(MPRIS_PLAYER_IFACE, "CanGoPrevious"),
                "LoopStatus": self.get_property(MPRIS_PLAYER_IFACE, "LoopStatus"),
                "Shuffle": self.get_property(MPRIS_PLAYER_IFACE, "Shuffle"),
            }
        )

    def _on_duration_changed(self, _player: Any, _duration: float) -> None:
        self._emit_properties_changed(
            {
                "Metadata": self.get_property(MPRIS_PLAYER_IFACE, "Metadata"),
            }
        )

    def _on_player_seeked(self, position_sec: float) -> None:
        self.emit_seeked(int(max(0.0, position_sec) * 1_000_000))

    def _emit_properties_changed(self, changed: dict[str, GLib.Variant]) -> None:
        if self._connection is None or not changed:
            return
        try:
            self._connection.emit_signal(
                None,
                MPRIS_OBJECT_PATH,
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                GLib.Variant("(sa{sv}as)", (MPRIS_PLAYER_IFACE, changed, [])),
            )
        except Exception as exc:
            logger.debug("Failed to emit MPRIS PropertiesChanged: %s", exc)

    def emit_seeked(self, position_us: int) -> None:
        """Emit org.mpris.MediaPlayer2.Player.Seeked signal on session bus."""
        if self._connection is None:
            return
        try:
            self._connection.emit_signal(
                None,
                MPRIS_OBJECT_PATH,
                MPRIS_PLAYER_IFACE,
                "Seeked",
                GLib.Variant("(x)", (int(position_us),)),
            )
        except Exception as exc:
            logger.debug("Failed to emit MPRIS Seeked: %s", exc)

    # ------------------------------------------------------------------
    # D-Bus method and property dispatch (also directly testable)
    # ------------------------------------------------------------------

    def handle_method_call(
        self,
        interface_name: str,
        method_name: str,
        parameters: tuple[Any, ...] | GLib.Variant | None = None,
    ) -> None:
        """Dispatch an MPRIS2 D-Bus method call onto AudioPlayer / Application."""
        args: tuple[Any, ...]
        if isinstance(parameters, GLib.Variant):
            args = parameters.unpack()
        elif parameters is None:
            args = ()
        else:
            args = tuple(parameters)

        if interface_name == MPRIS_ROOT_IFACE:
            if method_name == "Raise":
                if self._app is not None:
                    win = (
                        self._app.get_active_window()
                        if hasattr(self._app, "get_active_window")
                        else None
                    )
                    if win is not None and hasattr(win, "present"):
                        win.present()
                    elif hasattr(self._app, "activate"):
                        self._app.activate()
            elif method_name == "Quit":
                if self._app is not None and hasattr(self._app, "quit"):
                    self._app.quit()
            return

        if interface_name == MPRIS_PLAYER_IFACE:
            if method_name == "Play":
                self._player.play()
            elif method_name == "Pause":
                self._player.pause()
            elif method_name == "PlayPause":
                self._player.toggle_play_pause()
            elif method_name == "Stop":
                self._player.stop()
            elif method_name == "Next":
                self._player.next()
            elif method_name == "Previous":
                self._player.previous()
            elif method_name == "Seek":
                offset_us = int(args[0]) if args else 0
                target_sec = max(0.0, self._player.position + (offset_us / 1_000_000.0))
                self._player.seek(target_sec)
            elif method_name == "SetPosition":
                if len(args) >= 2:
                    track_id = str(args[0])
                    position_us = int(args[1])
                    current = self._player.current_track
                    expected = mpris_track_id(current.video_id if current else None)
                    if current is not None and track_id == expected and position_us >= 0:
                        self._player.seek(position_us / 1_000_000.0)
            elif method_name == "OpenUri":
                pass

    def get_property(self, interface_name: str, property_name: str) -> GLib.Variant | None:
        """Return GLib.Variant for a requested MPRIS2 D-Bus property."""
        if interface_name == MPRIS_ROOT_IFACE:
            root_props: dict[str, GLib.Variant] = {
                "CanQuit": GLib.Variant("b", True),
                "CanRaise": GLib.Variant("b", True),
                "HasTrackList": GLib.Variant("b", False),
                "Identity": GLib.Variant("s", "Cadence"),
                "DesktopEntry": GLib.Variant("s", "io.github.aayush010904.Cadence"),
                "SupportedUriSchemes": GLib.Variant("as", ["https", "http", "file"]),
                "SupportedMimeTypes": GLib.Variant(
                    "as",
                    ["audio/mpeg", "audio/ogg", "audio/flac", "audio/mp4", "audio/webm"],
                ),
            }
            return root_props.get(property_name)

        if interface_name != MPRIS_PLAYER_IFACE:
            return None

        track = self._player.current_track
        queue = self._player.queue
        state = self._player.state

        if property_name == "PlaybackStatus":
            if state in (PlaybackState.PLAYING, PlaybackState.BUFFERING):
                status = "Playing"
            elif state == PlaybackState.PAUSED:
                status = "Paused"
            else:
                status = "Stopped"
            return GLib.Variant("s", status)

        if property_name == "LoopStatus":
            return GLib.Variant(
                "s", _REPEAT_TO_MPRIS.get(queue.repeat_mode, "None")
            )

        if property_name in ("Rate", "MinimumRate", "MaximumRate"):
            return GLib.Variant("d", 1.0)

        if property_name == "Shuffle":
            return GLib.Variant("b", bool(queue.shuffle))

        if property_name == "Volume":
            return GLib.Variant("d", float(self._player.volume))

        if property_name == "Position":
            return GLib.Variant("x", int(max(0.0, self._player.position) * 1_000_000))

        if property_name == "Metadata":
            art_path = self._resolve_artwork_for_track(track)
            return GLib.Variant("a{sv}", build_mpris_metadata(track, art_path))

        if property_name == "CanGoNext":
            can_next = queue.peek_next() is not None or bool(queue.autoplay)
            return GLib.Variant("b", can_next)

        if property_name == "CanGoPrevious":
            can_prev = (
                queue.current_index > 0
                or queue.repeat_mode == RepeatMode.ALL
                or track is not None
            )
            return GLib.Variant("b", can_prev)

        if property_name == "CanPlay":
            return GLib.Variant("b", track is not None or bool(queue.tracks))

        if property_name == "CanPause":
            return GLib.Variant("b", track is not None)

        if property_name == "CanSeek":
            return GLib.Variant("b", track is not None)

        if property_name == "CanControl":
            return GLib.Variant("b", True)

        return None

    def set_property(
        self,
        interface_name: str,
        property_name: str,
        value: GLib.Variant | Any,
    ) -> bool:
        """Apply a writable MPRIS2 property change."""
        if interface_name != MPRIS_PLAYER_IFACE:
            return False

        unpacked = value.unpack() if isinstance(value, GLib.Variant) else value

        if property_name == "LoopStatus":
            mode = _MPRIS_TO_REPEAT.get(str(unpacked))
            if mode is None:
                return False
            self._player.set_repeat_mode(mode)
            return True

        if property_name == "Shuffle":
            self._player.set_shuffle(bool(unpacked))
            return True

        if property_name == "Volume":
            self._player.set_volume(float(unpacked))
            self._emit_properties_changed(
                {"Volume": GLib.Variant("d", float(self._player.volume))}
            )
            return True

        if property_name == "Rate":
            return True

        return False

    # ------------------------------------------------------------------
    # Gio.DBusConnection closure callbacks
    # ------------------------------------------------------------------

    def _on_method_call(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        interface_name: str,
        method_name: str,
        parameters: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        try:
            self.handle_method_call(interface_name, method_name, parameters)
            invocation.return_value(None)
        except Exception as exc:
            logger.exception("MPRIS2 method %s.%s failed", interface_name, method_name)
            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.Failed", str(exc)
            )

    def _on_get_property(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        interface_name: str,
        property_name: str,
    ) -> GLib.Variant:
        prop = self.get_property(interface_name, property_name)
        if prop is None:
            return GLib.Variant("s", "")
        return prop

    def _on_set_property(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        interface_name: str,
        property_name: str,
        value: GLib.Variant,
    ) -> bool:
        return self.set_property(interface_name, property_name, value)

    def shutdown(self) -> None:
        """Unregister D-Bus object, unown bus name, and disconnect player signals."""
        for sig_id in self._signal_ids:
            self._player.disconnect(sig_id)
        self._signal_ids.clear()
        self._player.remove_seek_listener(self._on_player_seeked)

        if self._connection is not None:
            for reg_id in self._registration_ids:
                self._connection.unregister_object(reg_id)
            self._registration_ids.clear()
            if self._owner_id:
                Gio.bus_unown_name(self._owner_id)
                self._owner_id = 0
            self._connection = None
