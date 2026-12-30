"""Makes the C allocator hand big blocks back to the system, so memory freed by one background job is not kept for good.

By default glibc keeps a separate pool per thread and, after the first big block is freed, stops returning blocks of that
size. The Osirion history reads (~18 MB each) run on whichever worker thread is free, so every thread ended up holding its
own unused tens of MB on a 512 MB server."""
from __future__ import annotations

import ctypes

_M_MMAP_THRESHOLD = -3
_M_ARENA_MAX = -8
BIG_BLOCK_BYTES = 1024 * 1024


def return_big_blocks() -> bool:
    """Call once, before worker threads start. True if applied; False where the allocator is not glibc (macOS, Windows, Alpine)."""
    try:
        mallopt = ctypes.CDLL("libc.so.6").mallopt
        return bool(mallopt(_M_MMAP_THRESHOLD, BIG_BLOCK_BYTES)) and bool(mallopt(_M_ARENA_MAX, 2))
    except (OSError, AttributeError):
        return False
