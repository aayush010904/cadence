"""Background thread-pool worker utilities (zero GTK/Adw imports)."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import threading
from typing import Any, Callable, TypeVar

T = TypeVar("T")


def _default_dispatch(callback: Callable[[], Any]) -> None:
    """Marshal callback onto GLib main loop when available, else run directly."""
    try:
        from gi.repository import GLib  # type: ignore[import-not-found]
    except Exception:
        callback()
        return

    def _once() -> bool:
        callback()
        return False

    GLib.idle_add(_once)


class WorkerPool:
    """ThreadPoolExecutor wrapper with cancellation generations and main-loop dispatch."""

    def __init__(
        self,
        max_workers: int = 4,
        dispatcher: Callable[[Callable[[], Any]], None] | None = None,
    ) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="cadence-worker",
        )
        self._dispatcher = dispatcher
        self._lock = threading.Lock()
        self._generations: dict[str, int] = {}
        self._closed = False

    def cancel_key_generation(self, cancel_key: str) -> None:
        """Invalidate pending callbacks and queued tasks for a given cancel key."""
        with self._lock:
            self._generations[cancel_key] = self._generations.get(cancel_key, 0) + 1

    def _is_stale(self, cancel_key: str | None, expected_gen: int | None) -> bool:
        if cancel_key is None or expected_gen is None:
            return False
        with self._lock:
            return self._generations.get(cancel_key, 0) != expected_gen

    def _dispatch(self, callback: Callable[[], Any]) -> None:
        if self._dispatcher is not None:
            self._dispatcher(callback)
        else:
            _default_dispatch(callback)

    def submit(
        self,
        fn: Callable[..., T],
        *args: Any,
        on_success: Callable[[T], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        cancel_key: str | None = None,
        **kwargs: Any,
    ) -> Future[Any]:
        """Submit work to the thread pool and marshal result/error callbacks."""
        expected_gen: int | None = None
        if cancel_key is not None:
            with self._lock:
                expected_gen = self._generations.get(cancel_key, 0)

        def _task() -> T | None:
            if self._is_stale(cancel_key, expected_gen):
                return None
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:
                if not self._is_stale(cancel_key, expected_gen) and on_error is not None:
                    self._dispatch(lambda e=exc: on_error(e))
                    return None
                raise

            if not self._is_stale(cancel_key, expected_gen) and on_success is not None:
                self._dispatch(lambda res=result: on_success(res))
            return result

        return self._executor.submit(_task)

    def shutdown(self, wait: bool = True) -> None:
        """Shut down the underlying thread pool."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._executor.shutdown(wait=wait, cancel_futures=True)
