"""
Read-side market data: turns raw Trade/PriceSnapshot history into the
"last price / 24h change / 24h volume / market cap" view every trading
UI needs. Nothing here writes anything -- it's a reporting layer on top
of data order_service.py and auction_service.py already produce.

*** PLACEHOLDER DEFINITION -- read this before trusting the numbers ***
"24h change" here means "change since the closest PriceSnapshot at or
before 24 hours ago," which is the standard definition real exchanges
use, but for a player that hasn't traded in the last day the "24h ago"
snapshot might actually be several days old -- this is a simplification,
not a bug, and matches the roadmap's "correct and testable, not yet
production-hardened" phase.
"""
from __future__ import annotations


import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.ttl_cache import cached_call
from app.models.player import Player, PriceSnapshot
from app.models.dividend import DividendPayout, DividendPayoutStatus
from app.models.order import Trade
from app.services import book_price_service, valuation_service


def _last_price(db: Session, player: Player) -> Decimal:
    snapshot = (
        db.query(PriceSnapshot)
        .filter(PriceSnapshot.player_id == player.id)
        .order_by(PriceSnapshot.recorded_at.desc())
        .first()
    )
    return snapshot.price if snapshot is not None else player.ipo_price


def _price_as_of(db: Session, player_id: uuid.UUID, as_of: datetime) -> Decimal | None:
    snapshot = (
        db.query(PriceSnapshot)
        .filter(PriceSnapshot.player_id == player_id, PriceSnapshot.recorded_at <= as_of)
        .order_by(PriceSnapshot.recorded_at.desc())
        .first()
    )
    return snapshot.price if snapshot is not None else None


def _volume_since(db: Session, player_id: uuid.UUID, since: datetime) -> int:
    total = (
        db.query(func.coalesce(func.sum(Trade.quantity), 0))
        .filter(Trade.player_id == player_id, Trade.executed_at >= since)
        .scalar()
    )
    return int(total or 0)


def get_market_snapshot(db: Session, player: Player) -> dict:
    """One player's current trading view: last price, prior-24h reference
    price, absolute/percent change, 24h volume, and market cap."""
    now = datetime.now(timezone.utc)
    day_ago = now - timedelta(hours=24)

    valuer = valuation_service.Valuer(db, [player.id])
    last_price = valuer.listed(player.id) or _last_price(db, player)
    buy_price, sell_price = valuer.buy_sell(player.id)
    prev_close = _price_as_of(db, player.id, day_ago)
    if prev_close is None:
        # Never traded before the 24h window -- no meaningful "change" yet,
        # so treat the reference price as the current price (0% change)
        # rather than inventing a comparison against the IPO price, which
        # could be an arbitrarily long time ago.
        prev_close = last_price

    change = last_price - prev_close
    change_pct = (change / prev_close * 100) if prev_close > 0 else Decimal("0")
    volume_24h = _volume_since(db, player.id, day_ago)
    # Market cap = what the WHOLE float would fetch if sold right now: resting buy orders first, then the House's
    # size-dependent sell price for the rest -- not shares x the best single-share price.
    market_cap = valuer.value(player.id, player.total_shares_outstanding).quantize(Decimal("0.01"))

    return {
        "id": player.id,
        "gamertag": player.gamertag,
        "is_verified": player.is_verified,
        "real_name": player.real_name,
        "team": player.team,
        "region": player.region,
        "total_shares_outstanding": player.total_shares_outstanding,
        "ipo_price": player.ipo_price,
        "last_price": last_price,
        "buy_price": buy_price,
        "sell_price": sell_price,
        "prev_close": prev_close,
        "change": change,
        "change_pct": change_pct,
        "volume_24h": volume_24h,
        "market_cap": market_cap,
    }


def _bulk_latest_prices(
    db: Session, player_ids: list[uuid.UUID], before: datetime | None = None
) -> dict[uuid.UUID, Decimal]:
    """Each player's most recent PriceSnapshot price (optionally as of
    some cutoff time) in ONE query, instead of one query per player --
    see list_market_snapshots' docstring for why this matters. Uses
    ROW_NUMBER() OVER (PARTITION BY player_id ...) rather than a plain
    GROUP BY MAX(recorded_at), since what's needed is the PRICE at that
    latest timestamp, not just the timestamp itself. Window functions
    work the same way on Postgres and on SQLite (supported there since
    3.25, released 2018), so this is safe in both real and demo mode."""
    if not player_ids:
        return {}
    row_number = func.row_number().over(
        partition_by=PriceSnapshot.player_id,
        order_by=PriceSnapshot.recorded_at.desc(),
    ).label("rn")
    ranked = db.query(PriceSnapshot.player_id, PriceSnapshot.price, row_number).filter(
        PriceSnapshot.player_id.in_(player_ids)
    )
    if before is not None:
        ranked = ranked.filter(PriceSnapshot.recorded_at <= before)
    ranked_subquery = ranked.subquery()

    rows = db.query(ranked_subquery.c.player_id, ranked_subquery.c.price).filter(ranked_subquery.c.rn == 1).all()
    return {player_id: price for player_id, price in rows}


