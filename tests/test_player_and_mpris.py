"""Unit tests for cadence.audio.player and cadence.audio.mpris."""

from __future__ import annotations

from pathlib import Path
import re
import threading
import time
from typing import Any
from unittest.mock import MagicMock

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # type: ignore[import-not-found]

from cadence.audio.mpris import (
    MPRIS_PLAYER_IFACE,
    MPRIS_ROOT_IFACE,
    NO_TRACK_PATH,
    MprisService,
    build_mpris_metadata,
    mpris_track_id,
)
from cadence.audio.player import AudioPlayer, PlaybackState
from cadence.core.models import AudioQuality, RepeatMode, Track
from cadence.core.queue import QueueManager
from cadence.core.scrobbler import ListenBrainzScrobbler
from cadence.core.storage import Storage
from cadence.core.stream_resolver import ResolvedStream
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import AuthExpiredError


class FakeBus:
    """Minimal Gst.Bus double supporting signal watch and message dispatch."""

    def __init__(self) -> None:
        self._handlers: dict[int, Any] = {}
        self._next_id = 1
        self.signal_watch_added = False

    def add_signal_watch(self) -> None:
        self.signal_watch_added = True

    def remove_signal_watch(self) -> None:
        self.signal_watch_added = False

    def connect(self, signal_name: str, callback: Any) -> int:
        assert signal_name == "message"
        hid = self._next_id
        self._next_id += 1
        self._handlers[hid] = callback
        return hid

    def disconnect(self, hid: int) -> None:
        self._handlers.pop(hid, None)

    def emit_message(self, message: Any) -> None:
        for cb in list(self._handlers.values()):
            cb(self, message)


class FakePlaybin:
    """Thread-safe fake GStreamer playbin3 element for headless unit tests."""

    def __init__(self) -> None:
        self.bus = FakeBus()
        self.properties: dict[str, Any] = {"uri": None, "volume": 1.0}
        self.set_uri_history: list[str] = []
        self.state_history: list[Any] = []
        self.current_state = Gst.State.NULL
        self.position_ns = 0
        self.duration_ns = 0
        self.seek_calls: list[int] = []
        self.seek_return = True
        self.query_position_at_state_change: list[tuple[Any, int]] = []
        self._signals: dict[str, list[Any]] = {}

    def get_bus(self) -> FakeBus:
        return self.bus

    def connect(self, signal_name: str, callback: Any) -> int:
        self._signals.setdefault(signal_name, []).append(callback)
        return len(self._signals[signal_name])

    def emit_signal(self, signal_name: str, *args: Any) -> None:
        for cb in list(self._signals.get(signal_name, [])):
            cb(self, *args)

    def set_property(self, name: str, value: Any) -> None:
        self.properties[name] = value
        if name == "uri":
            self.set_uri_history.append(value)

    def get_property(self, name: str) -> Any:
        return self.properties.get(name)

    def set_state(self, state: Any) -> Any:
        self.state_history.append(state)
        self.query_position_at_state_change.append((state, self.position_ns))
        self.current_state = state
        return Gst.StateChangeReturn.SUCCESS

    def query_position(self, fmt: Any) -> tuple[bool, int]:
        assert fmt == Gst.Format.TIME
        return (True, self.position_ns)

    def query_duration(self, fmt: Any) -> tuple[bool, int]:
        assert fmt == Gst.Format.TIME
        return (self.duration_ns > 0, self.duration_ns)

    def seek_simple(self, fmt: Any, _flags: Any, pos_ns: int) -> bool:
        assert fmt == Gst.Format.TIME
        self.seek_calls.append(pos_ns)
        if self.seek_return:
            self.position_ns = pos_ns
        return self.seek_return


class FakeSoupSource:
    """Fake GStreamer souphttpsrc element."""

    def __init__(self, has_user_agent: bool = True) -> None:
        self._has_ua = has_user_agent
        self.props: dict[str, Any] = {}

    def find_property(self, name: str) -> Any:
        if name == "user-agent" and self._has_ua:
            return object()
        return None

    def set_property(self, name: str, value: Any) -> None:
        self.props[name] = value


class FakeMessage:
    """Minimal Gst.Message double."""

    def __init__(
        self,
        msg_type: Any,
        *,
        src: Any = None,
        error: tuple[str, str | None] | None = None,
        buffering: int = 100,
        state_changed: tuple[Any, Any, Any] | None = None,
    ) -> None:
        self.type = msg_type
        self.src = src
        self._error = error
        self._buffering = buffering
        self._state_changed = state_changed

    def parse_error(self) -> tuple[str, str | None]:
        assert self._error is not None
        return self._error

    def parse_buffering(self) -> int:
        return self._buffering

    def parse_state_changed(self) -> tuple[Any, Any, Any]:
        assert self._state_changed is not None
        return self._state_changed


class FakeSettings:
    """Minimal Gio.Settings double supporting live reads and volume signals."""

    def __init__(self, values: dict[str, Any] | None = None) -> None:
        self.values: dict[str, Any] = {
            "audio-quality": "best",
            "gapless-playback": True,
            "sync-ytm-history": True,
            "auto-cache-enabled": False,
            "auto-cache-limit-mb": 1024,
            "volume": 1.0,
        }
        if values:
            self.values.update(values)
        self._signals: dict[int, tuple[str, Any]] = {}
        self._next_id = 1

    def connect(self, signal_name: str, cb: Any) -> int:
        hid = self._next_id
        self._next_id += 1
        self._signals[hid] = (signal_name, cb)
        return hid

    def disconnect(self, hid: int) -> None:
        self._signals.pop(hid, None)

    def get_string(self, key: str) -> str:
        return str(self.values[key])

    def get_boolean(self, key: str) -> bool:
        return bool(self.values[key])

    def get_int(self, key: str) -> int:
        return int(self.values[key])

    def get_double(self, key: str) -> float:
        return float(self.values[key])

    def set_double(self, key: str, value: float) -> None:
        self.values[key] = float(value)
        for sig, cb in list(self._signals.values()):
            if sig == f"changed::{key}":
                cb(self, key)


