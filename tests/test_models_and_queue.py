"""Unit tests for cadence.core.models and cadence.core.queue."""

from __future__ import annotations

import ast
from pathlib import Path
import random

import pytest

from cadence.core.models import (
    Album,
    Artist,
    AudioQuality,
    LyricLine,
    Lyrics,
    Playlist,
    RepeatMode,
    SearchResults,
    Shelf,
    Track,
)
from cadence.core.queue import QueueManager


def _make_tracks(count: int) -> list[Track]:
    return [
        Track(
            video_id=f"vid_{i}",
            title=f"Song {i}",
            artists=[f"Artist {i}"],
            album="Album X",
            duration_sec=180 + i * 10,
        )
        for i in range(count)
    ]


def test_queue_module_has_zero_gtk_imports() -> None:
    src = Path(__file__).resolve().parents[1] / "cadence" / "core" / "queue.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    forbidden = {"Gtk", "Adw", "Gdk", "Gsk", "Pango", "Graphene"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not any(f in alias.name for f in forbidden)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not any(f in mod for f in forbidden)
            for alias in node.names:
                assert alias.name not in forbidden


def test_models_construction_and_serialization(tmp_path: Path) -> None:
    track = Track(
        video_id="v1",
        title="Track One",
        artists=["Alice", "", "Bob"],
        album="Record",
        album_id="MPREb_1",
        duration_sec=215,
        thumbnail_url="https://example.com/1.jpg",
        is_liked=True,
        set_video_id="sv1",
        is_explicit_download=True,
        local_path=tmp_path / "v1.opus",
    )
    assert track.artist_display == "Alice, Bob"
    assert Track(video_id="v2", title="Solo").artist_display == "Unknown Artist"

    roundtrip = Track.from_dict(track.to_dict())
    assert roundtrip == track

    album = Album(browse_id="MPREb_1", title="Record", tracks=[track], is_saved=True)
    artist = Artist(channel_id="UC1", name="Alice", top_songs=[track], albums=[album])
    playlist = Playlist(playlist_id="PL1", title="Mix", tracks=[track], track_count=1)
    shelf = Shelf(title="Quick Picks", items=[track, album, playlist, artist])
    search = SearchResults(
        songs=[track], albums=[album], artists=[artist], playlists=[playlist]
    )
    assert len(shelf.items) == 4
    assert search.songs[0].video_id == "v1"
    assert AudioQuality.HIGH.value == "high"
    assert Lyrics(synced_lines=[LyricLine(0.5, "Hi")]).is_synced is True
    assert Lyrics(plain_text="Hi").is_synced is False


def test_set_queue_empty_and_start_index_clamping() -> None:
    q = QueueManager()
    assert q.tracks == []
    assert q.current_index == -1
    assert q.current_track is None
    assert q.peek_next() is None
    assert q.next_track() is None
    assert q.prev_track() is None

    tracks = _make_tracks(4)
    q.set_queue(tracks, start_index=99)
    assert q.current_index == 3
    assert q.current_track == tracks[3]

    q.set_queue(tracks, start_index=-5)
    assert q.current_index == 0
    assert q.current_track == tracks[0]

    q.set_queue([])
    assert q.current_index == -1
    assert q.current_track is None


def test_repeat_modes_peek_next_next_and_prev() -> None:
    tracks = _make_tracks(3)
    q = QueueManager()
    q.set_queue(tracks, start_index=0)

    # RepeatMode.OFF
    assert q.repeat_mode == RepeatMode.OFF
    assert q.peek_next() == tracks[1]
    assert q.prev_track() is None
    assert q.current_index == 0

    assert q.next_track() == tracks[1]
    assert q.peek_next() == tracks[2]
    assert q.next_track() == tracks[2]
    assert q.peek_next() is None
    assert q.next_track() is None
    assert q.current_index == 2

    # RepeatMode.ALL
    q.repeat_mode = RepeatMode.ALL
    assert q.peek_next() == tracks[0]
    assert q.next_track() == tracks[0]
    assert q.current_index == 0
    assert q.prev_track() == tracks[2]
    assert q.current_index == 2

    # RepeatMode.ONE
    q.jump_to(1)
    q.repeat_mode = RepeatMode.ONE
    assert q.peek_next() == tracks[1]
    assert q.next_track(manual=False) == tracks[1]
    assert q.current_index == 1
    assert q.next_track(manual=True) == tracks[2]
    assert q.current_index == 2
    assert q.peek_next() == tracks[2]
    assert q.next_track(manual=True) is None


