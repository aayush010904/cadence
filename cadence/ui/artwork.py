"""Thread-safe, permission-hardened album artwork disk cache."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("GObject", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, GObject

from cadence.core.storage import ensure_secure_dir, ensure_secure_file
from cadence.core.workers import WorkerPool

logger = logging.getLogger(__name__)


_YTIMG_SD_RE = re.compile(r"^(https?://i\.ytimg\.com/vi/[^/]+/)sddefault(\.jpg.*)$", re.IGNORECASE)
_GOOGLE_HI_RE = re.compile(r"=w\d+-h\d+-l90-rj$")


def _fallback_url_for(url: str) -> str | None:
    if _YTIMG_SD_RE.match(url):
        return _YTIMG_SD_RE.sub(r"\1hqdefault\2", url)
    if _GOOGLE_HI_RE.search(url):
        return _GOOGLE_HI_RE.sub("=w544-h544-l90-rj", url)
    return None


def _pixbuf_to_texture(pixbuf: GdkPixbuf.Pixbuf) -> Gdk.Texture:
    """Convert a GdkPixbuf to a Gdk.MemoryTexture without deprecated APIs."""
    w = pixbuf.get_width()
    h = pixbuf.get_height()
    rowstride = pixbuf.get_rowstride()
    has_alpha = pixbuf.get_has_alpha()
    fmt = Gdk.MemoryFormat.R8G8B8A8 if has_alpha else Gdk.MemoryFormat.R8G8B8
    raw_bytes = GLib.Bytes.new(pixbuf.get_pixels())
    return Gdk.MemoryTexture.new(w, h, fmt, raw_bytes, rowstride)


class CrispArtPaintable(GObject.Object, Gdk.Paintable):
    """HiDPI Gdk.Paintable wrapping a high-res texture with exact logical layout dimensions."""

    def __init__(
        self,
        texture: Gdk.Texture,
        logical_width: int,
        logical_height: int,
    ) -> None:
        super().__init__()
        self._texture = texture
        self._logical_width = max(1, int(logical_width))
        self._logical_height = max(1, int(logical_height))

    def do_snapshot(self, snapshot: Gdk.Snapshot, width: float, height: float) -> None:
        if width <= 0.0 or height <= 0.0:
            return
        self._texture.snapshot(snapshot, width, height)

    def do_get_intrinsic_width(self) -> int:
        return self._logical_width

    def do_get_intrinsic_height(self) -> int:
        return self._logical_height

    def do_get_intrinsic_aspect_ratio(self) -> float:
        return float(self._logical_width) / float(self._logical_height)

    def do_get_flags(self) -> Gdk.PaintableFlags:
        return (
            Gdk.PaintableFlags.STATIC_CONTENTS
            | Gdk.PaintableFlags.STATIC_SIZE
        )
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
            status = getattr(response, "status_code", 200)
            if isinstance(status, int) and status >= 400:
                fb = _fallback_url_for(url)
                if fb and fb != url:
                    response = self._http_get(fb, timeout=15)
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
    def load_scaled_texture(
        path: Path, size: int, *, scale_factor: int = 1
    ) -> Gdk.Texture | None:
        """Load a center-cropped square Gdk.Texture with crisp high-quality scaling."""
        factor = max(1, int(scale_factor))
        target = max(16, int(size) * factor)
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
            # Only downscale or scale to requested logical/HiDPI target (avoid muddy upscaling)
            final_side = min(side, target) if factor > 1 and side < target else target
            if side != final_side:
                scaled = pixbuf.scale_simple(
                    final_side, final_side, GdkPixbuf.InterpType.HYPER
                )
                if scaled is not None:
                    pixbuf = scaled
            return _pixbuf_to_texture(pixbuf)
        except Exception as exc:
            logger.debug("Failed to load scaled artwork from %s: %s", path, exc)
            return None

    @staticmethod
    def load_crisp_paintable(
        path: Path,
        logical_size: int,
        *,
        scale_factor: int = 2,
    ) -> Gdk.Paintable | None:
        """Load a high-res center-cropped square paintable whose logical layout size is strictly logical_size."""
        logical = max(16, int(logical_size))
        tex = ArtworkCache.load_scaled_texture(path, logical, scale_factor=scale_factor)
        if tex is None:
            return None
        return CrispArtPaintable(tex, logical, logical)

    @staticmethod
    def load_aspect_paintable(
        path: Path,
        *,
        max_pixel_size: int = 800,
        logical_size: int = 220,
    ) -> tuple[Gdk.Paintable, float] | None:
        """Load an uncropped, aspect-preserving high-res paintable and return (paintable, aspect_ratio)."""
        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(path))
            if pixbuf is None:
                return None
            w = pixbuf.get_width()
            h = pixbuf.get_height()
            if w <= 0 or h <= 0:
                return None
            aspect = float(w) / float(h)
            if w > max_pixel_size or h > max_pixel_size:
                ratio = min(max_pixel_size / float(w), max_pixel_size / float(h))
                nw = max(16, int(round(w * ratio)))
                nh = max(16, int(round(h * ratio)))
                scaled = pixbuf.scale_simple(nw, nh, GdkPixbuf.InterpType.HYPER)
                if scaled is not None:
                    pixbuf = scaled
            tex = _pixbuf_to_texture(pixbuf)
            if aspect >= 1.0:
                lw = max(16, int(logical_size))
                lh = max(16, int(round(logical_size / aspect)))
            else:
                lh = max(16, int(logical_size))
                lw = max(16, int(round(logical_size * aspect)))
            return (CrispArtPaintable(tex, lw, lh), aspect)
        except Exception as exc:
            logger.debug("Failed to load aspect artwork from %s: %s", path, exc)
            return None

    @staticmethod
    def load_banner_texture(
        path: Path, max_width: int = 1600, max_height: int = 900
    ) -> Gdk.Texture | None:
        """Load a full-resolution aspect-preserving texture for wide artist banners."""
        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(path))
            if pixbuf is None:
                return None
            w = pixbuf.get_width()
            h = pixbuf.get_height()
            if w <= 0 or h <= 0:
                return None
            if w > max_width or h > max_height:
                ratio = min(max_width / float(w), max_height / float(h))
                nw = max(16, int(round(w * ratio)))
                nh = max(16, int(round(h * ratio)))
                scaled = pixbuf.scale_simple(nw, nh, GdkPixbuf.InterpType.HYPER)
                if scaled is not None:
                    pixbuf = scaled
            return _pixbuf_to_texture(pixbuf)
        except Exception as exc:
            logger.debug("Failed to load banner artwork from %s: %s", path, exc)
            return None