def _sync_worker_pool() -> WorkerPool:
    return WorkerPool(max_workers=2, dispatcher=lambda fn: fn())


def _wait_until(predicate: Any, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


def _make_track(vid: str = "vid_1", duration: int = 200) -> Track:
    return Track(
        video_id=vid,
        title=f"Title {vid}",
        artists=["Artist A", "Artist B"],
        album="Album Z",
        duration_sec=duration,
        thumbnail_url=f"https://example.com/{vid}.jpg",
    )


def _make_player(
    tmp_path: Path,
    *,
    resolver: Any = None,
    ytm_client: Any = None,
    scrobbler: Any = None,
    settings: Any = None,
    autoplay: bool = False,
) -> tuple[AudioPlayer, FakePlaybin, Storage, WorkerPool]:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    playbin = FakePlaybin()
    pool = _sync_worker_pool()
    queue = QueueManager(autoplay=autoplay)
    if resolver is None:
        resolver = MagicMock()
        resolver.resolve.side_effect = lambda vid, **_kw: ResolvedStream(
            video_id=vid,
            uri=f"https://stream.example.com/{vid}.opus",
            is_local=False,
            codec="opus",
            bitrate=160,
            http_headers={"User-Agent": "CadenceTestAgent/1.0"},
        )
    player = AudioPlayer(
        queue=queue,
        resolver=resolver,
        storage=storage,
        worker_pool=pool,
        ytm_client=ytm_client,
        scrobbler=scrobbler,
        settings=settings,
        playbin_factory=lambda: playbin,
    )
    return player, playbin, storage, pool


def test_play_track_resolves_and_applies_user_agent(tmp_path: Path) -> None:
    ytm = MagicMock()
    scrobbler = MagicMock()
    player, playbin, storage, pool = _make_player(
        tmp_path, ytm_client=ytm, scrobbler=scrobbler
    )
    try:
        events: list[Track] = []
        states: list[str] = []
        player.connect("track-changed", lambda _p, t: events.append(t))
        player.connect("state-changed", lambda _p, s: states.append(s))

        t1 = _make_track("abc-123")
        player.play_track(t1)

        _wait_until(
            lambda: playbin.get_property("uri") is not None
            and player.state == PlaybackState.PLAYING
            and len(events) == 1
        )

        assert playbin.get_property("uri") == "https://stream.example.com/abc-123.opus"
        assert playbin.current_state == Gst.State.PLAYING
        assert player.state == PlaybackState.PLAYING
        assert events[0].video_id == "abc-123"
        assert PlaybackState.PLAYING.value in states

        # Verify source-setup applies User-Agent on souphttpsrc
        src = FakeSoupSource(has_user_agent=True)
        playbin.emit_signal("source-setup", src)
        assert src.props["user-agent"] == "CadenceTestAgent/1.0"

        # Source without user-agent property is ignored safely
        no_ua_src = FakeSoupSource(has_user_agent=False)
        playbin.emit_signal("source-setup", no_ua_src)
        assert "user-agent" not in no_ua_src.props

        _wait_until(lambda: ytm.report_playback.called and scrobbler.notify_playing_now.called)
        ytm.report_playback.assert_called_once_with("abc-123")
        scrobbler.notify_playing_now.assert_called_once_with(t1)
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_seek_retries_accurate_and_defers_pending_seek_until_async_done(tmp_path: Path) -> None:
    player, playbin, storage, pool = _make_player(tmp_path)
    try:
        t = _make_track("seek_vid", duration=180)
        player.play_track(t)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        # 1. KEY_UNIT fails, ACCURATE succeeds
        flags_seen: list[Any] = []

        def _seek_accurate_only(fmt: Any, flags: Any, pos_ns: int) -> bool:
            flags_seen.append(flags)
            if flags & Gst.SeekFlags.KEY_UNIT:
                return False
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_accurate_only  # type: ignore[method-assign]
        assert player.seek(42.0) is True
        assert len(flags_seen) == 2
        assert bool(flags_seen[0] & Gst.SeekFlags.KEY_UNIT)
        assert bool(flags_seen[1] & Gst.SeekFlags.ACCURATE)
        assert playbin.position_ns == 42 * Gst.SECOND

        # 2. Both fail (still prerolling) -> deferred to _pending_seek_sec and applied on ASYNC_DONE
        playbin.seek_simple = lambda fmt, flags, pos_ns: False  # type: ignore[method-assign]
        assert player.seek(75.0) is False
        assert player._pending_seek_sec == 75.0

        applied: list[int] = []

        def _seek_now(fmt: Any, flags: Any, pos_ns: int) -> bool:
            applied.append(pos_ns)
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_now  # type: ignore[method-assign]
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.ASYNC_DONE))
        assert applied == [75 * Gst.SECOND]
        assert player._pending_seek_sec is None
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_http_403_retry_reads_position_before_reset_and_caps_at_one(tmp_path: Path) -> None:
    resolver = MagicMock()
    urls = [
        ResolvedStream(
            video_id="v403",
            uri="https://stream.example.com/expired.opus",
            is_local=False,
            codec="opus",
            bitrate=128,
        ),
        ResolvedStream(
            video_id="v403",
            uri="https://stream.example.com/refreshed.opus",
            is_local=False,
            codec="opus",
            bitrate=128,
        ),
        ResolvedStream(
            video_id="v403",
            uri="https://stream.example.com/should_not_be_used.opus",
            is_local=False,
            codec="opus",
            bitrate=128,
        ),
    ]
    resolver.resolve.side_effect = urls

    player, playbin, storage, pool = _make_player(tmp_path, resolver=resolver)
    try:
        errors: list[str] = []
        player.connect("error-occurred", lambda _p, msg: errors.append(msg))

        t = _make_track("v403", duration=300)
        player.play_track(t)
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/expired.opus"
            and player.state == PlaybackState.PLAYING
        )

        # Advance playback position to 42.5s before 403 occurs
        saved_ns = int(42.5 * Gst.SECOND)
        playbin.position_ns = saved_ns
        playbin.duration_ns = 300 * Gst.SECOND

        # Inject HTTP 403 bus error
        playbin.bus.emit_message(
            FakeMessage(
                Gst.MessageType.ERROR,
                error=("HTTP 403 Forbidden", "souphttpsrc status 403"),
            )
        )

        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/refreshed.opus"
            and player.state == PlaybackState.PLAYING
            and any(ns == saved_ns for ns in playbin.seek_calls)
        )
        resolver.invalidate.assert_called_once_with("v403")
        assert resolver.resolve.call_count == 2
        assert resolver.resolve.call_args_list[1].kwargs["force_refresh"] is True
        # Position was read before NULL reset and seeked back on retry
        assert any(ns == saved_ns for ns in playbin.seek_calls)
        assert not errors

        # A second 403 on the same playback attempt MUST NOT retry again
        playbin.bus.emit_message(
            FakeMessage(
                Gst.MessageType.ERROR,
                error=("HTTP 403 Forbidden", "souphttpsrc status 403"),
            )
        )
        _wait_until(lambda: len(errors) == 1)
        assert resolver.resolve.call_count == 2
        assert player.state == PlaybackState.STOPPED
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_seek_retries_accurate_and_defers_pending_seek_until_async_done(tmp_path: Path) -> None:
    player, playbin, storage, pool = _make_player(tmp_path)
    try:
        t = _make_track("seek_vid", duration=180)
        player.play_track(t)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        # 1. KEY_UNIT fails, ACCURATE succeeds
        flags_seen: list[Any] = []

        def _seek_accurate_only(fmt: Any, flags: Any, pos_ns: int) -> bool:
            flags_seen.append(flags)
            if flags & Gst.SeekFlags.KEY_UNIT:
                return False
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_accurate_only  # type: ignore[method-assign]
        assert player.seek(42.0) is True
        assert len(flags_seen) == 2
        assert bool(flags_seen[0] & Gst.SeekFlags.KEY_UNIT)
        assert bool(flags_seen[1] & Gst.SeekFlags.ACCURATE)
        assert playbin.position_ns == 42 * Gst.SECOND

        # 2. Both fail (still prerolling) -> deferred to _pending_seek_sec and applied on ASYNC_DONE
        playbin.seek_simple = lambda fmt, flags, pos_ns: False  # type: ignore[method-assign]
        assert player.seek(75.0) is False
        assert player._pending_seek_sec == 75.0

        applied: list[int] = []

        def _seek_now(fmt: Any, flags: Any, pos_ns: int) -> bool:
            applied.append(pos_ns)
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_now  # type: ignore[method-assign]
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.ASYNC_DONE))
        assert applied == [75 * Gst.SECOND]
        assert player._pending_seek_sec is None
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_gapless_prefetch_about_to_finish_and_stream_start(tmp_path: Path) -> None:
    t1 = _make_track("t1", duration=180)
    t2 = _make_track("t2", duration=210)
    t3 = _make_track("t3", duration=190)

    player, playbin, storage, pool = _make_player(tmp_path)
    try:
        track_changes: list[str] = []
        player.connect("track-changed", lambda _p, t: track_changes.append(t.video_id))

        player.play_queue([t1, t2, t3], start_index=0)

        # Wait until t1 is playing AND t2 has been pre-fetched
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/t1.opus"
            and player.state == PlaybackState.PLAYING
        )
        _wait_until(lambda: player._prefetched_stream is not None)
        assert player._prefetched_stream.video_id == "t2"

        # GStreamer emits about-to-finish -> player sets next URI gaplessly
        playbin.emit_signal("about-to-finish")
        assert playbin.get_property("uri") == "https://stream.example.com/t2.opus"

        # GStreamer emits STREAM_START -> queue advances to t2, emits track-changed, pre-fetches t3
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.STREAM_START))
        _wait_until(lambda: track_changes == ["t1", "t2"])
        assert player.queue.current_index == 1
        assert player.current_track.video_id == "t2"
        _wait_until(
            lambda: player._prefetched_stream is not None
            and player._prefetched_stream.video_id == "t3"
        )
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_seek_retries_accurate_and_defers_pending_seek_until_async_done(tmp_path: Path) -> None:
    player, playbin, storage, pool = _make_player(tmp_path)
    try:
        t = _make_track("seek_vid", duration=180)
        player.play_track(t)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        # 1. KEY_UNIT fails, ACCURATE succeeds
        flags_seen: list[Any] = []

        def _seek_accurate_only(fmt: Any, flags: Any, pos_ns: int) -> bool:
            flags_seen.append(flags)
            if flags & Gst.SeekFlags.KEY_UNIT:
                return False
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_accurate_only  # type: ignore[method-assign]
        assert player.seek(42.0) is True
        assert len(flags_seen) == 2
        assert bool(flags_seen[0] & Gst.SeekFlags.KEY_UNIT)
        assert bool(flags_seen[1] & Gst.SeekFlags.ACCURATE)
        assert playbin.position_ns == 42 * Gst.SECOND

        # 2. Both fail (still prerolling) -> deferred to _pending_seek_sec and applied on ASYNC_DONE
        playbin.seek_simple = lambda fmt, flags, pos_ns: False  # type: ignore[method-assign]
        assert player.seek(75.0) is False
        assert player._pending_seek_sec == 75.0

        applied: list[int] = []

        def _seek_now(fmt: Any, flags: Any, pos_ns: int) -> bool:
            applied.append(pos_ns)
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_now  # type: ignore[method-assign]
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.ASYNC_DONE))
        assert applied == [75 * Gst.SECOND]
        assert player._pending_seek_sec is None
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_autoplay_extends_queue_with_watch_playlist(tmp_path: Path) -> None:
    seed = _make_track("seed_1")
    rec1 = _make_track("rec_1")
    rec2 = _make_track("rec_2")

    ytm = MagicMock()
    ytm.get_watch_playlist.return_value = [seed, rec1, rec2]

    player, playbin, storage, pool = _make_player(tmp_path, ytm_client=ytm, autoplay=True)
    try:
        queue_changed_count = 0

        def _on_q(_p: Any) -> None:
            nonlocal queue_changed_count
            queue_changed_count += 1

        player.connect("queue-changed", _on_q)
        player.play_track(seed)

        _wait_until(lambda: len(player.queue.tracks) == 3 and queue_changed_count >= 2)
        ytm.get_watch_playlist.assert_called_once_with("seed_1")
        assert [t.video_id for t in player.queue.tracks] == ["seed_1", "rec_1", "rec_2"]
        assert queue_changed_count >= 2
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_seek_retries_accurate_and_defers_pending_seek_until_async_done(tmp_path: Path) -> None:
    player, playbin, storage, pool = _make_player(tmp_path)
    try:
        t = _make_track("seek_vid", duration=180)
        player.play_track(t)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        # 1. KEY_UNIT fails, ACCURATE succeeds
        flags_seen: list[Any] = []

        def _seek_accurate_only(fmt: Any, flags: Any, pos_ns: int) -> bool:
            flags_seen.append(flags)
            if flags & Gst.SeekFlags.KEY_UNIT:
                return False
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_accurate_only  # type: ignore[method-assign]
        assert player.seek(42.0) is True
        assert len(flags_seen) == 2
        assert bool(flags_seen[0] & Gst.SeekFlags.KEY_UNIT)
        assert bool(flags_seen[1] & Gst.SeekFlags.ACCURATE)
        assert playbin.position_ns == 42 * Gst.SECOND

        # 2. Both fail (still prerolling) -> deferred to _pending_seek_sec and applied on ASYNC_DONE
        playbin.seek_simple = lambda fmt, flags, pos_ns: False  # type: ignore[method-assign]
        assert player.seek(75.0) is False
        assert player._pending_seek_sec == 75.0

        applied: list[int] = []

        def _seek_now(fmt: Any, flags: Any, pos_ns: int) -> bool:
            applied.append(pos_ns)
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_now  # type: ignore[method-assign]
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.ASYNC_DONE))
        assert applied == [75 * Gst.SECOND]
        assert player._pending_seek_sec is None
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_scrobble_on_poll_position_and_auto_cache_settings(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    playbin = FakePlaybin()
    pool = _sync_worker_pool()

    cached_file = storage.downloads_dir / "track_scrobble.opus"
    cached_file.write_bytes(b"audio")

    resolver = MagicMock()
    resolver.resolve.return_value = ResolvedStream(
        video_id="track_scrobble",
        uri="https://stream.example.com/track_scrobble.opus",
        is_local=False,
        codec="opus",
        bitrate=160,
    )
    resolver.download_track.return_value = cached_file

    posted_payloads: list[dict[str, Any]] = []

    def _fake_http_post(url: str, json: dict[str, Any], **_kw: Any) -> Any:
        posted_payloads.append({"url": url, "json": json})
        resp = MagicMock()
        resp.status_code = 200
        return resp

    scrobbler = ListenBrainzScrobbler(
        storage=storage,
        token_provider=lambda: "lb-secret-token",
        enabled_provider=True,
        http_post=_fake_http_post,
    )
    settings = FakeSettings(
        {
            "auto-cache-enabled": True,
            "auto-cache-limit-mb": 128,
            "gapless-playback": False,
        }
    )

    player = AudioPlayer(
        queue=QueueManager(),
        resolver=resolver,
        storage=storage,
        worker_pool=pool,
        scrobbler=scrobbler,
        settings=settings,
        playbin_factory=lambda: playbin,
    )
    try:
        t = _make_track("track_scrobble", duration=200)
        player.play_track(t)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)
        _wait_until(lambda: resolver.download_track.called)

        # Before 50% threshold (50s / 200s): no scrobble
        playbin.position_ns = 50 * Gst.SECOND
        playbin.duration_ns = 200 * Gst.SECOND
        player.poll_position()
        assert len([p for p in posted_payloads if p["json"]["listen_type"] == "single"]) == 0

        # Past 50% threshold (110s / 200s): scrobbles exactly once
        playbin.position_ns = 110 * Gst.SECOND
        player.poll_position()
        player.poll_position()
        _wait_until(
            lambda: len([p for p in posted_payloads if p["json"]["listen_type"] == "single"]) == 1
        )
        assert len([p for p in posted_payloads if p["json"]["listen_type"] == "single"]) == 1
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_seek_retries_accurate_and_defers_pending_seek_until_async_done(tmp_path: Path) -> None:
    player, playbin, storage, pool = _make_player(tmp_path)
    try:
        t = _make_track("seek_vid", duration=180)
        player.play_track(t)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        # 1. KEY_UNIT fails, ACCURATE succeeds
        flags_seen: list[Any] = []

        def _seek_accurate_only(fmt: Any, flags: Any, pos_ns: int) -> bool:
            flags_seen.append(flags)
            if flags & Gst.SeekFlags.KEY_UNIT:
                return False
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_accurate_only  # type: ignore[method-assign]
        assert player.seek(42.0) is True
        assert len(flags_seen) == 2
        assert bool(flags_seen[0] & Gst.SeekFlags.KEY_UNIT)
        assert bool(flags_seen[1] & Gst.SeekFlags.ACCURATE)
        assert playbin.position_ns == 42 * Gst.SECOND

        # 2. Both fail (still prerolling) -> deferred to _pending_seek_sec and applied on ASYNC_DONE
        playbin.seek_simple = lambda fmt, flags, pos_ns: False  # type: ignore[method-assign]
        assert player.seek(75.0) is False
        assert player._pending_seek_sec == 75.0

        applied: list[int] = []

        def _seek_now(fmt: Any, flags: Any, pos_ns: int) -> bool:
            applied.append(pos_ns)
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_now  # type: ignore[method-assign]
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.ASYNC_DONE))
        assert applied == [75 * Gst.SECOND]
        assert player._pending_seek_sec is None
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_mpris_track_id_encoding_and_metadata(tmp_path: Path) -> None:
    assert mpris_track_id(None) == NO_TRACK_PATH
    assert mpris_track_id("") == NO_TRACK_PATH
    assert GLib.Variant("o", mpris_track_id(None)).unpack() == NO_TRACK_PATH

    ids = ["dQw4w9WgXcQ", "abc-123_XYZ", "a_b", "a-b", "a_2d_b", "---___"]
    encoded_paths = [mpris_track_id(vid) for vid in ids]
    assert len(set(encoded_paths)) == len(ids)

    for path in encoded_paths:
        assert path.startswith("/org/mpris/MediaPlayer2/Track/")
        tail = path.rsplit("/", 1)[-1]
        assert re.fullmatch(r"[A-Za-z0-9_]+", tail) is not None
        assert "-" not in path
        variant = GLib.Variant("o", path)
        assert variant.unpack() == path

    art = tmp_path / "cover.jpg"
    art.write_bytes(b"fake-jpg")

    track = _make_track("vid-with-dash", duration=245)
    meta = build_mpris_metadata(track, art_path=art)
    assert meta["mpris:trackid"].get_type_string() == "o"
    assert meta["mpris:trackid"].unpack() == mpris_track_id("vid-with-dash")
    assert meta["xesam:title"].unpack() == "Title vid-with-dash"
    assert meta["xesam:artist"].unpack() == ["Artist A", "Artist B"]
    assert meta["xesam:album"].unpack() == "Album Z"
    assert meta["mpris:length"].get_type_string() == "x"
    assert meta["mpris:length"].unpack() == 245_000_000
    assert meta["mpris:artUrl"].unpack() == art.resolve().as_uri()

    # Empty metadata when track is None
    empty_meta = build_mpris_metadata(None)
    assert list(empty_meta.keys()) == ["mpris:trackid"]
    assert empty_meta["mpris:trackid"].unpack() == NO_TRACK_PATH


