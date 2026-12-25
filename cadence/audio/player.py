"""GStreamer playbin3 audio playback engine for Cadence."""

from __future__ import annotations

import logging
import threading
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, GObject, Gst  # type: ignore[import-not-found]

from cadence.core.logging_utils import redact_secrets
from cadence.core.models import AudioQuality, RepeatMode, Track
from cadence.core.queue import QueueManager
from cadence.core.scrobbler import ListenBrainzScrobbler
from cadence.core.storage import Storage
from cadence.core.stream_resolver import ResolvedStream, StreamResolver
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import AuthExpiredError, YTMClient

if TYPE_CHECKING:
    from gi.repository import Gio  # type: ignore[import-not-found]

logger = logging.getLogger("cadence.audio.player")

_CANCEL_RESOLVE = "player-resolve"
_CANCEL_PREFETCH = "player-prefetch"
_CANCEL_AUTOPLAY = "player-autoplay"
_CANCEL_WARM = "player-warm"
_POSITION_POLL_INTERVAL_MS = 500


class PlaybackState(str, Enum):
    """High-level player state."""

    STOPPED = "stopped"
    PLAYING = "playing"
    PAUSED = "paused"
    BUFFERING = "buffering"


def _is_http_403_error(err: Any, debug: str | None) -> bool:
    parts = [str(err or ""), str(debug or "")]
    message = getattr(err, "message", None)
    if message:
        parts.append(str(message))
    combined = " ".join(parts).lower()
    return any(
        marker in combined
        for marker in (
            "403",
            "410",
            "416",
            "forbidden",
            "expired",
            "gone",
            "connection terminated",
            "server does not accept range",
        )
    )


