"""yt-dlp audio stream resolution and secure local downloading (zero GTK/Adw)."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
import io
import logging
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any, Callable, Iterator
import uuid

from cadence.core.auth import AuthCredentials, ephemeral_cookie_file
from cadence.core.logging_utils import redact_secrets
from cadence.core.models import AudioQuality, Track
from cadence.core.storage import Storage, ensure_secure_dir, ensure_secure_file

logger = logging.getLogger("cadence.core.stream_resolver")

QUALITY_FORMAT_MAP: dict[AudioQuality, str] = {
    AudioQuality.LOW: "bestaudio[abr<=64][protocol=https]/bestaudio[abr<=64]/worstaudio/bestaudio/best",
    AudioQuality.NORMAL: "bestaudio[abr<=128][protocol=https]/bestaudio[abr<=128]/bestaudio/best",
    AudioQuality.HIGH: "bestaudio[abr<=192][protocol=https]/bestaudio[abr<=192]/bestaudio/best",
    AudioQuality.BEST: "bestaudio[protocol=https]/bestaudio/best",
}

FALLBACK_FORMAT_MAP: dict[AudioQuality, str] = {
    AudioQuality.LOW: "bestaudio[abr<=64][protocol^=m3u8]/bestaudio[protocol^=m3u8]/bestaudio[ext=m4a]/bestaudio/best",
    AudioQuality.NORMAL: "bestaudio[abr<=128][protocol^=m3u8]/bestaudio[protocol^=m3u8]/bestaudio[ext=m4a]/bestaudio/best",
    AudioQuality.HIGH: "bestaudio[abr<=192][protocol^=m3u8]/bestaudio[protocol^=m3u8]/bestaudio[ext=m4a]/bestaudio/best",
    AudioQuality.BEST: "bestaudio[protocol^=m3u8]/bestaudio[ext=m4a]/bestaudio/best",
}

_AUTH_RECOVERABLE_MARKERS = (
    "requested format",
    "no playable audio",
    "only images",
    "signature",
    "n challenge",
    "needs to be reloaded",
    "forbidden",
    "403",
    "sabr",
)


def _detect_js_runtimes() -> dict[str, dict[str, str]]:
    """Return available JS runtimes for yt-dlp challenge solving."""
    runtimes: dict[str, dict[str, str]] = {}
    for name in ("deno", "node"):
        path = shutil.which(name)
        if path:
            runtimes[name] = {"path": path}
    return runtimes


def _is_recoverable_auth_extract_error(exc: Exception) -> bool:
    """Return True when authenticated yt-dlp extraction failed due to client/format/challenge issues."""
    if exc.__class__.__name__ in {"DownloadError", "ExtractorError"}:
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _AUTH_RECOVERABLE_MARKERS)


@dataclass(slots=True)
class _InFlightResolve:
    """Coalesces concurrent stream resolutions for the same (video_id, quality)."""

    event: threading.Event = field(default_factory=threading.Event)
    result: ResolvedStream | None = None
    error: Exception | None = None


@dataclass(slots=True)
class ResolvedStream:
    """Resolved local or remote audio stream metadata."""

    video_id: str
    uri: str
    is_local: bool
    codec: str
    bitrate: int
    expires_at: float | None = None
    http_headers: dict[str, str] = field(default_factory=dict)


class _SilentYDLLogger:
    """Silent yt-dlp logger that suppresses stdout/stderr and redacts secrets."""

    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        _ = redact_secrets(str(msg))


def _default_ydl_factory(opts: dict[str, Any]) -> Any:
    import yt_dlp  # type: ignore[import-not-found]

    return yt_dlp.YoutubeDL(opts)


def _validate_video_id(video_id: str) -> str:
    cleaned = video_id.strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or Path(cleaned).name != cleaned
    ):
        raise ValueError(f"Invalid video_id: {video_id!r}")
    return cleaned


def _coerce_headers(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if v is not None}


def _coerce_bitrate(raw_info: dict[str, Any]) -> int:
    value = raw_info.get("abr") or raw_info.get("tbr") or 0
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return 0


def _coerce_codec(raw_info: dict[str, Any], default: str = "unknown") -> str:
    acodec = raw_info.get("acodec")
    if isinstance(acodec, str) and acodec and acodec != "none":
        return acodec
    ext = raw_info.get("ext")
    if isinstance(ext, str) and ext:
        return ext
    return default


def _extract_stream_details(
    video_id: str,
    info: dict[str, Any],
) -> tuple[str, str, int, dict[str, str]]:
    if "entries" in info and isinstance(info["entries"], list):
        entries = [entry for entry in info["entries"] if isinstance(entry, dict)]
        if not entries:
            raise RuntimeError(f"No playable audio stream found for {video_id}")
        info = entries[0]

    selected: dict[str, Any] = info
    url = info.get("url")

    if not url and isinstance(info.get("requested_formats"), list):
        audio_candidates = [
            fmt
            for fmt in info["requested_formats"]
            if isinstance(fmt, dict) and fmt.get("url") and fmt.get("acodec") != "none"
        ]
        if audio_candidates:
            selected = audio_candidates[-1]
            url = selected.get("url")

    if not url and isinstance(info.get("formats"), list):
        audio_candidates = [
            fmt
            for fmt in info["formats"]
            if isinstance(fmt, dict) and fmt.get("url") and fmt.get("acodec") != "none"
        ]
        if audio_candidates:
            selected = audio_candidates[-1]
            url = selected.get("url")

    if not isinstance(url, str) or not url:
        raise RuntimeError(f"No playable audio stream found for {video_id}")

    headers = _coerce_headers(selected.get("http_headers") or info.get("http_headers"))
    codec = _coerce_codec(selected, default=_coerce_codec(info))
    bitrate = _coerce_bitrate(selected) or _coerce_bitrate(info)
    return url, codec, bitrate, headers


def _harden_cache_tree(root: Path) -> None:
    """Ensure yt-dlp cache directory and any files within have 0o700/0o600 permissions."""
    if not root.exists():
        return
    try:
        ensure_secure_dir(root)
        for dirpath, dirnames, filenames in os.walk(root):
            dp = Path(dirpath)
            ensure_secure_dir(dp)
            for dname in dirnames:
                ensure_secure_dir(dp / dname)
            for fname in filenames:
                fp = dp / fname
                if fp.is_file():
                    ensure_secure_file(fp)
    except OSError:
        pass


class StreamResolver:
    """Resolves YouTube Music tracks to local file:// or remote stream URIs and downloads tracks."""

    def __init__(
        self,
        storage: Storage,
        creds_provider: Callable[[], AuthCredentials | None] | None = None,
        cookie_file_provider: Callable[[], Path | None] | None = None,
        ttl_sec: int = 7200,
        ydl_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._storage = storage
        self._creds_provider = creds_provider
        self._cookie_file_provider = cookie_file_provider
        self._ttl_sec = int(ttl_sec)
        self._ydl_factory = ydl_factory or _default_ydl_factory

        self._cache_lock = threading.Lock()
        self._cache: dict[tuple[str, AudioQuality], ResolvedStream] = {}
        self._in_flight: dict[tuple[str, AudioQuality], _InFlightResolve] = {}
        self._prefer_fallback_format: set[str] = set()
        self._auth_extract_cooldown_until: float = 0.0
        self._auth_cooldown_sec: float = 300.0
        self._last_creds_key: str | None = None

        self._download_locks_guard = threading.Lock()
        self._download_locks: dict[str, list[Any]] = {}
        self._recent_download_meta: OrderedDict[str, tuple[str, int]] = OrderedDict()

        self._ydl_pool_lock = threading.Lock()
        self._ydl_pool: dict[tuple[Any, ...], list[Any]] = {}
        self._ydl_pool_creds_key: str | None = None

    @contextmanager
    def _cookie_context(self) -> Iterator[Path | None]:
        creds = self._creds_provider() if self._creds_provider is not None else None
        if creds is not None:
            with ephemeral_cookie_file(creds) as cookie_path:
                yield cookie_path
            return
        if self._cookie_file_provider is not None:
            yield self._cookie_file_provider()
            return
        yield None

    @contextmanager
    def _ydl_session(self, ydl_opts: dict[str, Any]) -> Iterator[Any]:
        ydl = self._ydl_factory(ydl_opts)
        if isinstance(ydl, AbstractContextManager) or (
            hasattr(ydl, "__enter__") and hasattr(ydl, "__exit__")
        ):
            with ydl as active:
                yield active
        else:
            yield ydl

    @contextmanager
    def _video_download_lock(self, video_id: str) -> Iterator[None]:
        with self._download_locks_guard:
            entry = self._download_locks.get(video_id)
            if entry is None:
                lock = threading.Lock()
                self._download_locks[video_id] = [lock, 1]
            else:
                lock = entry[0]
                entry[1] += 1
        try:
            with lock:
                yield
        finally:
            with self._download_locks_guard:
                entry = self._download_locks.get(video_id)
                if entry is not None:
                    entry[1] -= 1
                    if entry[1] <= 0:
                        del self._download_locks[video_id]

    def _yt_dlp_cache_dir(self) -> Path:
        return ensure_secure_dir(self._storage.cache_dir / "yt-dlp")

    def _close_pooled_ydls(self) -> None:
        with self._ydl_pool_lock:
            pooled_lists = list(self._ydl_pool.values())
            self._ydl_pool.clear()
        for items in pooled_lists:
            for ydl in items:
                close_fn = getattr(ydl, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

    def _base_ydl_opts(
        self,
        quality: AudioQuality,
        cookie_path: Path | io.StringIO | None,
        *,
        use_fallback_format: bool = False,
        download: bool = False,
        fast_client: bool = False,
    ) -> dict[str, Any]:
        fmt_map = FALLBACK_FORMAT_MAP if use_fallback_format else QUALITY_FORMAT_MAP
        use_default_factory = self._ydl_factory is _default_ydl_factory
        opts: dict[str, Any] = {
            "format": fmt_map.get(quality, fmt_map[AudioQuality.BEST]),
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "extract_flat": False,
            "cachedir": str(self._yt_dlp_cache_dir()) if use_default_factory else False,
            "socket_timeout": 8,
            "retries": 1,
            "extractor_retries": 1,
            "logger": _SilentYDLLogger(),
        }
        if not download:
            opts["skip_download"] = True
        if not use_fallback_format:
            if fast_client:
                client = "tv_downgraded" if cookie_path is not None else "visionos"
                opts["extractor_args"] = {
                    "youtube": {
                        "skip": ["dash", "hls", "translated_subs", "webpage"],
                        "player_client": [client],
                    }
                }
            else:
                opts["extractor_args"] = {
                    "youtube": {"skip": ["dash", "hls", "translated_subs"]}
                }
        runtimes = _detect_js_runtimes()
        if runtimes:
            opts["js_runtimes"] = runtimes
        if cookie_path is not None:
            opts["cookiefile"] = (
                cookie_path if isinstance(cookie_path, io.StringIO) else str(cookie_path)
            )
        return opts

    def _has_auth_source(self) -> bool:
        creds = self._creds_provider() if self._creds_provider is not None else None
        creds_key = creds.cookie_header if creds is not None else None
        stale_pool = False
        with self._cache_lock:
            if creds_key != self._last_creds_key:
                self._last_creds_key = creds_key
                self._auth_extract_cooldown_until = 0.0
                stale_pool = True
        if stale_pool:
            self._close_pooled_ydls()
        if creds is not None:
            return True
        if self._cookie_file_provider is not None:
            return self._cookie_file_provider() is not None
        return False

    def _extract_pooled_fast(
        self,
        url: str,
        quality: AudioQuality,
        creds: AuthCredentials | None,
        *,
        use_fallback_format: bool,
        fast_client: bool,
    ) -> Any:
        creds_key = creds.cookie_header if creds is not None else ""
        pool_key = (quality.value, use_fallback_format, fast_client, bool(creds), hash(creds_key))
        ydl: Any = None
        with self._ydl_pool_lock:
            if self._ydl_pool_creds_key != creds_key:
                self._ydl_pool_creds_key = creds_key
                stale = list(self._ydl_pool.values())
                self._ydl_pool.clear()
            else:
                stale = []
            bucket = self._ydl_pool.get(pool_key)
            if bucket:
                ydl = bucket.pop()
        for items in stale:
            for old_ydl in items:
                try:
                    old_ydl.close()
                except Exception:
                    pass

        if ydl is None:
            cookie_src: io.StringIO | None = (
                io.StringIO(creds.netscape_cookies) if creds is not None else None
            )
            ydl_opts = self._base_ydl_opts(
                quality,
                cookie_src,
                use_fallback_format=use_fallback_format,
                download=False,
                fast_client=fast_client,
            )
            ydl = self._ydl_factory(ydl_opts)

        reuse = True
        try:
            return ydl.extract_info(url, download=False)
        except Exception:
            reuse = False
            raise
        finally:
            _harden_cache_tree(self._yt_dlp_cache_dir())
            if reuse:
                with self._ydl_pool_lock:
                    bucket = self._ydl_pool.setdefault(pool_key, [])
                    if len(bucket) < 3:
                        bucket.append(ydl)
                        ydl = None
            if ydl is not None:
                close_fn = getattr(ydl, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

    def _extract_single(
        self,
        url: str,
        quality: AudioQuality,
        cookie_path: Path | None,
        *,
        download: bool,
        use_fallback_format: bool,
        extra_opts: dict[str, Any] | None,
        creds: AuthCredentials | None = None,
    ) -> Any:
        use_pooled = (
            self._ydl_factory is _default_ydl_factory
            and not download
            and not extra_opts
            and (cookie_path is None or creds is not None)
        )
        if use_pooled:
            effective_creds = creds if cookie_path is not None else None
            if not use_fallback_format:
                try:
                    return self._extract_pooled_fast(
                        url,
                        quality,
                        effective_creds,
                        use_fallback_format=False,
                        fast_client=True,
                    )
                except Exception as fast_exc:
                    if not _is_recoverable_auth_extract_error(fast_exc):
                        raise
            return self._extract_pooled_fast(
                url,
                quality,
                effective_creds,
                use_fallback_format=use_fallback_format,
                fast_client=False,
            )

        ydl_opts = self._base_ydl_opts(
            quality,
            cookie_path,
            use_fallback_format=use_fallback_format,
            download=download,
        )
        if extra_opts:
            ydl_opts.update(extra_opts)
        try:
            with self._ydl_session(ydl_opts) as ydl:
                return ydl.extract_info(url, download=download)
        finally:
            if self._ydl_factory is _default_ydl_factory:
                _harden_cache_tree(self._yt_dlp_cache_dir())

    def _extract_with_fallback(
        self,
        video_id: str,
        url: str,
        quality: AudioQuality,
        *,
        download: bool = False,
        force_refresh: bool = False,
        use_fallback_format: bool = False,
        extra_opts: dict[str, Any] | None = None,
    ) -> Any:
        has_auth = self._has_auth_source()
        active_creds = (
            self._creds_provider()
            if (has_auth and self._creds_provider is not None)
            else None
        )
        use_in_memory_auth = (
            self._ydl_factory is _default_ydl_factory
            and not download
            and not extra_opts
            and active_creds is not None
        )
        now_mono = time.monotonic()
        with self._cache_lock:
            in_cooldown = has_auth and not force_refresh and now_mono < self._auth_extract_cooldown_until

        if in_cooldown:
            try:
                return self._extract_single(
                    url,
                    quality,
                    None,
                    download=download,
                    use_fallback_format=use_fallback_format,
                    extra_opts=extra_opts,
                )
            except Exception as pub_exc:
                logger.info(
                    "Public yt-dlp extraction failed for %s during cooldown (%s); retrying with cookies",
                    video_id,
                    redact_secrets(str(pub_exc)),
                )
                if use_in_memory_auth:
                    result = self._extract_single(
                        url,
                        quality,
                        Path("__in_memory_cookies__"),
                        download=download,
                        use_fallback_format=use_fallback_format,
                        extra_opts=extra_opts,
                        creds=active_creds,
                    )
                else:
                    with self._cookie_context() as cookie_path:
                        result = self._extract_single(
                            url,
                            quality,
                            cookie_path,
                            download=download,
                            use_fallback_format=use_fallback_format,
                            extra_opts=extra_opts,
                            creds=active_creds,
                        )
                with self._cache_lock:
                    self._auth_extract_cooldown_until = 0.0
                return result

        primary_exc: Exception | None = None
        used_cookies = False
        try:
            if use_in_memory_auth:
                used_cookies = True
                return self._extract_single(
                    url,
                    quality,
                    Path("__in_memory_cookies__"),
                    download=download,
                    use_fallback_format=use_fallback_format,
                    extra_opts=extra_opts,
                    creds=active_creds,
                )
            with self._cookie_context() as cookie_path:
                used_cookies = cookie_path is not None
                return self._extract_single(
                    url,
                    quality,
                    cookie_path,
                    download=download,
                    use_fallback_format=use_fallback_format,
                    extra_opts=extra_opts,
                    creds=active_creds,
                )
        except Exception as exc:
            if not used_cookies or not _is_recoverable_auth_extract_error(exc):
                raise
            primary_exc = exc

        logger.info(
            "Authenticated yt-dlp extraction failed for %s (%s); falling back to public stream",
            video_id,
            redact_secrets(str(primary_exc)),
        )
        try:
            result = self._extract_single(
                url,
                quality,
                None,
                download=download,
                use_fallback_format=use_fallback_format,
                extra_opts=extra_opts,
            )
        except Exception:
            raise primary_exc

        with self._cache_lock:
            self._auth_extract_cooldown_until = time.monotonic() + self._auth_cooldown_sec
        return result

    def get_cached(
        self,
        video_id: str,
        quality: AudioQuality = AudioQuality.BEST,
    ) -> ResolvedStream | None:
        """Fast synchronous (<1ms) lookup for local audio files or non-expired cached remote URIs."""
        try:
            clean_id = _validate_video_id(video_id)
        except ValueError:
            return None

        local_path = self._storage.get_local_audio_path(clean_id)
        if local_path is not None:
            return ResolvedStream(
                video_id=clean_id,
                uri=local_path.resolve().as_uri(),
                is_local=True,
                codec=local_path.suffix.lstrip(".") or "opus",
                bitrate=0,
                expires_at=None,
                http_headers={},
            )

        now = time.time()
        cache_key = (clean_id, quality)
        with self._cache_lock:
            cached = self._cache.get(cache_key)
            if cached is not None and (cached.expires_at is None or now < cached.expires_at):
                return cached
        return None

    def resolve(
        self,
        video_id: str,
        quality: AudioQuality = AudioQuality.BEST,
        force_refresh: bool = False,
    ) -> ResolvedStream:
        """Resolve a video_id to a local file:// URI or a cached/fresh remote stream URI."""
        clean_id = _validate_video_id(video_id)

        local_path = self._storage.get_local_audio_path(clean_id)
        if local_path is not None:
            return ResolvedStream(
                video_id=clean_id,
                uri=local_path.resolve().as_uri(),
                is_local=True,
                codec=local_path.suffix.lstrip(".") or "opus",
                bitrate=0,
                expires_at=None,
                http_headers={},
            )

        now = time.time()
        cache_key = (clean_id, quality)
        in_flight_waiter: _InFlightResolve | None = None
        own_flight: _InFlightResolve | None = None

        with self._cache_lock:
            if not force_refresh:
                cached = self._cache.get(cache_key)
                if cached is not None and (
                    cached.expires_at is None or now < cached.expires_at
                ):
                    return cached
                existing = self._in_flight.get(cache_key)
                if existing is not None:
                    in_flight_waiter = existing
            if in_flight_waiter is None:
                own_flight = _InFlightResolve()
                self._in_flight[cache_key] = own_flight

        if in_flight_waiter is not None:
            in_flight_waiter.event.wait(timeout=15.0)
            if in_flight_waiter.result is not None:
                return in_flight_waiter.result
            if in_flight_waiter.error is not None:
                raise in_flight_waiter.error

        try:
            with self._cache_lock:
                use_fallback_format = clean_id in self._prefer_fallback_format
                self._prefer_fallback_format.discard(clean_id)

            url = f"https://www.youtube.com/watch?v={clean_id}"
            info = self._extract_with_fallback(
                clean_id,
                url,
                quality,
                download=False,
                force_refresh=force_refresh,
                use_fallback_format=use_fallback_format,
            )

            if not isinstance(info, dict):
                raise RuntimeError(f"No playable audio stream found for {clean_id}")

            stream_url, codec, bitrate, headers = _extract_stream_details(clean_id, info)
            resolved = ResolvedStream(
                video_id=clean_id,
                uri=stream_url,
                is_local=False,
                codec=codec,
                bitrate=bitrate,
                expires_at=time.time() + self._ttl_sec,
                http_headers=headers,
            )
            with self._cache_lock:
                self._cache[cache_key] = resolved
            if own_flight is not None:
                own_flight.result = resolved
            return resolved
        except Exception as exc:
            if own_flight is not None:
                own_flight.error = exc
            raise
        finally:
            if own_flight is not None:
                with self._cache_lock:
                    if self._in_flight.get(cache_key) is own_flight:
                        del self._in_flight[cache_key]
                own_flight.event.set()

    def invalidate(self, video_id: str) -> None:
        """Remove cached remote stream entries for video_id and prefer fallback format on next resolve."""
        with self._cache_lock:
            stale_keys = [key for key in self._cache if key[0] == video_id]
            for key in stale_keys:
                del self._cache[key]
            self._prefer_fallback_format.add(video_id)

    def clear_cache(self) -> None:
        """Clear all cached remote streams, pooled YDL sessions, and auth cooldown state."""
        with self._cache_lock:
            self._cache.clear()
            self._prefer_fallback_format.clear()
            self._auth_extract_cooldown_until = 0.0
        self._close_pooled_ydls()

    @staticmethod
    def _locate_downloaded_file(
        downloads_dir: Path,
        tmp_stem: str,
        info: dict[str, Any] | None,
    ) -> Path:
        if isinstance(info, dict):
            requested = info.get("requested_downloads")
            if isinstance(requested, list):
                for item in requested:
                    if isinstance(item, dict) and item.get("filepath"):
                        candidate = Path(str(item["filepath"]))
                        if candidate.is_file():
                            return candidate
            for key in ("filepath", "_filename"):
                raw = info.get(key)
                if raw:
                    candidate = Path(str(raw))
                    if candidate.is_file():
                        return candidate

        matches = [
            p
            for p in downloads_dir.glob(f"{tmp_stem}.*")
            if p.is_file() and p.suffix not in {".part", ".ytdl"}
        ]
        if matches:
            return matches[0]
        raise RuntimeError("yt-dlp completed without producing an audio file")

    def download_track(
        self,
        track: Track,
        quality: AudioQuality = AudioQuality.BEST,
        explicit: bool = True,
        on_progress: Callable[[float], None] | None = None,
    ) -> Path:
        """Download a track atomically with 0o600 permissions and register in Storage."""
        clean_id = _validate_video_id(track.video_id)
        downloads_dir = ensure_secure_dir(self._storage.data_dir / "downloads")

        with self._video_download_lock(clean_id):
            existing = self._storage.get_local_audio_path(clean_id)
            if existing is not None:
                ensure_secure_file(existing)
                if explicit:
                    default_codec = existing.suffix.lstrip(".") or "opus"
                    with self._cache_lock:
                        codec, bitrate = self._recent_download_meta.get(
                            clean_id, (default_codec, 0)
                        )
                    self._storage.save_downloaded_track(
                        track,
                        existing,
                        codec=codec,
                        bitrate=bitrate,
                        explicit=True,
                    )
                if on_progress is not None:
                    on_progress(1.0)
                return existing

            tmp_stem = f".tmp-{clean_id}-{uuid.uuid4().hex}"
            outtmpl = str(downloads_dir / f"{tmp_stem}.%(ext)s")

            def _progress_hook(status_dict: dict[str, Any]) -> None:
                if on_progress is None:
                    return
                status = status_dict.get("status")
                if status == "downloading":
                    total = status_dict.get("total_bytes") or status_dict.get(
                        "total_bytes_estimate"
                    )
                    downloaded = status_dict.get("downloaded_bytes") or 0
                    if total and total > 0:
                        fraction = min(1.0, max(0.0, float(downloaded) / float(total)))
                        on_progress(fraction)
                elif status == "finished":
                    on_progress(1.0)

            url = f"https://www.youtube.com/watch?v={clean_id}"
            try:
                info = self._extract_with_fallback(
                    clean_id,
                    url,
                    quality,
                    download=True,
                    extra_opts={
                        "outtmpl": outtmpl,
                        "progress_hooks": [_progress_hook],
                    },
                )

                info_dict = info if isinstance(info, dict) else {}
                tmp_file = self._locate_downloaded_file(downloads_dir, tmp_stem, info_dict)
                ext = tmp_file.suffix.lstrip(".") or str(info_dict.get("ext") or "opus")
                os.chmod(tmp_file, 0o600)

                final_path = downloads_dir / f"{clean_id}.{ext}"
                os.replace(tmp_file, final_path)
                ensure_secure_file(final_path)

                codec = _coerce_codec(info_dict, default=ext)
                bitrate = _coerce_bitrate(info_dict)
                with self._cache_lock:
                    self._recent_download_meta[clean_id] = (codec, bitrate)
                    self._recent_download_meta.move_to_end(clean_id)
                    while len(self._recent_download_meta) > 256:
                        self._recent_download_meta.popitem(last=False)
                self._storage.save_downloaded_track(
                    track,
                    final_path,
                    codec=codec,
                    bitrate=bitrate,
                    explicit=explicit,
                )
                self.invalidate(clean_id)
                return final_path
            finally:
                for leftover in downloads_dir.glob(f"{tmp_stem}*"):
                    if leftover.is_file():
                        leftover.unlink(missing_ok=True)