def test_mpris_service_method_dispatch_and_properties(tmp_path: Path) -> None:
    t1 = _make_track("mpris-1", duration=180)
    t2 = _make_track("mpris-2", duration=220)
    art_file = tmp_path / "art.jpg"
    art_file.write_bytes(b"img")

    artwork_cache = MagicMock()
    artwork_cache.get_cached_path.return_value = art_file

    app = MagicMock()
    player, playbin, storage, pool = _make_player(tmp_path)
    mpris = MprisService(player=player, app=app, artwork_cache=artwork_cache)
    try:
        player.play_queue([t1, t2], start_index=0)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        # PlaybackStatus, Metadata, CanGoNext
        assert mpris.get_property(MPRIS_PLAYER_IFACE, "PlaybackStatus").unpack() == "Playing"
        assert mpris.get_property(MPRIS_PLAYER_IFACE, "CanGoNext").unpack() is True
        meta = mpris.get_property(MPRIS_PLAYER_IFACE, "Metadata").unpack()
        assert meta["mpris:trackid"] == mpris_track_id("mpris-1")
        assert meta["mpris:artUrl"] == art_file.resolve().as_uri()

        # PlayPause toggles PLAYING -> PAUSED -> PLAYING
        mpris.handle_method_call(MPRIS_PLAYER_IFACE, "PlayPause")
        assert player.state == PlaybackState.PAUSED
        assert mpris.get_property(MPRIS_PLAYER_IFACE, "PlaybackStatus").unpack() == "Paused"

        mpris.handle_method_call(MPRIS_PLAYER_IFACE, "PlayPause")
        assert player.state == PlaybackState.PLAYING

        # Seek by +15s (15_000_000 us)
        playbin.position_ns = 30 * Gst.SECOND
        playbin.duration_ns = 180 * Gst.SECOND
        mpris.handle_method_call(MPRIS_PLAYER_IFACE, "Seek", GLib.Variant("(x)", (15_000_000,)))
        assert playbin.seek_calls[-1] == 45 * Gst.SECOND

        # SetPosition with matching track_id succeeds; mismatched track_id is ignored
        mpris.handle_method_call(
            MPRIS_PLAYER_IFACE,
            "SetPosition",
            GLib.Variant("(ox)", (mpris_track_id("wrong-id"), 90_000_000)),
        )
        assert playbin.seek_calls[-1] == 45 * Gst.SECOND

        mpris.handle_method_call(
            MPRIS_PLAYER_IFACE,
            "SetPosition",
            GLib.Variant("(ox)", (mpris_track_id("mpris-1"), 90_000_000)),
        )
        assert playbin.seek_calls[-1] == 90 * Gst.SECOND

        # Next advances to t2
        mpris.handle_method_call(MPRIS_PLAYER_IFACE, "Next")
        _wait_until(
            lambda: player.current_track is not None
            and player.current_track.video_id == "mpris-2"
            and playbin.get_property("uri") == "https://stream.example.com/mpris-2.opus"
            and player.state == PlaybackState.PLAYING
        )

        # LoopStatus / Shuffle / Volume property updates
        assert mpris.set_property(MPRIS_PLAYER_IFACE, "LoopStatus", GLib.Variant("s", "Playlist"))
        assert player.queue.repeat_mode == RepeatMode.ALL
        assert mpris.get_property(MPRIS_PLAYER_IFACE, "LoopStatus").unpack() == "Playlist"

        assert mpris.set_property(MPRIS_PLAYER_IFACE, "Shuffle", GLib.Variant("b", True))
        assert player.queue.shuffle is True

        assert mpris.set_property(MPRIS_PLAYER_IFACE, "Volume", GLib.Variant("d", 0.55))
        assert abs(player.volume - 0.55) < 1e-6

        # Root Raise & Quit
        mpris.handle_method_call(MPRIS_ROOT_IFACE, "Raise")
        assert app.get_active_window.called
        mpris.handle_method_call(MPRIS_ROOT_IFACE, "Quit")
        app.quit.assert_called_once()
    finally:
        mpris.shutdown()
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_non_gapless_eos_fallback_and_live_settings_and_shutdown(tmp_path: Path) -> None:
    t1 = _make_track("e1", duration=120)
    t2 = _make_track("e2", duration=150)
    settings = FakeSettings({"gapless-playback": False, "sync-ytm-history": True})
    ytm = MagicMock()
    ytm.report_playback.side_effect = AuthExpiredError("expired")

    player, playbin, storage, pool = _make_player(
        tmp_path, ytm_client=ytm, settings=settings
    )
    try:
        auth_expired_events: list[bool] = []
        player.connect("auth-expired", lambda _p: auth_expired_events.append(True))

        player.play_queue([t1, t2], start_index=0)
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/e1.opus"
            and player.state == PlaybackState.PLAYING
        )
        _wait_until(lambda: len(auth_expired_events) == 1)

        # With gapless-playback=False, about-to-finish does not switch URI
        playbin.emit_signal("about-to-finish")
        assert playbin.get_property("uri") == "https://stream.example.com/e1.opus"

        # EOS advances to t2
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.EOS))
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/e2.opus"
            and player.state == PlaybackState.PLAYING
        )
        assert player.current_track.video_id == "e2"

        # Previous moves back to t1
        player.previous()
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/e1.opus"
            and player.state == PlaybackState.PLAYING
        )
        assert player.current_track.video_id == "e1"

        # EOS on last track stops playback
        player.next()
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/e2.opus"
            and player.state == PlaybackState.PLAYING
        )
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.EOS))
        assert player.state == PlaybackState.STOPPED

        # Shutdown persists queue & volume to Storage
        player.set_volume(0.42)
        player.shutdown()
        saved = storage.load_playback_state()
        assert saved is not None
        assert abs(saved["volume"] - 0.42) < 1e-6
        assert [item["video_id"] for item in saved["queue"]["tracks"]] == ["e1", "e2"]
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_seek_retries_accurate_and_defers_pending_seek_until_async_done(tmp_path: Path) -> None:
    player, playbin, storage, pool = _make_player(tmp_path)
    try:
        t = _make_track("seek_vid", duration=180)
        player.play_track(t)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        # 1. KEY_UNIT fails, ACCURATE succeeds
        flags_seen: list[Any] = []

        def _seek_accurate_only(fmt: Any, flags: Any, pos_ns: int) -> bool:
            flags_seen.append(flags)
            if flags & Gst.SeekFlags.KEY_UNIT:
                return False
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_accurate_only  # type: ignore[method-assign]
        assert player.seek(42.0) is True
        assert len(flags_seen) == 2
        assert bool(flags_seen[0] & Gst.SeekFlags.KEY_UNIT)
        assert bool(flags_seen[1] & Gst.SeekFlags.ACCURATE)
        assert playbin.position_ns == 42 * Gst.SECOND

        # 2. Both fail (still prerolling) -> deferred to _pending_seek_sec and applied on ASYNC_DONE
        playbin.seek_simple = lambda fmt, flags, pos_ns: False  # type: ignore[method-assign]
        assert player.seek(75.0) is False
        assert player._pending_seek_sec == 75.0

        applied: list[int] = []

        def _seek_now(fmt: Any, flags: Any, pos_ns: int) -> bool:
            applied.append(pos_ns)
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_now  # type: ignore[method-assign]
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.ASYNC_DONE))
        assert applied == [75 * Gst.SECOND]
        assert player._pending_seek_sec is None
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_real_playbin3_instantiation_and_mpris_signals(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "data", tmp_path / "cache")
    pool = _sync_worker_pool()
    resolver = MagicMock()
    player = AudioPlayer(
        queue=QueueManager(),
        resolver=resolver,
        storage=storage,
        worker_pool=pool,
    )
    app = MagicMock()
    art_file = tmp_path / "fetched.jpg"
    art_file.write_bytes(b"jpg-data")

    fetch_callbacks: list[Any] = []
    artwork_cache = MagicMock()
    artwork_cache.get_cached_path.return_value = None
    artwork_cache.fetch.side_effect = lambda _url, cb: fetch_callbacks.append(cb)

    mpris = MprisService(player=player, app=app, artwork_cache=artwork_cache)
    fake_conn = MagicMock()
    mpris._connection = fake_conn
    try:
        t = _make_track("sig-1", duration=100)
        player._queue.set_queue([t], start_index=0)
        with player._lock:
            player._active_track = t
        player.emit("track-changed", t)
        assert fake_conn.emit_signal.called

        # Trigger async artwork ready callback -> emits PropertiesChanged with mpris:artUrl
        assert len(fetch_callbacks) == 1
        fake_conn.emit_signal.reset_mock()
        fetch_callbacks[0](art_file)
        assert fake_conn.emit_signal.called
        _, _, iface, sig_name, variant = fake_conn.emit_signal.call_args[0]
        assert iface == "org.freedesktop.DBus.Properties"
        assert sig_name == "PropertiesChanged"
        _, changed, _ = variant.unpack()
        assert changed["Metadata"]["mpris:artUrl"] == art_file.resolve().as_uri()

        # Seeked signal emitted via seek listener
        fake_conn.emit_signal.reset_mock()
        mpris._on_player_seeked(12.5)
        _, _, s_iface, s_name, s_var = fake_conn.emit_signal.call_args[0]
        assert s_iface == MPRIS_PLAYER_IFACE
        assert s_name == "Seeked"
        assert s_var.unpack() == (12_500_000,)
    finally:
        mpris.shutdown()
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_stop_and_error_clear_current_stream_so_play_recovers(tmp_path: Path) -> None:
    resolver = MagicMock()
    resolver.resolve.side_effect = [
        ResolvedStream(
            video_id="rec_vid",
            uri="https://stream.example.com/v1.opus",
            is_local=False,
            codec="opus",
            bitrate=160,
        ),
        ResolvedStream(
            video_id="rec_vid",
            uri="https://stream.example.com/v2.opus",
            is_local=False,
            codec="opus",
            bitrate=160,
        ),
        ResolvedStream(
            video_id="rec_vid",
            uri="https://stream.example.com/v3.opus",
            is_local=False,
            codec="opus",
            bitrate=160,
        ),
        ResolvedStream(
            video_id="rec_vid",
            uri="https://stream.example.com/v4.opus",
            is_local=False,
            codec="opus",
            bitrate=160,
        ),
        ResolvedStream(
            video_id="rec_vid",
            uri="https://stream.example.com/v5.opus",
            is_local=False,
            codec="opus",
            bitrate=160,
        ),
    ]

    player, playbin, storage, pool = _make_player(tmp_path, resolver=resolver)
    try:
        errors: list[str] = []
        player.connect("error-occurred", lambda _p, msg: errors.append(msg))

        t = _make_track("rec_vid", duration=200)
        player.play_track(t)
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/v1.opus"
            and player.state == PlaybackState.PLAYING
        )

        # stop() clears _current_stream so play() re-resolves instead of reusing v1
        player.stop()
        with player._lock:
            assert player._current_stream is None
        player.play()
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/v2.opus"
            and player.state == PlaybackState.PLAYING
        )
        assert resolver.resolve.call_count == 2

        # Exhaust 403 retry budget (v2 -> 403 -> retry v3 -> 403 -> error-occurred)
        playbin.bus.emit_message(
            FakeMessage(Gst.MessageType.ERROR, error=("HTTP 403 Forbidden", "status 403"))
        )
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/v3.opus"
            and player.state == PlaybackState.PLAYING
        )
        playbin.bus.emit_message(
            FakeMessage(Gst.MessageType.ERROR, error=("HTTP 403 Forbidden", "status 403"))
        )
        _wait_until(lambda: len(errors) == 1)

        with player._lock:
            assert player._current_stream is None
            assert player._retry_attempted is False

        # play() after terminal error resolves fresh URI (v4) and restores 1-retry budget
        player.play()
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/v4.opus"
            and player.state == PlaybackState.PLAYING
        )
        playbin.bus.emit_message(
            FakeMessage(Gst.MessageType.ERROR, error=("HTTP 403 Forbidden", "status 403"))
        )
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/v5.opus"
            and player.state == PlaybackState.PLAYING
        )
        assert resolver.resolve.call_count == 5
        assert len(errors) == 1
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_seek_retries_accurate_and_defers_pending_seek_until_async_done(tmp_path: Path) -> None:
    player, playbin, storage, pool = _make_player(tmp_path)
    try:
        t = _make_track("seek_vid", duration=180)
        player.play_track(t)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        # 1. KEY_UNIT fails, ACCURATE succeeds
        flags_seen: list[Any] = []

        def _seek_accurate_only(fmt: Any, flags: Any, pos_ns: int) -> bool:
            flags_seen.append(flags)
            if flags & Gst.SeekFlags.KEY_UNIT:
                return False
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_accurate_only  # type: ignore[method-assign]
        assert player.seek(42.0) is True
        assert len(flags_seen) == 2
        assert bool(flags_seen[0] & Gst.SeekFlags.KEY_UNIT)
        assert bool(flags_seen[1] & Gst.SeekFlags.ACCURATE)
        assert playbin.position_ns == 42 * Gst.SECOND

        # 2. Both fail (still prerolling) -> deferred to _pending_seek_sec and applied on ASYNC_DONE
        playbin.seek_simple = lambda fmt, flags, pos_ns: False  # type: ignore[method-assign]
        assert player.seek(75.0) is False
        assert player._pending_seek_sec == 75.0

        applied: list[int] = []

        def _seek_now(fmt: Any, flags: Any, pos_ns: int) -> bool:
            applied.append(pos_ns)
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_now  # type: ignore[method-assign]
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.ASYNC_DONE))
        assert applied == [75 * Gst.SECOND]
        assert player._pending_seek_sec is None
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_mpris_set_property_delegates_to_locked_player_methods(tmp_path: Path) -> None:
    t1 = _make_track("m1")
    t2 = _make_track("m2")
    app = MagicMock()
    player, playbin, storage, pool = _make_player(tmp_path)
    mpris = MprisService(player=player, app=app)
    try:
        player.play_queue([t1, t2], start_index=0)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        repeat_calls: list[RepeatMode] = []
        shuffle_calls: list[bool] = []
        orig_repeat = player.set_repeat_mode
        orig_shuffle = player.set_shuffle

        def _spy_repeat(mode: RepeatMode) -> None:
            repeat_calls.append(mode)
            orig_repeat(mode)

        def _spy_shuffle(enabled: bool) -> None:
            shuffle_calls.append(enabled)
            orig_shuffle(enabled)

        player.set_repeat_mode = _spy_repeat  # type: ignore[method-assign]
        player.set_shuffle = _spy_shuffle  # type: ignore[method-assign]

        assert mpris.set_property(MPRIS_PLAYER_IFACE, "LoopStatus", GLib.Variant("s", "Track"))
        assert mpris.set_property(MPRIS_PLAYER_IFACE, "Shuffle", GLib.Variant("b", True))

        assert repeat_calls == [RepeatMode.ONE]
        assert shuffle_calls == [True]
        assert player.queue.repeat_mode == RepeatMode.ONE
        assert player.queue.shuffle is True
    finally:
        mpris.shutdown()
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_next_track_resets_playbin_ready_and_ignores_preroll_paused(tmp_path: Path) -> None:
    """Advancing tracks resets playbin3 to READY before URI change and ignores PAUSED with pending PLAYING."""
    t1 = _make_track("trk1")
    t2 = _make_track("trk2")
    player, playbin, storage, pool = _make_player(tmp_path)
    try:
        player.play_queue([t1, t2], start_index=0)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        # Simulate GStreamer async preroll READY -> PAUSED while pending PLAYING.
        playbin.bus.emit_message(
            FakeMessage(
                Gst.MessageType.STATE_CHANGED,
                src=playbin,
                state_changed=(Gst.State.READY, Gst.State.PAUSED, Gst.State.PLAYING),
            )
        )
        assert player.state == PlaybackState.PLAYING

        # Advance to track 2 and verify READY -> PLAYING transition happened cleanly.
        playbin.state_history.clear()
        player.next()
        _wait_until(
            lambda: playbin.get_property("uri") == "https://stream.example.com/trk2.opus"
            and player.state == PlaybackState.PLAYING
        )
        assert Gst.State.READY in playbin.state_history
        assert playbin.state_history[-1] == Gst.State.PLAYING
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()


