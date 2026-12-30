"""Helpers for calling coroutine-based storage backends from sync code.

Several stores expose synchronous methods (called from FastAPI handlers,
sync bridge threads and background workers) while their Postgres
implementation is asyncpg-based. Calling ``asyncio.run`` directly fails
when the caller already runs inside an event loop (for example a FastAPI
route). When a loop is running we dispatch the coroutine to a dedicated
daemon event loop thread and wait for the result; otherwise we use a
one-shot ``asyncio.run`` for the lowest overhead.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine
from typing import Any, TypeVar

T = TypeVar("T")

_loop_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
_loop_thread_ident: int | None = None


def _background_loop() -> asyncio.AbstractEventLoop:
    global _loop, _loop_thread, _loop_thread_ident
    with _loop_lock:
        if _loop is not None and _loop.is_running():
            return _loop
        ready = threading.Event()
        loop = asyncio.new_event_loop()

        def _run() -> None:
            global _loop, _loop_thread_ident
            asyncio.set_event_loop(loop)
            _loop_thread_ident = threading.get_ident()
            ready.set()
            loop.run_forever()

        thread = threading.Thread(target=_run, name="opengateway-storage-loop", daemon=True)
        thread.start()
        ready.wait()
        _loop = loop
        _loop_thread = thread
        return loop


def run_sync(coro: Coroutine[Any, Any, T]) -> T:
    """Run ``coro`` from synchronous code, even inside a running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    if threading.get_ident() == _loop_thread_ident:
        # Never deadlock by submitting to the loop we are already executing
        # on; this should not happen in normal store usage, but make it safe.
        raise RuntimeError("run_sync cannot be called from the storage event loop thread")
    loop = _background_loop()
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    return future.result()