def test_play_next_add_to_queue_extend_remove_move_jump() -> None:
    t0, t1, t2 = _make_tracks(3)
    q = QueueManager()
    q.set_queue([t0, t2], start_index=0)

    # play_next inserts immediately after current_index (0)
    q.play_next(t1)
    assert [t.video_id for t in q.tracks] == ["vid_0", "vid_1", "vid_2"]
    assert q.current_index == 0

    # add_to_queue appends to tail
    t3 = _make_tracks(4)[3]
    q.add_to_queue(t3)
    assert [t.video_id for t in q.tracks] == ["vid_0", "vid_1", "vid_2", "vid_3"]

    # extend_queue deduplicates by video_id (including duplicates within incoming list)
    t4 = Track(video_id="vid_4", title="Song 4")
    q.extend_queue([t1, t4, Track(video_id="vid_4", title="Dup 4")])
    assert [t.video_id for t in q.tracks] == [
        "vid_0",
        "vid_1",
        "vid_2",
        "vid_3",
        "vid_4",
    ]

    # move current track and verify current_index follows
    q.jump_to(1)  # vid_1
    q.move(1, 3)
    assert [t.video_id for t in q.tracks] == [
        "vid_0",
        "vid_2",
        "vid_3",
        "vid_1",
        "vid_4",
    ]
    assert q.current_index == 3
    assert q.current_track is not None and q.current_track.video_id == "vid_1"

    # move track from after current to before current
    q.move(4, 1)
    assert [t.video_id for t in q.tracks] == [
        "vid_0",
        "vid_4",
        "vid_2",
        "vid_3",
        "vid_1",
    ]
    assert q.current_index == 4

    # remove_at before current decrements current_index
    q.remove_at(0)
    assert [t.video_id for t in q.tracks] == ["vid_4", "vid_2", "vid_3", "vid_1"]
    assert q.current_index == 3

    # remove_at current clamps to valid tail
    q.remove_at(3)
    assert [t.video_id for t in q.tracks] == ["vid_4", "vid_2", "vid_3"]
    assert q.current_index == 2

    assert q.jump_to(99) is None
    assert q.jump_to(-1) is None

    # play_next / add_to_queue on empty queue sets index to 0
    q2 = QueueManager()
    q2.play_next(t0)
    assert q2.current_index == 0 and q2.current_track == t0

    q3 = QueueManager()
    q3.add_to_queue(t1)
    assert q3.current_index == 0 and q3.current_track == t1


def test_shuffle_and_unshuffle_preserves_original_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracks = _make_tracks(6)
    q = QueueManager()
    q.set_queue(tracks, start_index=2)
    assert q.current_track == tracks[2]

    # Deterministic shuffle reversal
    monkeypatch.setattr(random, "shuffle", lambda seq: seq.reverse())
    q.set_shuffle(True)
    assert q.shuffle is True
    assert q.current_index == 0
    assert q.current_track == tracks[2]
    assert {t.video_id for t in q.tracks} == {t.video_id for t in tracks}
    assert [t.video_id for t in q.tracks] != [t.video_id for t in tracks]

    # Calling set_shuffle(True) again is a no-op
    snapshot = list(q.tracks)
    q.set_shuffle(True)
    assert q.tracks == snapshot

    # Advance inside shuffled queue, then unshuffle
    q.jump_to(3)
    active = q.current_track
    assert active is not None
    q.set_shuffle(False)
    assert q.shuffle is False
    assert q.tracks == tracks
    assert q.current_track == active
    assert q.current_index == tracks.index(active)


def test_queue_serialization_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    tracks = _make_tracks(4)
    q = QueueManager(autoplay=True, repeat_mode=RepeatMode.ALL)
    q.set_queue(tracks, start_index=1)
    monkeypatch.setattr(random, "shuffle", lambda seq: seq.reverse())
    q.set_shuffle(True)

    data = q.to_dict()
    restored = QueueManager.from_dict(data)
    assert restored.tracks == q.tracks
    assert restored.current_index == q.current_index
    assert restored.shuffle is True
    assert restored.repeat_mode == RepeatMode.ALL
    assert restored.autoplay is True

    # Unshuffling restored queue recovers original order
    restored.set_shuffle(False)
    assert restored.tracks == tracks
    assert restored.current_index == 1
