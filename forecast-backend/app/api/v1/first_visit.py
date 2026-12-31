"""Keeps the pages a new visitor opens first already built, so nobody waits for a whole-market calculation.

cached_db_call answers at once only when a copy exists. With no visitors for hours (or right after a restart) there was none,
and the first person waited 7 to 10 seconds on the small server."""
from __future__ import annotations

from app.api.v1 import leaderboard, markets
from app.core import ttl_cache

# Each rebuild reads the whole market from the database (the free plan caps monthly traffic), so this is deliberately rare.
# While people are visiting, their own requests keep the pages younger than this and nothing extra runs.
READY_EVERY_SECONDS = 2 * 3600

# What the site asks for: landing page, dashboard, Markets page (list, movers, totals) and Leaderboards.
_PAGES = [
    markets.SUMMARY_PAGE,
    leaderboard.leaderboard_page(),
    markets.list_page(1, 5, "price_desc"),
    markets.list_page(1, 60, "price_desc"),
    markets.list_page(1, 4, "price_desc"),
    markets.list_page(1, 5, "gainers"),
    markets.list_page(1, 5, "losers"),
]


def keep_pages_ready() -> int:
    """Rebuilds the pages that are missing or older than READY_EVERY_SECONDS. Returns how many were rebuilt."""
    return sum(ttl_cache.refresh_if_old(key, seconds, build, READY_EVERY_SECONDS) for key, seconds, build in _PAGES)