def _bulk_volume_since(db: Session, player_ids: list[uuid.UUID], since: datetime) -> dict[uuid.UUID, int]:
    """Each player's total traded quantity since `since` in ONE query --
    see list_market_snapshots' docstring."""
    if not player_ids:
        return {}
    q = db.query(Trade.player_id, func.coalesce(func.sum(Trade.quantity), 0)).filter(Trade.executed_at >= since)
    wanted = None
    if len(player_ids) > 150:  # a huge IN list is a ~50 KB statement; the grouped result is small either way
        wanted = set(player_ids)
    else:
        q = q.filter(Trade.player_id.in_(player_ids))
    rows = q.group_by(Trade.player_id).all()
    return {pid: int(total or 0) for pid, total in rows if wanted is None or pid in wanted}


def _bulk_dividends_total(db: Session, player_ids: list[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
    """Each player's total completed dividend pool, in one grouped query."""
    if not player_ids:
        return {}
    q = db.query(DividendPayout.player_id, func.coalesce(func.sum(DividendPayout.total_pool_amount), 0)).filter(
        DividendPayout.status == DividendPayoutStatus.COMPLETED
    )
    wanted = None
    if len(player_ids) > 150:
        wanted = set(player_ids)
    else:
        q = q.filter(DividendPayout.player_id.in_(player_ids))
    rows = q.group_by(DividendPayout.player_id).all()
    return {pid: Decimal(str(total or 0)) for pid, total in rows if wanted is None or pid in wanted}


# The market list is the heaviest read on the site (every player, quotes, order book, volumes) and every open tab asks for it
# every 15 seconds, so it is computed once and shared: one computation per MARKET_LIST_TTL no matter how many people are
# looking. This is what keeps database egress (the free plan's monthly cap) flat as testers join.
MARKET_LIST_TTL = 12.0


def list_market_snapshots(db: Session, active_only: bool = True, search: str | None = None) -> list[dict]:
    if search:  # free-text searches are narrow and rare: never cached (keeps memory flat)
        return _list_market_snapshots_uncached(db, active_only, search)
    # Single-flight, so different pages / sort orders asked for at the same moment share one computation too.
    key = ("market-list", bool(active_only))
    return list(cached_call(key, MARKET_LIST_TTL, lambda: _list_market_snapshots_uncached(db, active_only, None)))


def get_market_snapshots_by_ids(db: Session, player_ids: list[uuid.UUID]) -> list[dict]:
    """Snapshots for a specific set of players (active or not), in ONE batched computation -- what a portfolio / open-orders /
    tournament view needs for the players it shows, instead of one request per player."""
    if not player_ids:
        return []
    return _list_market_snapshots_uncached(db, active_only=False, search=None, player_ids=list(dict.fromkeys(player_ids)))


def _list_market_snapshots_uncached(
    db: Session, active_only: bool = True, search: str | None = None, player_ids: list[uuid.UUID] | None = None
) -> list[dict]:
    """Batch-computed equivalent of calling get_market_snapshot() once per
    player. That naive per-player loop meant THREE separate DB
    round-trips per player (last price, price-24h-ago, 24h volume) -- for
    a roster in the hundreds, that's 450+ sequential queries on every
    single GET /markets request. Beyond just being slow, that's a real
    risk of the request timing out under load or right after a cold
    start on a single free-tier instance -- which surfaces to users as a
    generic, confusing "Failed to fetch" with no HTTP status to point to,
    since the connection gets dropped before any response is sent. This
    does the exact same three lookups, but as three bulk queries total,
    no matter how large the roster is.

    `search`, if given, is applied at the SQL level BEFORE any of that --
    real production data has tens of thousands of players (every entrant
    Osirion has ever seen in a tracked tournament, not a curated handful),
    so narrowing the candidate set first is what keeps a search from still
    doing bulk-price lookups across the entire roster. Matches gamertag,
    real_name, or team, case-insensitively."""
    query = db.query(Player)
    if player_ids is not None:
        query = query.filter(Player.id.in_(player_ids))
    if active_only:
        query = query.filter(Player.is_active.is_(True))
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        like = f"%{escaped}%"
        query = query.filter(
            (Player.gamertag.ilike(like, escape="\\"))
            | (Player.real_name.ilike(like, escape="\\"))
            | (Player.team.ilike(like, escape="\\"))
        )
    players = query.order_by(Player.gamertag.asc()).all()
    if not players:
        return []

    player_ids = [p.id for p in players]
    now = datetime.now(timezone.utc)
    day_ago = now - timedelta(hours=24)

    whole_market = not search and len(player_ids) > 150
    valuer = valuation_service.shared_valuer(db) if whole_market else valuation_service.Valuer(db, player_ids)
    last_prices = {p.id: (valuer.listed(p.id) or p.ipo_price) for p in players}
    sides = {p.id: valuer.buy_sell(p.id) for p in players}
    prev_prices = _bulk_latest_prices(db, player_ids, before=day_ago)
    volumes = _bulk_volume_since(db, player_ids, day_ago)
    dividends = _bulk_dividends_total(db, player_ids)

    snapshots: list[dict] = []
    for player in players:
        last_price = last_prices.get(player.id, player.ipo_price)
        # Same "never traded before the 24h window" fallback as
        # get_market_snapshot above: treat the reference price as the
        # current price (0% change) rather than comparing against a
        # possibly arbitrarily-old IPO price.
        prev_close = prev_prices.get(player.id, last_price)
        change = last_price - prev_close
        change_pct = (change / prev_close * 100) if prev_close > 0 else Decimal("0")
        snapshots.append(
            {
                "id": player.id,
                "gamertag": player.gamertag,
                "is_verified": player.is_verified,
                "real_name": player.real_name,
                "team": player.team,
                "region": player.region,
                "total_shares_outstanding": player.total_shares_outstanding,
                "ipo_price": player.ipo_price,
                "last_price": last_price,
                "buy_price": sides[player.id][0],
                "sell_price": sides[player.id][1],
                "prev_close": prev_close,
                "change": change,
                "change_pct": change_pct,
                "volume_24h": volumes.get(player.id, 0),
                "market_cap": valuer.value(player.id, player.total_shares_outstanding).quantize(Decimal("0.01")),
                "dividends_total": dividends.get(player.id, Decimal("0")),
            }
        )
    return snapshots


_SORT_KEYS = {
    "market_cap": lambda s: s["market_cap"],
    "price": lambda s: s["last_price"],
    "price_desc": lambda s: s["last_price"],
    "price_asc": lambda s: s["last_price"],  # sorted ascending: see list_market_snapshots_page
    "volume": lambda s: s["volume_24h"],
    "dividends": lambda s: s.get("dividends_total", 0),
    "hot": lambda s: abs(s["change_pct"]),
    "gainers": lambda s: s["change_pct"],
    "losers": lambda s: -s["change_pct"],
}


def list_market_snapshots_page(
    db: Session,
    page: int = 1,
    page_size: int = 60,
    sort: str = "market_cap",
    search: str | None = None,
    active_only: bool = True,
) -> tuple[list[dict], int]:
    """One page of the market, sorted server-side. See
    list_market_snapshots' docstring for why `search` narrows the
    candidate set at the SQL level first -- this then sorts/slices that
    (already-narrowed) set in Python, since "24h change %"/"volume" aren't
    plain columns to ORDER BY in SQL without either a denormalized column
    or a materialized view, neither of which exist yet. Fine at this
    scale once `search` has done its job; if the unfiltered (no-search)
    case ever becomes a real bottleneck at 100k+ players, that's the next
    thing to denormalize."""
    snapshots = list_market_snapshots(db, active_only=active_only, search=search)
    total = len(snapshots)

    key_fn = _SORT_KEYS.get(sort, _SORT_KEYS["market_cap"])
    # Ties (equal prices) fall back to gamertag so paging is stable.
    snapshots.sort(key=lambda s: str(s.get("gamertag") or "").lower())
    snapshots.sort(key=key_fn, reverse=(sort != "price_asc"))

    start = (page - 1) * page_size
    page_items = snapshots[start : start + page_size]
    return page_items, total


_SUMMARY_CACHE: dict = {}
SUMMARY_TTL = 15.0


def get_market_summary(db: Session, active_only: bool = True) -> dict:
    """Cached for a few seconds: it values every player's whole float, which is several queries, and many visitors ask for it."""
    import time as _t

    key = bool(active_only)
    hit = _SUMMARY_CACHE.get(key)
    now = _t.monotonic()
    if hit is not None and now - hit[0] < SUMMARY_TTL:
        return hit[1]
    value = _get_market_summary_uncached(db, active_only)
    _SUMMARY_CACHE[key] = (now, value)
    return value


def _get_market_summary_uncached(db: Session, active_only: bool = True) -> dict:
    """Market-wide totals. Total market cap is the sum of each player's float value (what all of its shares would fetch
    if sold now -- see get_market_snapshot); the other numbers are real SQL aggregates, not sums over a client's page."""
    player_query = db.query(Player)
    if active_only:
        player_query = player_query.filter(Player.is_active.is_(True))
    players = player_query.subquery()
    total_players = db.query(func.count(players.c.id)).select_from(players).scalar() or 0
    pairs = db.query(players.c.id, players.c.total_shares_outstanding).all()
    valuer = valuation_service.shared_valuer(db)
    total_market_cap = sum((valuer.value(pid, int(n)) for pid, n in pairs), Decimal("0")).quantize(Decimal("0.01"))

    now = datetime.now(timezone.utc)
    day_ago = now - timedelta(hours=24)
    total_volume_24h, players_trading = (
        db.query(
            func.coalesce(func.sum(Trade.quantity), 0),
            func.count(func.distinct(Trade.player_id)),
        )
        .select_from(Trade)
        .join(players, players.c.id == Trade.player_id)
        .filter(Trade.executed_at >= day_ago)
        .one()
    )

    return {
        "total_market_cap": total_market_cap or Decimal("0"),
        "total_players": total_players or 0,
        "total_volume_24h": int(total_volume_24h or 0),
        "players_trading": players_trading or 0,
    }


def get_price_history(db: Session, player_id: uuid.UUID, limit: int = 200) -> list[PriceSnapshot]:
    rows = (
        db.query(PriceSnapshot)
        .filter(PriceSnapshot.player_id == player_id)
        .order_by(PriceSnapshot.recorded_at.desc())
        .limit(limit)
        .all()
    )
    return list(reversed(rows))  # oldest first, chart-ready


_HISTORY_RANGE_DAYS = {"1d": 1, "1w": 7, "1m": 30}


def get_price_history_range(db: Session, player_id: uuid.UUID, range_key: str = "all", max_points: int = 600) -> list[dict]:
    """Price history for a chart: oldest first, one point per trade (price changes ONLY when a trade executes, so the
    frontend draws it as a step function). For a bounded range the price in force at the range start is carried in as
    the first point, so the line doesn't start mid-air. A player with no trades yet gets a single point at the IPO
    price. Long histories are reduced to `max_points` by keeping the LAST price in each equal-width time bucket, which
    preserves every level the price settled at."""
    from datetime import datetime, timedelta, timezone

    query = db.query(PriceSnapshot).filter(PriceSnapshot.player_id == player_id)
    out: list[dict] = []
    days = _HISTORY_RANGE_DAYS.get(range_key)
    if days is not None:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        carry = query.filter(PriceSnapshot.recorded_at < since).order_by(PriceSnapshot.recorded_at.desc()).first()
        rows = query.filter(PriceSnapshot.recorded_at >= since).order_by(PriceSnapshot.recorded_at.asc()).limit(20000).all()
        if carry is not None:
            out.append({"price": carry.price, "volume": 0, "recorded_at": since})
    else:
        rows = query.order_by(PriceSnapshot.recorded_at.asc()).limit(20000).all()

    out.extend({"price": r.price, "volume": r.volume, "recorded_at": r.recorded_at} for r in rows)

    if not out:
        player = db.get(Player, player_id)
        if player is not None:
            out.append({"price": player.ipo_price, "volume": 0, "recorded_at": player.created_at})
        return out

    if len(out) > max_points:
        def ts(p: dict) -> float:
            t = p["recorded_at"]
            return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()

        t0, t1 = ts(out[0]), ts(out[-1])
        width = max((t1 - t0) / (max_points - 1), 1e-6)
        kept: dict[int, dict] = {}
        for point in out:
            kept[int((ts(point) - t0) // width)] = point  # later points overwrite: last price per bucket wins
        kept[0] = out[0] if 0 not in kept else kept[0]
        out = [kept[k] for k in sorted(kept)]

    # The chart ends at the price the rest of the site shows. Snapshots are written only when shares trade or a result
    # re-rates a stock, while the listed price also follows the order book and the House quotes, so without this the
    # last chart point and the portfolio / markets price could disagree.
    try:
        listed = valuation_service.Valuer(db, [player_id]).listed(player_id)
        if listed is not None and listed > 0:
            out.append({"price": listed, "volume": 0, "recorded_at": datetime.now(timezone.utc)})
    except Exception:  # noqa: BLE001 -- never let the live-price lookup break a chart
        pass
    return out
