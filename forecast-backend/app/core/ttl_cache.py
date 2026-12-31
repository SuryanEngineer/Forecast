"""
A tiny in-process response cache for hot, public, user-independent read endpoints.

Dozens of browsers poll the same few endpoints (the market list, leaderboard, calendar) every 15-45 seconds, and each poll
used to run the same database queries again. Caching the finished response for a few seconds means a crowd costs about one
set of queries per window instead of one per person, with prices at most a few seconds stale.

Use it ONLY for results that do not depend on who is asking (no user-specific data). It is called from inside the endpoint
body (`return cached_call(key, seconds, lambda: ...)`) rather than wrapping the endpoint, so FastAPI still sees the
endpoint's real signature. Each process has its own cache (the app runs one instance, and a few seconds of staleness is
the whole point).
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Hashable

logger = logging.getLogger("forecast.cache")

_MAX_ENTRIES = 600
_lock = threading.Lock()
_store: dict[Hashable, tuple[float, Any]] = {}


_inflight: dict[Hashable, threading.Event] = {}
_STALE_GRACE = 600.0  # an expired entry may still be served this long while one request recomputes it
_WAIT_SECONDS = 25.0
_PAGE_MAX_AGE = 6 * 3600.0  # cached_db_call: a quiet site still opens at once, and the page's next poll has fresh numbers


def cached_call(key: Hashable, seconds: float, compute: Callable[[], Any]) -> Any:
    """Single-flight: when an entry is missing/expired, ONE request recomputes it. Others in the meantime get the previous
    (stale) value straight away if there is one, otherwise wait for the leader's result instead of all hitting the database
    at once (a page that fires many requests on a cold cache used to run each query N times and exhaust the connection pool)."""
    now = time.monotonic()
    with _lock:
        hit = _store.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        waiter = _inflight.get(key)
        leader = waiter is None
        if leader:
            _inflight[key] = threading.Event()
    if not leader:
        if hit is not None and now - hit[0] < _STALE_GRACE:
            return hit[1]
        waiter.wait(_WAIT_SECONDS)
        with _lock:
            again = _store.get(key)
        if again is not None:
            return again[1]
        return compute()  # the leader failed or took too long: do it ourselves
    try:
        value = compute()
        with _lock:
            if len(_store) >= _MAX_ENTRIES:
                stale = [k for k, (exp, _v) in _store.items() if exp <= now - _STALE_GRACE]
                for k in stale or list(_store)[: _MAX_ENTRIES // 2]:
                    _store.pop(k, None)
            _store[key] = (time.monotonic() + seconds, value)
        return value
    finally:
        with _lock:
            ev = _inflight.pop(key, None)
        if ev is not None:
            ev.set()


# One worker on purpose: refreshes queue up instead of competing with visitors for the small shared CPU.
_refresher = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cache-refresh")


def cached_db_call(key: Hashable, seconds: float, db: Any, compute: Callable[[Any], Any], max_age: float | None = None) -> Any:
    """cached_call for heavy public pages, except nobody waits for a refresh: once a result exists, an expired one (up to
    `max_age` seconds old, default _PAGE_MAX_AGE) is returned immediately and recomputed in the background. Only a cold cache makes a request wait.
    `compute` receives a database session, because the background run cannot use the request's (it is closed by then)."""
    now = time.monotonic()
    start = False
    with _lock:
        hit = _store.get(key)
        usable = hit is not None and now - hit[0] < (_PAGE_MAX_AGE if max_age is None else max_age)
        if usable and hit[0] <= now and key not in _inflight:
            _inflight[key] = threading.Event()
            start = True
    if not usable:
        return cached_call(key, seconds, lambda: compute(db))
    if start:
        try:
            _refresher.submit(_refresh, key, seconds, compute)
        except RuntimeError:  # shutting down
            _finish(key)
    return hit[1]


def refresh_if_old(key: Hashable, seconds: float, compute: Callable[[Any], Any], older_than: float) -> bool:
    """Rebuilds a cached_db_call page in the calling thread when it is missing or was built more than `older_than` seconds ago.
    Returns whether it rebuilt it. Visitors keep getting the previous copy meanwhile."""
    with _lock:
        hit = _store.get(key)
        if hit is not None and time.monotonic() - (hit[0] - seconds) < older_than:
            return False
        if key in _inflight:
            return False  # somebody is already building it
        _inflight[key] = threading.Event()
    _refresh(key, seconds, compute)
    return True


def _finish(key: Hashable) -> None:
    with _lock:
        ev = _inflight.pop(key, None)
    if ev is not None:
        ev.set()


def _refresh(key: Hashable, seconds: float, compute: Callable[[Any], Any]) -> None:
    from app.db.session import SessionLocal

    try:
        db = SessionLocal()
        try:
            value = compute(db)
        finally:
            db.close()
        with _lock:
            _store[key] = (time.monotonic() + seconds, value)
    except Exception:  # noqa: BLE001 -- keep serving the previous value; the next request tries again
        logger.exception("Background refresh of %s failed", key)
    finally:
        _finish(key)


def invalidate_player(player_id: Any) -> None:
    """Drops the cached per-player pages (price, order book, chart) right after a trade or order change, so the person who just
    acted sees the result immediately instead of the previous few-seconds-old copy. Keys look like ("market-one", player_id, ...)."""
    with _lock:
        for k in [k for k in _store if isinstance(k, tuple) and len(k) > 1 and k[1] == player_id]:
            _store.pop(k, None)


def clear() -> None:
    with _lock:
        _store.clear()