def test_seek_retries_accurate_and_defers_pending_seek_until_async_done(tmp_path: Path) -> None:
    player, playbin, storage, pool = _make_player(tmp_path)
    try:
        t = _make_track("seek_vid", duration=180)
        player.play_track(t)
        _wait_until(lambda: player.state == PlaybackState.PLAYING)

        # 1. KEY_UNIT fails, ACCURATE succeeds
        flags_seen: list[Any] = []

        def _seek_accurate_only(fmt: Any, flags: Any, pos_ns: int) -> bool:
            flags_seen.append(flags)
            if flags & Gst.SeekFlags.KEY_UNIT:
                return False
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_accurate_only  # type: ignore[method-assign]
        assert player.seek(42.0) is True
        assert len(flags_seen) == 2
        assert bool(flags_seen[0] & Gst.SeekFlags.KEY_UNIT)
        assert bool(flags_seen[1] & Gst.SeekFlags.ACCURATE)
        assert playbin.position_ns == 42 * Gst.SECOND

        # 2. Both fail (still prerolling) -> deferred to _pending_seek_sec and applied on ASYNC_DONE
        playbin.seek_simple = lambda fmt, flags, pos_ns: False  # type: ignore[method-assign]
        assert player.seek(75.0) is False
        assert player._pending_seek_sec == 75.0

        applied: list[int] = []

        def _seek_now(fmt: Any, flags: Any, pos_ns: int) -> bool:
            applied.append(pos_ns)
            playbin.position_ns = pos_ns
            return True

        playbin.seek_simple = _seek_now  # type: ignore[method-assign]
        playbin.bus.emit_message(FakeMessage(Gst.MessageType.ASYNC_DONE))
        assert applied == [75 * Gst.SECOND]
        assert player._pending_seek_sec is None
    finally:
        player.shutdown()
        pool.shutdown()
        storage.close()
