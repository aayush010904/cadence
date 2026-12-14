"""Playback queue manager for Cadence (headless, zero GTK/Adw imports)."""

from __future__ import annotations

import random
from typing import Any

from cadence.core.models import RepeatMode, Track


class QueueManager:
    """Manages active playback queue, shuffle order, repeat mode, and autoplay."""

    def __init__(
        self,
        tracks: list[Track] | None = None,
        current_index: int = -1,
        shuffle: bool = False,
        repeat_mode: RepeatMode = RepeatMode.OFF,
        autoplay: bool = False,
    ) -> None:
        self._tracks: list[Track] = list(tracks) if tracks else []
        self._original_order: list[Track] = list(self._tracks)
        if not self._tracks:
            self._current_index = -1
        elif 0 <= current_index < len(self._tracks):
            self._current_index = int(current_index)
        else:
            self._current_index = 0
        self._shuffle = bool(shuffle)
        self._repeat_mode = RepeatMode(repeat_mode)
        self._autoplay = bool(autoplay)

    @property
    def tracks(self) -> list[Track]:
        """Return a copy of the current playback track order."""
        return list(self._tracks)

    @property
    def current_index(self) -> int:
        """Return active track index, or -1 if queue is empty."""
        return self._current_index

    @property
    def current_track(self) -> Track | None:
        """Return currently selected track, or None if queue is empty."""
        if 0 <= self._current_index < len(self._tracks):
            return self._tracks[self._current_index]
        return None

    @property
    def shuffle(self) -> bool:
        """Return whether shuffle mode is enabled."""
        return self._shuffle

    @shuffle.setter
    def shuffle(self, enabled: bool) -> None:
        self.set_shuffle(enabled)

    @property
    def repeat_mode(self) -> RepeatMode:
        """Return active repeat mode."""
        return self._repeat_mode

    @repeat_mode.setter
    def repeat_mode(self, mode: RepeatMode) -> None:
        self._repeat_mode = RepeatMode(mode)

    @property
    def autoplay(self) -> bool:
        """Return whether autoplay radio continuation is enabled."""
        return self._autoplay

    @autoplay.setter
    def autoplay(self, enabled: bool) -> None:
        self._autoplay = bool(enabled)

    def _find_track_index(self, pool: list[Track], target: Track) -> int:
        for idx, candidate in enumerate(pool):
            if candidate is target:
                return idx
        for idx, candidate in enumerate(pool):
            if candidate.video_id == target.video_id:
                return idx
        return -1

    def _remove_from_original(self, target: Track) -> None:
        idx = self._find_track_index(self._original_order, target)
        if idx >= 0:
            self._original_order.pop(idx)

    def set_queue(self, tracks: list[Track], start_index: int = 0) -> None:
        """Replace queue contents and select `start_index`."""
        self._original_order = list(tracks)
        if not self._original_order:
            self._tracks = []
            self._current_index = -1
            return

        clamped = max(0, min(int(start_index), len(self._original_order) - 1))
        if self._shuffle:
            start_track = self._original_order[clamped]
            remaining = (
                self._original_order[:clamped] + self._original_order[clamped + 1 :]
            )
            random.shuffle(remaining)
            self._tracks = [start_track, *remaining]
            self._current_index = 0
        else:
            self._tracks = list(self._original_order)
            self._current_index = clamped

    def extend_queue(self, tracks: list[Track]) -> None:
        """Append non-duplicate tracks (by video_id) to the end of the queue."""
        seen_ids = {t.video_id for t in self._tracks}
        added: list[Track] = []
        for track in tracks:
            if track.video_id not in seen_ids:
                seen_ids.add(track.video_id)
                added.append(track)

        if not added:
            return

        was_empty = len(self._tracks) == 0
        self._tracks.extend(added)
        self._original_order.extend(added)
        if was_empty:
            self._current_index = 0

    def play_next(self, track: Track) -> None:
        """Insert a track immediately after the current track."""
        if not self._tracks or self._current_index < 0:
            self._tracks = [track]
            self._original_order = [track]
            self._current_index = 0
            return

        cur = self.current_track
        self._tracks.insert(self._current_index + 1, track)
        if cur is not None:
            orig_idx = self._find_track_index(self._original_order, cur)
            if orig_idx >= 0:
                self._original_order.insert(orig_idx + 1, track)
            else:
                self._original_order.append(track)
        else:
            self._original_order.append(track)

    def add_to_queue(self, track: Track) -> None:
        """Append a track to the end of the queue."""
        was_empty = len(self._tracks) == 0
        self._tracks.append(track)
        self._original_order.append(track)
        if was_empty:
            self._current_index = 0

    def remove_at(self, index: int) -> None:
        """Remove the track at `index` while preserving the active track index."""
        if not (0 <= index < len(self._tracks)):
            return

        removed = self._tracks.pop(index)
        self._remove_from_original(removed)

        if not self._tracks:
            self._current_index = -1
        elif index < self._current_index:
            self._current_index -= 1
        elif index == self._current_index:
            self._current_index = min(self._current_index, len(self._tracks) - 1)

    def move(self, from_idx: int, to_idx: int) -> None:
        """Move track from `from_idx` to `to_idx`, keeping `current_index` accurate."""
        n = len(self._tracks)
        if not (0 <= from_idx < n and 0 <= to_idx < n) or from_idx == to_idx:
            return

        track = self._tracks.pop(from_idx)
        self._tracks.insert(to_idx, track)
        if not self._shuffle:
            self._original_order = list(self._tracks)

        if self._current_index == from_idx:
            self._current_index = to_idx
        elif from_idx < self._current_index <= to_idx:
            self._current_index -= 1
        elif to_idx <= self._current_index < from_idx:
            self._current_index += 1

    def jump_to(self, index: int) -> Track | None:
        """Jump directly to `index` and return the new current track, or None."""
        if not (0 <= index < len(self._tracks)):
            return None
        self._current_index = int(index)
        return self.current_track

    def peek_next(self) -> Track | None:
        """Preview the next automatic track according to repeat mode."""
        if not self._tracks or self._current_index < 0:
            return None
        if self._repeat_mode == RepeatMode.ONE:
            return self.current_track
        if self._current_index + 1 < len(self._tracks):
            return self._tracks[self._current_index + 1]
        if self._repeat_mode == RepeatMode.ALL:
            return self._tracks[0]
        return None

    def next_track(self, manual: bool = False) -> Track | None:
        """Advance to the next track according to repeat mode and manual flag."""
        if not self._tracks or self._current_index < 0:
            return None
        if self._repeat_mode == RepeatMode.ONE and not manual:
            return self.current_track
        if self._current_index + 1 < len(self._tracks):
            self._current_index += 1
            return self.current_track
        if self._repeat_mode == RepeatMode.ALL:
            self._current_index = 0
            return self.current_track
        return None

    def prev_track(self) -> Track | None:
        """Move to the previous track (wrapping to tail under RepeatMode.ALL)."""
        if not self._tracks or self._current_index < 0:
            return None
        if self._current_index > 0:
            self._current_index -= 1
            return self.current_track
        if self._repeat_mode == RepeatMode.ALL:
            self._current_index = len(self._tracks) - 1
            return self.current_track
        return None

    def set_shuffle(self, enabled: bool) -> None:
        """Enable or disable shuffle while preserving un-shuffled order."""
        target = bool(enabled)
        if target == self._shuffle:
            return

        self._shuffle = target
        if not self._tracks:
            return

        cur = self.current_track
        if target:
            self._original_order = list(self._tracks)
            if cur is not None:
                others = [
                    t for idx, t in enumerate(self._tracks) if idx != self._current_index
                ]
                random.shuffle(others)
                self._tracks = [cur, *others]
                self._current_index = 0
            else:
                random.shuffle(self._tracks)
        else:
            self._tracks = list(self._original_order)
            if cur is not None:
                idx = self._find_track_index(self._tracks, cur)
                self._current_index = idx if idx >= 0 else 0
            else:
                self._current_index = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize queue state to a JSON-compatible dictionary."""
        return {
            "tracks": [t.to_dict() for t in self._tracks],
            "original_order": [t.to_dict() for t in self._original_order],
            "current_index": self._current_index,
            "shuffle": self._shuffle,
            "repeat_mode": self._repeat_mode.value,
            "autoplay": self._autoplay,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QueueManager:
        """Restore a QueueManager from a serialized dictionary."""
        tracks = [Track.from_dict(item) for item in (data.get("tracks") or [])]
        raw_original = data.get("original_order")
        if raw_original is not None:
            original_order = [Track.from_dict(item) for item in raw_original]
        else:
            original_order = list(tracks)

        raw_repeat = data.get("repeat_mode", RepeatMode.OFF.value)
        try:
            repeat_mode = RepeatMode(raw_repeat)
        except ValueError:
            repeat_mode = RepeatMode.OFF

        raw_idx = int(data.get("current_index", -1))
        if not tracks:
            current_index = -1
        elif 0 <= raw_idx < len(tracks):
            current_index = raw_idx
        else:
            current_index = 0

        manager = cls(
            tracks=tracks,
            current_index=current_index,
            shuffle=bool(data.get("shuffle", False)),
            repeat_mode=repeat_mode,
            autoplay=bool(data.get("autoplay", False)),
        )
        manager._original_order = original_order
        return manager