class AudioPlayer(GObject.Object):
    """Thread-safe GStreamer playbin3 controller with gapless, autoplay, retry, and scrobbling."""

    __gsignals__ = {
        "track-changed": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "track-liked-changed": (GObject.SignalFlags.RUN_FIRST, None, (str, bool)),
        "state-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "position-updated": (GObject.SignalFlags.RUN_FIRST, None, (float, float)),
        "duration-changed": (GObject.SignalFlags.RUN_FIRST, None, (float,)),
        "error-occurred": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "buffering-changed": (GObject.SignalFlags.RUN_FIRST, None, (bool,)),
        "queue-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "auth-expired": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(
        self,
        queue: QueueManager,
        resolver: StreamResolver,
        storage: Storage,
        worker_pool: WorkerPool,
        ytm_client: YTMClient | None = None,
        scrobbler: ListenBrainzScrobbler | None = None,
        settings: Gio.Settings | None = None,
        playbin_factory: Callable[[], Any] | None = None,
    ) -> None:
        super().__init__()
        Gst.init(None)

        self._queue = queue
        self._resolver = resolver
        self._storage = storage
        self._worker_pool = worker_pool
        self._ytm_client = ytm_client
        self._scrobbler = scrobbler
        self._settings = settings

        self._lock = threading.Lock()
        self._state = PlaybackState.STOPPED
        self._active_track: Track | None = None
        self._current_stream: ResolvedStream | None = None
        self._prefetched_stream: ResolvedStream | None = None
        self._pending_gapless_track: Track | None = None
        self._pending_gapless_stream: ResolvedStream | None = None

        self._playback_generation = 0
        self._pending_seek_sec: float | None = None
        self._stream_has_played = False
        self._retry_attempted = False
        self._scrobbled_current_play = False
        self._touched_current_play = False
        self._autoplay_in_flight_id: str | None = None
        self._autoplay_play_on_finish = False

        self._last_position_sec = 0.0
        self._last_duration_sec = 0.0
        self._volume = self._read_initial_volume()
        self._syncing_volume_setting = False
        self._settings_handler_id: int | None = None

        self._position_timer_id: int | None = None
        self._seek_listeners: list[Callable[[float], None]] = []
        self._shutdown = False

        if playbin_factory is not None:
            self._playbin = playbin_factory()
        else:
            self._playbin = Gst.ElementFactory.make("playbin3", "cadence-playbin")
        if self._playbin is None:
            raise RuntimeError("Failed to create GStreamer playbin3 element")

        self._playbin.set_property("volume", self._volume)
        # Tune playbin3 buffer-duration for snappy millisecond-level playback start
        if hasattr(self._playbin, "find_property"):
            try:
                if self._playbin.find_property("buffer-duration") is not None:
                    self._playbin.set_property("buffer-duration", int(2 * Gst.SECOND))
            except Exception:
                pass
        self._playbin.connect("about-to-finish", self._on_about_to_finish)
        self._playbin.connect("source-setup", self._on_source_setup)

        self._bus = self._playbin.get_bus()
        self._bus_handler_id: int | None = None
        if self._bus is not None:
            if hasattr(self._bus, "add_signal_watch"):
                self._bus.add_signal_watch()
            self._bus_handler_id = self._bus.connect("message", self._on_bus_message)

        if self._settings is not None:
            self._settings_handler_id = self._settings.connect(
                "changed::volume", self._on_settings_volume_changed
            )

    # ------------------------------------------------------------------
    # Settings helpers (live-read from Gio.Settings when provided)
    # ------------------------------------------------------------------

    def _read_initial_volume(self) -> float:
        if self._settings is None:
            return 1.0
        try:
            vol = float(self._settings.get_double("volume"))
            return max(0.0, min(1.0, vol))
        except Exception:
            return 1.0

    def _on_settings_volume_changed(self, _settings: Any, _key: str) -> None:
        if self._syncing_volume_setting or self._settings is None:
            return
        vol = max(0.0, min(1.0, float(self._settings.get_double("volume"))))
        self._volume = vol
        self._playbin.set_property("volume", vol)

    def _get_audio_quality(self) -> AudioQuality:
        if self._settings is None:
            return AudioQuality.BEST
        try:
            raw = self._settings.get_string("audio-quality")
            return AudioQuality(raw)
        except Exception:
            return AudioQuality.BEST

    def _get_gapless_enabled(self) -> bool:
        if self._settings is None:
            return True
        try:
            return bool(self._settings.get_boolean("gapless-playback"))
        except Exception:
            return True

    def _get_sync_ytm_history(self) -> bool:
        if self._settings is None:
            return True
        try:
            return bool(self._settings.get_boolean("sync-ytm-history"))
        except Exception:
            return True

    def _get_auto_cache_enabled(self) -> bool:
        if self._settings is None:
            return False
        try:
            return bool(self._settings.get_boolean("auto-cache-enabled"))
        except Exception:
            return False

    def _get_auto_cache_limit_mb(self) -> int:
        if self._settings is None:
            return 1024
        try:
            return max(128, int(self._settings.get_int("auto-cache-limit-mb")))
        except Exception:
            return 1024

    # ------------------------------------------------------------------
    # Main-loop marshaling helper
    # ------------------------------------------------------------------

    def _run_on_main(self, callback: Callable[[], Any]) -> None:
        dispatcher = getattr(self._worker_pool, "_dispatcher", None)
        if dispatcher is not None:
            dispatcher(callback)
            return

        def _once() -> bool:
            callback()
            return False

        GLib.idle_add(_once)

    # ------------------------------------------------------------------
    # Public properties
    # ------------------------------------------------------------------

    @property
    def state(self) -> PlaybackState:
        with self._lock:
            return self._state

    @property
    def queue(self) -> QueueManager:
        return self._queue

    @property
    def current_track(self) -> Track | None:
        with self._lock:
            return self._active_track if self._active_track is not None else self._queue.current_track

    @property
    def volume(self) -> float:
        return self._volume

    @property
    def position(self) -> float:
        ok, pos_ns = self._playbin.query_position(Gst.Format.TIME)
        if ok and pos_ns >= 0:
            self._last_position_sec = float(pos_ns) / float(Gst.SECOND)
        return self._last_position_sec

    @property
    def duration(self) -> float:
        ok, dur_ns = self._playbin.query_duration(Gst.Format.TIME)
        if ok and dur_ns > 0:
            self._last_duration_sec = float(dur_ns) / float(Gst.SECOND)
            return self._last_duration_sec
        track = self.current_track
        if self._last_duration_sec <= 0.0 and track is not None and track.duration_sec > 0:
            return float(track.duration_sec)
        return self._last_duration_sec

    def add_seek_listener(self, callback: Callable[[float], None]) -> None:
        """Register a listener invoked with target seconds whenever a seek occurs."""
        if callback not in self._seek_listeners:
            self._seek_listeners.append(callback)

    def remove_seek_listener(self, callback: Callable[[float], None]) -> None:
        """Unregister a previously registered seek listener."""
        if callback in self._seek_listeners:
            self._seek_listeners.remove(callback)

    # ------------------------------------------------------------------
    # State & timer helpers
    # ------------------------------------------------------------------

    def _set_state(self, new_state: PlaybackState) -> None:
        with self._lock:
            if self._state == new_state:
                return
            self._state = new_state
        self.emit("state-changed", new_state.value)
        if new_state == PlaybackState.PLAYING:
            self._start_position_timer()
        elif new_state in (PlaybackState.BUFFERING, PlaybackState.PAUSED, PlaybackState.STOPPED):
            self._stop_position_timer()

    def _start_position_timer(self) -> None:
        with self._lock:
            if self._shutdown or self._position_timer_id is not None:
                return
            self._position_timer_id = GLib.timeout_add(
                _POSITION_POLL_INTERVAL_MS, self.poll_position
            )

    def _stop_position_timer(self) -> None:
        with self._lock:
            timer_id = self._position_timer_id
            self._position_timer_id = None
        if timer_id is not None:
            GLib.source_remove(timer_id)

    def poll_position(self) -> bool:
        """Query current position/duration, emit position-updated, and evaluate scrobble."""
        with self._lock:
            shutdown = self._shutdown
            state = self._state
            track = self._active_track
            stream_ready = self._stream_has_played
            if shutdown or state == PlaybackState.STOPPED or track is None:
                self._position_timer_id = None
                return False

        if state != PlaybackState.PLAYING or not stream_ready:
            return True

        pos = self.position
        dur = self.duration
        self.emit("position-updated", float(pos), float(dur))

        self._maybe_trigger_scrobble(track, pos)
        self._maybe_touch_played(track)

        return True

    def _maybe_touch_played(self, track: Track) -> None:
        with self._lock:
            if self._touched_current_play:
                return
            self._touched_current_play = True
        self._worker_pool.submit(self._storage.touch_track_played, track.video_id)

    def _maybe_trigger_scrobble(self, track: Track, elapsed_sec: float) -> None:
        if self._scrobbler is None or elapsed_sec <= 0.0:
            return
        with self._lock:
            if self._scrobbled_current_play:
                return
            if not self._scrobbler.should_scrobble(track.duration_sec, elapsed_sec):
                return
            self._scrobbled_current_play = True

        self._worker_pool.submit(
            self._scrobbler.maybe_scrobble,
            track,
            float(elapsed_sec),
        )

    # ------------------------------------------------------------------
    # Public playback controls
    # ------------------------------------------------------------------

    def play_track(self, track: Track, start_pos: float = 0.0) -> None:
        """Replace queue with a single track and begin playback."""
        with self._lock:
            self._queue.set_queue([track], start_index=0)
            autoplay = self._queue.autoplay
        self.emit("queue-changed")
        self._start_resolve_track(track, start_pos=start_pos, is_retry=False)
        if autoplay:
            self._trigger_autoplay(track.video_id, play_first_added=False)

    def play_queue(self, tracks: list[Track], start_index: int = 0) -> None:
        """Replace queue with tracks starting at start_index and begin playback."""
        with self._lock:
            self._queue.set_queue(tracks, start_index=start_index)
            current = self._queue.current_track
        self.emit("queue-changed")
        if current is None:
            self.stop()
            return
        self._start_resolve_track(current, start_pos=0.0, is_retry=False)

    def play(self) -> None:
        """Resume paused playback or start current queue track."""
        with self._lock:
            state = self._state
            current = self._active_track or self._queue.current_track
        if state == PlaybackState.PAUSED:
            self._playbin.set_state(Gst.State.PLAYING)
            self._set_state(PlaybackState.PLAYING)
        elif state == PlaybackState.STOPPED and current is not None:
            self._start_resolve_track(current, start_pos=0.0, is_retry=False)

    def pause(self) -> None:
        """Pause active playback."""
        with self._lock:
            if self._state not in (PlaybackState.PLAYING, PlaybackState.BUFFERING):
                return
        self._playbin.set_state(Gst.State.PAUSED)
        self._set_state(PlaybackState.PAUSED)

    def toggle_play_pause(self) -> None:
        """Toggle between playing and paused."""
        if self.state == PlaybackState.PLAYING:
            self.pause()
        else:
            self.play()

    def stop(self) -> None:
        """Stop playback and reset playbin pipeline to NULL."""
        self._worker_pool.cancel_key_generation(_CANCEL_RESOLVE)
        self._worker_pool.cancel_key_generation(_CANCEL_PREFETCH)
        with self._lock:
            self._playback_generation += 1
            self._current_stream = None
            self._prefetched_stream = None
            self._pending_gapless_track = None
            self._pending_gapless_stream = None
            self._pending_seek_sec = None
            self._retry_attempted = False
            self._last_position_sec = 0.0
        self._stop_position_timer()
        self._playbin.set_state(Gst.State.NULL)
        self._set_state(PlaybackState.STOPPED)
        self.emit("position-updated", 0.0, self.duration)

    def seek(self, seconds: float) -> bool:
        """Seek to position in seconds, retrying with ACCURATE or deferring until preroll."""
        target = max(0.0, float(seconds))
        dur = self.duration
        if dur > 0.0:
            target = min(target, dur)

        seek_ns = int(target * Gst.SECOND)
        ok = bool(
            self._playbin.seek_simple(
                Gst.Format.TIME,
                Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                seek_ns,
            )
        )
        if not ok:
            ok = bool(
                self._playbin.seek_simple(
                    Gst.Format.TIME,
                    Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                    seek_ns,
                )
            )
        if ok:
            with self._lock:
                self._pending_seek_sec = None
                self._last_position_sec = target
            self.emit("position-updated", target, dur)
            for listener in list(self._seek_listeners):
                listener(target)
        else:
            with self._lock:
                self._pending_seek_sec = target
                self._last_position_sec = target
            logger.debug("Deferring seek to %.2fs until pipeline is ready", target)
            self.emit("position-updated", target, dur)
        return ok

    def set_volume(self, volume: float) -> None:
        """Set linear output volume in [0.0, 1.0]."""
        clamped = max(0.0, min(1.0, float(volume)))
        self._volume = clamped
        self._playbin.set_property("volume", clamped)
        if self._settings is not None:
            self._syncing_volume_setting = True
            try:
                self._settings.set_double("volume", clamped)
            finally:
                self._syncing_volume_setting = False

    def set_repeat_mode(self, mode: RepeatMode) -> None:
        """Update queue repeat mode thread-safely and refresh gapless prefetch."""
        target = RepeatMode(mode)
        with self._lock:
            if self._queue.repeat_mode == target:
                return
            self._queue.repeat_mode = target
            is_active = self._state in (PlaybackState.PLAYING, PlaybackState.BUFFERING)
        self.emit("queue-changed")
        if is_active and self._get_gapless_enabled():
            self._prefetch_next()

    def set_shuffle(self, enabled: bool) -> None:
        """Enable or disable queue shuffle thread-safely and refresh gapless prefetch."""
        target = bool(enabled)
        with self._lock:
            if self._queue.shuffle == target:
                return
            self._queue.set_shuffle(target)
            is_active = self._state in (PlaybackState.PLAYING, PlaybackState.BUFFERING)
        self.emit("queue-changed")
        if is_active and self._get_gapless_enabled():
            self._prefetch_next()

    def next(self) -> None:
        """Advance to the next track in the queue (or trigger autoplay at tail)."""
        with self._lock:
            next_t = self._queue.next_track(manual=True)
            autoplay = self._queue.autoplay
            current = self._active_track or self._queue.current_track

        if next_t is not None:
            self._start_resolve_track(next_t, start_pos=0.0, is_retry=False)
            return

        if autoplay and self._ytm_client is not None and current is not None:
            self._trigger_autoplay(current.video_id, play_first_added=True)
            return

        self.stop()

    def notify_track_liked(self, video_id: str, liked: bool) -> None:
        """Synchronize liked state across active track, queue, and all UI listeners."""
        with self._lock:
            if self._active_track is not None and self._active_track.video_id == video_id:
                self._active_track.is_liked = liked
            for t in self._queue.tracks:
                if t.video_id == video_id:
                    t.is_liked = liked
        self.emit("track-liked-changed", video_id, bool(liked))

    def play_index(self, index: int) -> None:
        """Jump directly to `index` in the current queue and start from 0:00."""
        with self._lock:
            target = self._queue.jump_to(index)
        self.emit("queue-changed")
        if target is None:
            return
        self._start_resolve_track(target, start_pos=0.0, is_retry=False)

    def warm_track(self, track: Track) -> None:
        """Pre-resolve a track's stream URL in the background for instant playback."""
        if self._shutdown or not track.video_id:
            return
        with self._lock:
            # Never compete with an actively buffering track that the user just clicked
            if (
                self._state == PlaybackState.BUFFERING
                and self._active_track is not None
                and self._active_track.video_id != track.video_id
            ):
                return
        quality = self._get_audio_quality()
        get_cached = getattr(self._resolver, "get_cached", None)
        if callable(get_cached):
            cached = get_cached(track.video_id, quality=quality)
            if isinstance(cached, ResolvedStream):
                return
        self._worker_pool.cancel_key_generation(_CANCEL_WARM)
        self._worker_pool.submit(
            self._resolver.resolve,
            track.video_id,
            quality=quality,
            force_refresh=False,
            on_error=lambda _exc: None,
            cancel_key=_CANCEL_WARM,
        )

    def previous(self) -> None:
        """Restart current track if past 3s, otherwise move to previous track."""
        if (
            self._state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            and self.current_track is not None
            and self.position > 3.0
        ):
            self.seek(0.0)
            return
        with self._lock:
            prev_t = self._queue.prev_track()
        if prev_t is not None:
            self._start_resolve_track(prev_t, start_pos=0.0, is_retry=False)
        elif self.current_track is not None:
            self.seek(0.0)

    def shutdown(self) -> None:
        """Stop timers, reset GStreamer pipeline, persist playback state, and disconnect signals."""
        self._shutdown = True
        self._stop_position_timer()
        self._worker_pool.cancel_key_generation(_CANCEL_RESOLVE)
        self._worker_pool.cancel_key_generation(_CANCEL_PREFETCH)
        self._worker_pool.cancel_key_generation(_CANCEL_AUTOPLAY)
        self._worker_pool.cancel_key_generation(_CANCEL_WARM)

        if self._settings is not None and self._settings_handler_id is not None:
            self._settings.disconnect(self._settings_handler_id)
            self._settings_handler_id = None

        if self._bus is not None:
            if self._bus_handler_id is not None:
                self._bus.disconnect(self._bus_handler_id)
                self._bus_handler_id = None
            if hasattr(self._bus, "remove_signal_watch"):
                self._bus.remove_signal_watch()

        pos = self._last_position_sec
        try:
            ok, pos_ns = self._playbin.query_position(Gst.Format.TIME)
            if ok and pos_ns >= 0:
                pos = float(pos_ns) / float(Gst.SECOND)
        except Exception:
            pass

        self._playbin.set_state(Gst.State.NULL)
        with self._lock:
            self._state = PlaybackState.STOPPED
            queue_dict = self._queue.to_dict()

        try:
            self._storage.save_playback_state(
                {
                    "queue": queue_dict,
                    "position_sec": float(pos),
                    "volume": float(self._volume),
                }
            )
        except Exception as exc:
            logger.debug("Failed to persist playback state on shutdown: %s", exc)

    # ------------------------------------------------------------------
    # Stream resolution, track start, gapless, autoplay & auto-cache
    # ------------------------------------------------------------------

    def _start_resolve_track(
        self,
        track: Track,
        *,
        start_pos: float = 0.0,
        is_retry: bool = False,
    ) -> None:
        self._worker_pool.cancel_key_generation(_CANCEL_RESOLVE)
        self._worker_pool.cancel_key_generation(_CANCEL_PREFETCH)
        self._worker_pool.cancel_key_generation(_CANCEL_WARM)
        self._stop_position_timer()

        target_pos = float(start_pos) if start_pos > 0.0 else 0.0
        initial_dur = float(track.duration_sec) if track.duration_sec > 0 else 0.0

        with self._lock:
            self._playback_generation += 1
            gen = self._playback_generation
            self._active_track = track
            self._current_stream = None
            self._prefetched_stream = None
            self._pending_gapless_track = None
            self._pending_gapless_stream = None
            self._stream_has_played = False
            self._pending_seek_sec = target_pos if target_pos > 0.0 else None
            self._last_position_sec = target_pos
            self._last_duration_sec = initial_dur
            if not is_retry:
                self._retry_attempted = False
                self._scrobbled_current_play = False
                self._touched_current_play = False

        # Reset pipeline to NULL immediately so previous track audio & position never bleed over
        self._playbin.set_state(Gst.State.NULL)
        self._set_state(PlaybackState.BUFFERING)

        if not is_retry:
            self.emit("track-changed", track)
            if initial_dur > 0.0:
                self.emit("duration-changed", initial_dur)
        self.emit("position-updated", target_pos, initial_dur)

        quality = self._get_audio_quality()

        def _on_resolved(resolved: ResolvedStream) -> None:
            with self._lock:
                if (
                    self._shutdown
                    or gen != self._playback_generation
                    or self._active_track is None
                    or self._active_track.video_id != track.video_id
                ):
                    return
                self._current_stream = resolved
                pending_seek = self._pending_seek_sec

            self._playbin.set_state(Gst.State.READY)
            self._playbin.set_property("uri", resolved.uri)
            self._playbin.set_state(Gst.State.PLAYING)
            with self._lock:
                self._stream_has_played = True
            self._set_state(PlaybackState.PLAYING)

            if pending_seek is not None and pending_seek > 0.0:
                self.seek(pending_seek)
            else:
                with self._lock:
                    self._last_position_sec = 0.0
                self.emit("position-updated", 0.0, self.duration)

            self._on_track_started(
                track,
                resolved,
                is_retry=is_retry,
                emit_track_changed=False,
            )

        def _on_error(exc: Exception) -> None:
            with self._lock:
                if self._shutdown or gen != self._playback_generation:
                    return
            logger.warning(
                "Stream resolution failed for %s: %s",
                track.video_id,
                redact_secrets(str(exc)),
            )
            self._set_state(PlaybackState.STOPPED)
            self.emit("error-occurred", str(exc))

        # Millisecond fast-path: local files and prefetched streams start synchronously
        if not is_retry:
            get_cached = getattr(self._resolver, "get_cached", None)
            if callable(get_cached):
                cached_stream = get_cached(track.video_id, quality=quality)
                if isinstance(cached_stream, ResolvedStream):
                    _on_resolved(cached_stream)
                    return

        self._worker_pool.submit(
            self._resolver.resolve,
            track.video_id,
            quality=quality,
            force_refresh=is_retry,
            on_success=_on_resolved,
            on_error=_on_error,
            cancel_key=_CANCEL_RESOLVE,
        )

    def _on_track_started(
        self,
        track: Track,
        stream: ResolvedStream,
        *,
        is_retry: bool = False,
        emit_track_changed: bool = True,
    ) -> None:
        if not is_retry:
            if emit_track_changed:
                self.emit("track-changed", track)
                if track.duration_sec > 0:
                    self.emit("duration-changed", float(track.duration_sec))

            self._maybe_touch_played(track)

            if self._ytm_client is not None and self._get_sync_ytm_history():
                self._submit_ytm_history(track.video_id)

            if self._scrobbler is not None:
                self._worker_pool.submit(self._scrobbler.notify_playing_now, track)

            if not stream.is_local and self._get_auto_cache_enabled():
                self._trigger_auto_cache(track)

        if self._get_gapless_enabled():
            self._prefetch_next()

        with self._lock:
            at_tail = self._queue.peek_next() is None
            autoplay = self._queue.autoplay
        if autoplay and at_tail and self._ytm_client is not None:
            self._trigger_autoplay(track.video_id, play_first_added=False)

    def _submit_ytm_history(self, video_id: str) -> None:
        ytm = self._ytm_client
        if ytm is None:
            return

        def _on_error(exc: Exception) -> None:
            if isinstance(exc, AuthExpiredError):
                self.emit("auth-expired")
            else:
                logger.debug("YTM history report failed: %s", exc)

        self._worker_pool.submit(ytm.report_playback, video_id, on_error=_on_error)

    def _trigger_auto_cache(self, track: Track) -> None:
        quality = self._get_audio_quality()
        limit_bytes = self._get_auto_cache_limit_mb() * 1024 * 1024

        def _cache_and_evict() -> None:
            self._resolver.download_track(track, quality=quality, explicit=False)
            with self._lock:
                protected: set[str] = set()
                if self._active_track is not None:
                    protected.add(self._active_track.video_id)
                cur = self._queue.current_track
                if cur is not None:
                    protected.add(cur.video_id)
                nxt = self._queue.peek_next()
                if nxt is not None:
                    protected.add(nxt.video_id)
            self._storage.evict_auto_cache(limit_bytes, protected_video_ids=protected)

        self._worker_pool.submit(_cache_and_evict)

    def _prefetch_next(self) -> None:
        with self._lock:
            if not self._get_gapless_enabled():
                self._prefetched_stream = None
                return
            next_track = self._queue.peek_next()
            if next_track is None:
                self._prefetched_stream = None
                return
            if (
                self._prefetched_stream is not None
                and self._prefetched_stream.video_id == next_track.video_id
            ):
                return
            target_id = next_track.video_id
            quality = self._get_audio_quality()

        self._worker_pool.cancel_key_generation(_CANCEL_PREFETCH)

        def _on_prefetched(stream: ResolvedStream) -> None:
            with self._lock:
                if self._shutdown:
                    return
                peeked = self._queue.peek_next()
                if peeked is not None and peeked.video_id == stream.video_id:
                    self._prefetched_stream = stream

        self._worker_pool.submit(
            self._resolver.resolve,
            target_id,
            quality=quality,
            force_refresh=False,
            on_success=_on_prefetched,
            on_error=lambda exc: logger.debug("Gapless prefetch failed: %s", exc),
            cancel_key=_CANCEL_PREFETCH,
        )

        # Warm the track after next as well so rapid skipping is instant
        with self._lock:
            tracks = self._queue.tracks
            cur_idx = self._queue.current_index
            second_id = (
                tracks[cur_idx + 2].video_id
                if 0 <= cur_idx and cur_idx + 2 < len(tracks)
                else None
            )
        if second_id and second_id != target_id:
            self._worker_pool.submit(
                self._resolver.resolve,
                second_id,
                quality=quality,
                force_refresh=False,
                on_error=lambda _exc: None,
                cancel_key=_CANCEL_PREFETCH,
            )

    def _trigger_autoplay(self, seed_video_id: str, *, play_first_added: bool) -> None:
        if self._ytm_client is None:
            return
        with self._lock:
            if not self._queue.autoplay:
                return
            if self._autoplay_in_flight_id == seed_video_id:
                if play_first_added:
                    self._autoplay_play_on_finish = True
                return
            self._autoplay_in_flight_id = seed_video_id
            self._autoplay_play_on_finish = play_first_added

        ytm = self._ytm_client

        def _on_success(tracks: list[Track]) -> None:
            should_play_next = False
            added = False
            with self._lock:
                self._autoplay_in_flight_id = None
                play_on_finish = self._autoplay_play_on_finish
                self._autoplay_play_on_finish = False
                if self._shutdown:
                    return
                if tracks:
                    before = len(self._queue.tracks)
                    self._queue.extend_queue(tracks)
                    added = len(self._queue.tracks) > before
                if play_on_finish and self._queue.peek_next() is not None:
                    next_t = self._queue.next_track(manual=True)
                    should_play_next = next_t is not None
                else:
                    next_t = None

            if added:
                self.emit("queue-changed")
            if should_play_next and next_t is not None:
                self._start_resolve_track(next_t, start_pos=0.0, is_retry=False)
            elif added and self._get_gapless_enabled():
                self._prefetch_next()

        def _on_error(exc: Exception) -> None:
            with self._lock:
                self._autoplay_in_flight_id = None
                self._autoplay_play_on_finish = False
            if isinstance(exc, AuthExpiredError):
                self.emit("auth-expired")
            else:
                logger.debug("Autoplay watch playlist failed: %s", exc)

        self._worker_pool.submit(
            ytm.get_watch_playlist,
            seed_video_id,
            on_success=_on_success,
            on_error=_on_error,
            cancel_key=_CANCEL_AUTOPLAY,
        )

    # ------------------------------------------------------------------
    # GStreamer signal & bus handlers
    # ------------------------------------------------------------------

    def _on_source_setup(self, _playbin: Any, source: Any) -> None:
        if source is None:
            return
        with self._lock:
            stream = self._pending_gapless_stream or self._current_stream
        if stream is None or not stream.http_headers:
            return

        user_agent: str | None = None
        extra_headers: list[tuple[str, str]] = []
        for key, value in stream.http_headers.items():
            if not value:
                continue
            if key.lower() == "user-agent":
                user_agent = value
            else:
                extra_headers.append((key, value))

        has_find_prop = hasattr(source, "find_property")
        if has_find_prop:
            try:
                if source.find_property("keep-alive") is not None:
                    source.set_property("keep-alive", True)
                if source.find_property("timeout") is not None:
                    source.set_property("timeout", 10)
            except Exception:
                pass

            if extra_headers:
                try:
                    if source.find_property("extra-headers") is not None:
                        hdr_struct = Gst.Structure.new_empty("extra-headers")
                        for h_key, h_val in extra_headers:
                            hdr_struct.set_value(h_key, h_val)
                        source.set_property("extra-headers", hdr_struct)
                except Exception as exc:
                    logger.debug("Failed to apply extra-headers on source: %s", exc)

        if not user_agent:
            return

        if has_find_prop:
            try:
                if source.find_property("user-agent") is None:
                    return
            except Exception:
                return
        try:
            source.set_property("user-agent", user_agent)
        except Exception as exc:
            logger.debug("Failed to apply user-agent on source: %s", exc)

    def _on_about_to_finish(self, _playbin: Any) -> None:
        """GStreamer streaming-thread callback for gapless track handover."""
        next_uri: str | None = None
        with self._lock:
            if not self._get_gapless_enabled():
                return
            next_track = self._queue.peek_next()
            if next_track is None or self._prefetched_stream is None:
                return
            if self._prefetched_stream.video_id != next_track.video_id:
                return
            self._pending_gapless_track = next_track
            self._pending_gapless_stream = self._prefetched_stream
            next_uri = self._prefetched_stream.uri

        if next_uri:
            self._playbin.set_property("uri", next_uri)

    def _on_bus_message(self, _bus: Any, message: Any) -> None:
        self.handle_bus_message(message)

    def handle_bus_message(self, message: Any) -> None:
        """Process a Gst.Message from the playbin bus."""
        if self._shutdown or message is None:
            return

        msg_type = message.type

        if msg_type == Gst.MessageType.STREAM_START:
            self._handle_stream_start()
        elif msg_type == Gst.MessageType.EOS:
            self._handle_eos()
        elif msg_type == Gst.MessageType.ERROR:
            self._handle_error(message)
        elif msg_type == Gst.MessageType.BUFFERING:
            percent = int(message.parse_buffering())
            is_buffering = percent < 100
            self.emit("buffering-changed", is_buffering)
            if is_buffering:
                self._set_state(PlaybackState.BUFFERING)
            elif self.state == PlaybackState.BUFFERING:
                self._set_state(PlaybackState.PLAYING)
        elif msg_type == Gst.MessageType.DURATION_CHANGED:
            dur = self.duration
            if dur > 0.0:
                self.emit("duration-changed", float(dur))
        elif msg_type == Gst.MessageType.ASYNC_DONE:
            with self._lock:
                pending_seek = self._pending_seek_sec
            if pending_seek is not None and pending_seek >= 0.0:
                self.seek(pending_seek)
            dur = self.duration
            if dur > 0.0:
                self.emit("duration-changed", float(dur))
        elif msg_type == Gst.MessageType.STATE_CHANGED:
            src = getattr(message, "src", None)
            if src is not None and src is not self._playbin:
                return
            _old, new_state, pending = message.parse_state_changed()
            if new_state in (Gst.State.PAUSED, Gst.State.PLAYING):
                with self._lock:
                    pending_seek = self._pending_seek_sec
                if pending_seek is not None and pending_seek >= 0.0:
                    self.seek(pending_seek)
            if new_state == Gst.State.PLAYING:
                self._set_state(PlaybackState.PLAYING)
            elif (
                new_state == Gst.State.PAUSED
                and pending == Gst.State.VOID_PENDING
                and self.state != PlaybackState.BUFFERING
            ):
                self._set_state(PlaybackState.PAUSED)
            elif (
                new_state == Gst.State.NULL
                and pending == Gst.State.VOID_PENDING
                and self.state != PlaybackState.STOPPED
            ):
                self._set_state(PlaybackState.STOPPED)

    def _handle_stream_start(self) -> None:
        with self._lock:
            gapless_track = self._pending_gapless_track
            gapless_stream = self._pending_gapless_stream
            if gapless_track is None or gapless_stream is None:
                return
            self._pending_gapless_track = None
            self._pending_gapless_stream = None
            self._prefetched_stream = None
            self._current_stream = gapless_stream

            peeked = self._queue.peek_next()
            if peeked is not None and peeked.video_id == gapless_track.video_id:
                advanced = self._queue.next_track(manual=False)
                new_track = advanced if advanced is not None else gapless_track
            else:
                match_idx = next(
                    (
                        idx
                        for idx, item in enumerate(self._queue.tracks)
                        if item.video_id == gapless_track.video_id
                    ),
                    -1,
                )
                if match_idx >= 0:
                    jumped = self._queue.jump_to(match_idx)
                    new_track = jumped if jumped is not None else gapless_track
                else:
                    new_track = gapless_track

            self._active_track = new_track
            self._retry_attempted = False
            self._scrobbled_current_play = False
            self._touched_current_play = False
            self._last_position_sec = 0.0
            self._last_duration_sec = (
                float(new_track.duration_sec) if new_track.duration_sec > 0 else 0.0
            )

        def _finish_gapless(t: Track = new_track, s: ResolvedStream = gapless_stream) -> None:
            self._set_state(PlaybackState.PLAYING)
            self._on_track_started(t, s, is_retry=False)

        self._run_on_main(_finish_gapless)

    def _handle_eos(self) -> None:
        self._playbin.set_state(Gst.State.READY)
        with self._lock:
            self._pending_gapless_track = None
            self._pending_gapless_stream = None
            next_track = self._queue.next_track(manual=False)
            autoplay = self._queue.autoplay
            active = self._active_track

        if next_track is not None:
            self._start_resolve_track(next_track, start_pos=0.0, is_retry=False)
            return

        if autoplay and self._ytm_client is not None and active is not None:
            self._trigger_autoplay(active.video_id, play_first_added=True)
            return

        self.stop()

    def _handle_error(self, message: Any) -> None:
        err, debug = message.parse_error()

        # Read playback position BEFORE resetting playbin3 to NULL,
        # but ONLY if the active stream actually started playing (prevents leaking prior track pos).
        with self._lock:
            has_played = self._stream_has_played
            fallback_pos = self._pending_seek_sec or 0.0
        if has_played:
            ok, pos_ns = self._playbin.query_position(Gst.Format.TIME)
            if ok and pos_ns >= 0:
                saved_pos = float(pos_ns) / float(Gst.SECOND)
            else:
                saved_pos = self._last_position_sec
        else:
            saved_pos = fallback_pos

        self._stop_position_timer()
        self._playbin.set_state(Gst.State.NULL)

        is_403 = _is_http_403_error(err, debug)
        retry_track: Track | None = None
        with self._lock:
            track = self._active_track or self._queue.current_track
            if is_403 and track is not None and not self._retry_attempted:
                self._retry_attempted = True
                retry_track = track

        if retry_track is not None:
            logger.info(
                "Stream URL expired/403 for %s; invalidating and retrying at %.2fs",
                retry_track.video_id,
                saved_pos,
            )
            self._resolver.invalidate(retry_track.video_id)
            self._start_resolve_track(retry_track, start_pos=saved_pos, is_retry=True)
            return

        with self._lock:
            self._current_stream = None
            self._prefetched_stream = None
            self._pending_gapless_track = None
            self._pending_gapless_stream = None
            self._pending_seek_sec = None
            self._retry_attempted = False

        logger.warning(
            "GStreamer playback error for %s: %s (%s)",
            track.video_id if track is not None else "unknown",
            redact_secrets(str(err)),
            redact_secrets(str(debug or "")),
        )
        self._set_state(PlaybackState.STOPPED)
        self.emit("error-occurred", str(err))
