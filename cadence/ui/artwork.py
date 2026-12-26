"""Thread-safe, permission-hardened album artwork disk cache."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable, TypeVar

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


_T = TypeVar("_T")
_TEXTURE_CACHE_MAX = 192
_BLUR_CACHE_MAX = 8


class _BoundedLRU:
    """Thread-safe bounded LRU cache for immutable decoded textures/paintables."""

    def __init__(self, max_entries: int) -> None:
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._data: OrderedDict[Any, Any] = OrderedDict()

    def get(self, key: Any) -> Any | None:
        with self._lock:
            val = self._data.get(key)
            if val is not None:
                self._data.move_to_end(key)
            return val

    def put(self, key: Any, value: Any) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


_TEXTURE_CACHE = _BoundedLRU(_TEXTURE_CACHE_MAX)
_BLUR_CACHE = _BoundedLRU(_BLUR_CACHE_MAX)

try:
    from PIL import Image as _PILImage, ImageFilter as _PILImageFilter  # type: ignore[import-not-found]
except ImportError:
    _PILImage = None
    _PILImageFilter = None

_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION: Any = None


def _get_http_session() -> Any:
    """Return a shared persistent requests.Session with HTTP keep-alive connection pooling."""
    global _HTTP_SESSION
    if _HTTP_SESSION is not None:
        return _HTTP_SESSION
    with _HTTP_SESSION_LOCK:
        if _HTTP_SESSION is None:
            import requests
            from requests.adapters import HTTPAdapter

            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            _HTTP_SESSION = session
    return _HTTP_SESSION


def _file_sig(path: Path) -> tuple[str, int, int] | None:
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _pixbuf_to_texture(pixbuf: GdkPixbuf.Pixbuf) -> Gdk.Texture:
    """Convert a GdkPixbuf to a Gdk.MemoryTexture using zero-copy GLib.Bytes."""
    w = pixbuf.get_width()
    h = pixbuf.get_height()
    rowstride = pixbuf.get_rowstride()
    has_alpha = pixbuf.get_has_alpha()
    fmt = Gdk.MemoryFormat.R8G8B8A8 if has_alpha else Gdk.MemoryFormat.R8G8B8
    raw_bytes = (
        pixbuf.read_pixel_bytes()
        if hasattr(pixbuf, "read_pixel_bytes")
        else GLib.Bytes.new(pixbuf.get_pixels())
    )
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
    return _get_http_session().get(url, timeout=timeout)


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
            if not self.cache_dir.is_dir():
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
    def clear_memory_cache() -> None:
        """Clear in-memory decoded texture and blurred backdrop caches."""
        _TEXTURE_CACHE.clear()
        _BLUR_CACHE.clear()

    @staticmethod
    def load_texture(path: Path) -> Gdk.Texture | None:
        """Load a Gdk.Texture from a cached image file path, or None on error."""
        sig = _file_sig(path)
        if sig is None:
            return None
        cache_key = ("raw", sig)
        cached = _TEXTURE_CACHE.get(cache_key)
        if cached is not None:
            return cached
        try:
            tex = Gdk.Texture.new_from_filename(str(path))
            _TEXTURE_CACHE.put(cache_key, tex)
            return tex
        except Exception as exc:
            logger.debug("Failed to load artwork texture from %s: %s", path, exc)
            return None

    @staticmethod
    def load_scaled_texture(
        path: Path, size: int, *, scale_factor: int = 1
    ) -> Gdk.Texture | None:
        """Load a center-cropped square Gdk.Texture with fast scaled decode and LRU caching."""
        factor = max(1, int(scale_factor))
        target = max(16, int(size) * factor)
        sig = _file_sig(path)
        if sig is None:
            return None
        cache_key = ("sq", sig, target, factor > 1)
        cached = _TEXTURE_CACHE.get(cache_key)
        if cached is not None:
            return cached
        try:
            _fmt, orig_w, orig_h = GdkPixbuf.Pixbuf.get_file_info(str(path))
            pixbuf: GdkPixbuf.Pixbuf | None = None
            if orig_w > 0 and orig_h > 0:
                side = min(orig_w, orig_h)
                final_side = min(side, target) if factor > 1 and side < target else target
                if orig_w == orig_h:
                    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                        str(path), final_side, final_side, False
                    )
                elif final_side < side:
                    ratio = float(final_side) / float(side)
                    dec_w = max(final_side, int(round(orig_w * ratio)))
                    dec_h = max(final_side, int(round(orig_h * ratio)))
                    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                        str(path), dec_w, dec_h, False
                    )
            if pixbuf is None:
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
                    final_side, final_side, GdkPixbuf.InterpType.BILINEAR
                )
                if scaled is not None:
                    pixbuf = scaled
            tex = _pixbuf_to_texture(pixbuf)
            _TEXTURE_CACHE.put(cache_key, tex)
            return tex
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
        sig = _file_sig(path)
        if sig is None:
            return None
        cache_key = ("aspect", sig, int(max_pixel_size))
        cached = _TEXTURE_CACHE.get(cache_key)
        if cached is not None:
            tex, aspect = cached
        else:
            try:
                _fmt, orig_w, orig_h = GdkPixbuf.Pixbuf.get_file_info(str(path))
                pixbuf: GdkPixbuf.Pixbuf | None = None
                if orig_w > 0 and orig_h > 0 and (orig_w > max_pixel_size or orig_h > max_pixel_size):
                    ratio = min(max_pixel_size / float(orig_w), max_pixel_size / float(orig_h))
                    nw = max(16, int(round(orig_w * ratio)))
                    nh = max(16, int(round(orig_h * ratio)))
                    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), nw, nh, False)
                if pixbuf is None:
                    pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(path))
                if pixbuf is None:
                    return None
                w = pixbuf.get_width()
                h = pixbuf.get_height()
                if w <= 0 or h <= 0:
                    return None
                aspect = float(orig_w) / float(orig_h) if (orig_w > 0 and orig_h > 0) else (float(w) / float(h))
                if w > max_pixel_size or h > max_pixel_size:
                    ratio = min(max_pixel_size / float(w), max_pixel_size / float(h))
                    nw = max(16, int(round(w * ratio)))
                    nh = max(16, int(round(h * ratio)))
                    scaled = pixbuf.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)
                    if scaled is not None:
                        pixbuf = scaled
                tex = _pixbuf_to_texture(pixbuf)
                _TEXTURE_CACHE.put(cache_key, (tex, aspect))
            except Exception as exc:
                logger.debug("Failed to load aspect artwork from %s: %s", path, exc)
                return None

        if aspect >= 1.0:
            lw = max(16, int(logical_size))
            lh = max(16, int(round(logical_size / aspect)))
        else:
            lh = max(16, int(logical_size))
            lw = max(16, int(round(logical_size * aspect)))
        return (CrispArtPaintable(tex, lw, lh), aspect)

    @staticmethod
    def load_banner_texture(
        path: Path, max_width: int = 1600, max_height: int = 900
    ) -> Gdk.Texture | None:
        """Load a full-resolution aspect-preserving texture for wide artist banners."""
        sig = _file_sig(path)
        if sig is None:
            return None
        cache_key = ("banner", sig, int(max_width), int(max_height))
        cached = _TEXTURE_CACHE.get(cache_key)
        if cached is not None:
            return cached
        try:
            _fmt, orig_w, orig_h = GdkPixbuf.Pixbuf.get_file_info(str(path))
            pixbuf: GdkPixbuf.Pixbuf | None = None
            if orig_w > 0 and orig_h > 0 and (orig_w > max_width or orig_h > max_height):
                ratio = min(max_width / float(orig_w), max_height / float(orig_h))
                nw = max(16, int(round(orig_w * ratio)))
                nh = max(16, int(round(orig_h * ratio)))
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), nw, nh, False)
            if pixbuf is None:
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
                scaled = pixbuf.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)
                if scaled is not None:
                    pixbuf = scaled
            tex = _pixbuf_to_texture(pixbuf)
            _TEXTURE_CACHE.put(cache_key, tex)
            return tex
        except Exception as exc:
            logger.debug("Failed to load banner artwork from %s: %s", path, exc)
            return None

    @staticmethod
    def load_blurred_texture(path: Path) -> Gdk.Texture | None:
        """Create or return a cached soft ambient blurred texture."""
        sig = _file_sig(path)
        if sig is None:
            return None
        cached = _BLUR_CACHE.get(sig)
        if cached is not None:
            return cached

        tex: Gdk.Texture | None = None
        if _PILImage is not None and _PILImageFilter is not None:
            try:
                with _PILImage.open(path) as img:
                    rgba = img.convert("RGBA")
                    rgba.thumbnail((160, 160))
                    blurred = rgba.filter(_PILImageFilter.GaussianBlur(radius=22))
                    w, h = blurred.size
                    data = GLib.Bytes.new(blurred.tobytes())
                    tex = Gdk.MemoryTexture.new(
                        w, h, Gdk.MemoryFormat.R8G8B8A8, data, w * 4
                    )
            except Exception:
                tex = None

        if tex is None:
            try:
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), 64, 64, True)
                if pixbuf is not None:
                    tex = _pixbuf_to_texture(pixbuf)
            except Exception as exc:
                logger.debug("Backdrop blur fallback failed for %s: %s", path, exc)
                return None

        if tex is not None:
            _BLUR_CACHE.put(sig, tex)
        return tex

    def load_crisp_paintable_async(
        self,
        path: Path,
        logical_size: int,
        on_ready: Callable[[Gdk.Paintable | None], None],
        *,
        scale_factor: int = 2,
    ) -> None:
        """Return cached crisp paintable immediately, or decode off the main thread."""
        logical = max(16, int(logical_size))
        factor = max(1, int(scale_factor))
        target = max(16, logical * factor)
        sig = _file_sig(path)
        if sig is not None:
            cached = _TEXTURE_CACHE.get(("sq", sig, target, factor > 1))
            if cached is not None:
                on_ready(CrispArtPaintable(cached, logical, logical))
                return
        self._worker_pool.submit(
            ArtworkCache.load_crisp_paintable,
            path,
            logical,
            scale_factor=factor,
            on_success=on_ready,
            on_error=lambda _exc: on_ready(None),
        )

    def load_banner_texture_async(
        self,
        path: Path,
        on_ready: Callable[[Gdk.Texture | None], None],
        *,
        max_width: int = 1600,
        max_height: int = 900,
    ) -> None:
        """Return cached banner texture immediately, or decode off the main thread."""
        sig = _file_sig(path)
        if sig is not None:
            cached = _TEXTURE_CACHE.get(("banner", sig, int(max_width), int(max_height)))
            if cached is not None:
                on_ready(cached)
                return
        self._worker_pool.submit(
            ArtworkCache.load_banner_texture,
            path,
            max_width,
            max_height,
            on_success=on_ready,
            on_error=lambda _exc: on_ready(None),
        )

    def load_aspect_paintable_async(
        self,
        path: Path,
        on_ready: Callable[[tuple[Gdk.Paintable, float] | None], None],
        *,
        max_pixel_size: int = 800,
        logical_size: int = 220,
    ) -> None:
        """Return cached aspect paintable immediately, or decode off the main thread."""
        sig = _file_sig(path)
        if sig is not None:
            cached = _TEXTURE_CACHE.get(("aspect", sig, int(max_pixel_size)))
            if cached is not None:
                tex, aspect = cached
                if aspect >= 1.0:
                    lw = max(16, int(logical_size))
                    lh = max(16, int(round(logical_size / aspect)))
                else:
                    lh = max(16, int(logical_size))
                    lw = max(16, int(round(logical_size * aspect)))
                on_ready((CrispArtPaintable(tex, lw, lh), aspect))
                return
        self._worker_pool.submit(
            ArtworkCache.load_aspect_paintable,
            path,
            max_pixel_size=max_pixel_size,
            logical_size=logical_size,
            on_success=on_ready,
            on_error=lambda _exc: on_ready(None),
        )

    def load_blurred_texture_async(
        self,
        path: Path,
        on_ready: Callable[[Gdk.Texture | None], None],
    ) -> None:
        """Return cached blurred backdrop immediately, or compute off the main thread."""
        sig = _file_sig(path)
        if sig is not None:
            cached = _BLUR_CACHE.get(sig)
            if cached is not None:
                on_ready(cached)
                return
        self._worker_pool.submit(
            ArtworkCache.load_blurred_texture,
            path,
            on_success=on_ready,
            on_error=lambda _exc: on_ready(None),
        )
