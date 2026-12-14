"""Thread-safe, permission-hardened album artwork disk cache."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import tempfile
import threading
from typing import Any, Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf

from cadence.core.storage import ensure_secure_dir, ensure_secure_file
from cadence.core.workers import WorkerPool

logger = logging.getLogger(__name__)


def _default_http_get(url: str, timeout: float = 15.0) -> Any:
    import requests

    return requests.get(url, timeout=timeout)


class ArtworkCache:
    """Downloads and caches album artwork to $XDG_CACHE_HOME/cadence/artwork/<sha256>.jpg."""

    def __init__(
        self,
        cache_dir: Path,
        worker_pool: WorkerPool,
        http_get: Callable[..., Any] | None = None,
    ) -> None:
        self.cache_dir = ensure_secure_dir(Path(cache_dir))
        self._worker_pool = worker_pool
        self._http_get = http_get or _default_http_get
        self._lock = threading.Lock()
        self._in_flight: dict[str, list[Callable[[Path], None]]] = {}

    def _target_path_for(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}.jpg"

    def get_cached_path(self, url: str | None) -> Path | None:
        """Return cached artwork Path if already downloaded and non-empty, else None."""
        if not url:
            return None
        candidate = self._target_path_for(url)
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            return None
        return None

    def fetch(self, url: str | None, on_ready: Callable[[Path], None]) -> None:
        """Ensure artwork for `url` is cached locally, then invoke `on_ready(path)`."""
        if not url:
            return

        cached = self.get_cached_path(url)
        if cached is not None:
            on_ready(cached)
            return

        with self._lock:
            existing = self._in_flight.get(url)
            if existing is not None:
                existing.append(on_ready)
                return
            self._in_flight[url] = [on_ready]

        target_path = self._target_path_for(url)

        def _download() -> Path:
            ensure_secure_dir(self.cache_dir)
            response = self._http_get(url, timeout=15)
            if hasattr(response, "raise_for_status"):
                response.raise_for_status()
            payload = response.content if hasattr(response, "content") else bytes(response)
            if not payload:
                raise ValueError(f"Empty artwork response for {url}")

            fd, raw_tmp = tempfile.mkstemp(
                prefix=".artwork-",
                suffix=".tmp",
                dir=self.cache_dir,
            )
            tmp_path = Path(raw_tmp)
            try:
                os.chmod(fd, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                ensure_secure_file(tmp_path)
                os.replace(tmp_path, target_path)
                ensure_secure_file(target_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

            return target_path

        def _on_success(path: Path) -> None:
            with self._lock:
                callbacks = self._in_flight.pop(url, [])
            for cb in callbacks:
                cb(path)

        def _on_error(exc: Exception) -> None:
            with self._lock:
                self._in_flight.pop(url, None)
            logger.debug("Failed to fetch artwork %s: %s", url, exc)

        self._worker_pool.submit(
            _download,
            on_success=_on_success,
            on_error=_on_error,
        )

    @staticmethod
    def load_texture(path: Path) -> Gdk.Texture | None:
        """Load a Gdk.Texture from a cached image file path, or None on error."""
        try:
            return Gdk.Texture.new_from_filename(str(path))
        except Exception as exc:
            logger.debug("Failed to load artwork texture from %s: %s", path, exc)
            return None

    @staticmethod
    def load_scaled_texture(path: Path, size: int) -> Gdk.Texture | None:
        """Load a center-cropped square Gdk.Texture strictly bounded to size x size."""
        target = max(16, int(size))
        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(path))
            if pixbuf is None:
                return None
            w = pixbuf.get_width()
            h = pixbuf.get_height()
            if w <= 0 or h <= 0:
                return None
            side = min(w, h)
            x = (w - side) // 2
            y = (h - side) // 2
            if w != h:
                pixbuf = pixbuf.new_subpixbuf(x, y, side, side)
            if side != target:
                scaled = pixbuf.scale_simple(target, target, GdkPixbuf.InterpType.BILINEAR)
                if scaled is not None:
                    pixbuf = scaled
            return Gdk.Texture.new_for_pixbuf(pixbuf)
        except Exception as exc:
            logger.debug("Failed to load scaled artwork from %s: %s", path, exc)
            return None
