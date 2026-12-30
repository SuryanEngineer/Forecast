"""
Central place every "how does the economy behave" knob is read from.

Every tunable value used by order_service.py, dividend_service.py, and
market_maker_service.py is stored in the `platform_parameters` table
(plus the placement payout curve in `dividend_placement_curve`) rather
than hardcoded, and is readable/writable through the admin API (see
app/api/v1/admin.py). The values below in `DEFAULTS` are only used to
seed a row the first time it's read -- after that, the database is the
source of truth, and changing a value here in code has no effect on an
already-running system (that's the point: change it via the API without
a deploy).

If you DO want to change a starting default before you've gone live,
edit the numbers in `DEFAULTS` below and in
app/engine/dividend_calculator.DEFAULT_PLACEMENT_CURVE -- those are the
only two places starting values live.
"""
from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy.orm import Session

from app.engine.dividend_calculator import DEFAULT_PLACEMENT_CURVE
from app.models.economic_params import DividendPlacementCurveEntry, PlatformParameter
from app.models.tournament_classification import DEFAULT_REGION_KEY, RegionMultiplier

# key -> (default value, human-readable description)
DEFAULTS: dict[str, tuple[Decimal, str]] = {
    "quick_trade.market_impact_coefficient": (
        Decimal("0.15"),
        "How steeply quick buy/sell price worsens as order size grows relative to synthetic liquidity depth. "
        "See app/engine/quick_trade_pricing.py.",
    ),
    "quick_trade.synthetic_depth_fraction": (
        Decimal("0.01"),
        "Synthetic (House) liquidity depth for quick orders, as a fraction of a player's shares outstanding.",
    ),
    "quick_trade.synthetic_depth_min": (
        Decimal("100"),
        "Floor on synthetic liquidity depth, in shares, so newly-IPO'd/thinly-held players aren't absurdly illiquid.",
    ),
    "market.band_low": (
        Decimal("0.5"),
        "Lowest price a stock's reference price / limit orders may take, as a multiple of its dividend-based fair price.",
    ),
    "market.band_high": (
        Decimal("2.0"),
        "Highest price a stock's reference price / limit orders may take, as a multiple of its dividend-based fair price.",
    ),
    "market.reference_damping_fraction": (
        Decimal("0.004"),
        "A trade moves the reference price all the way to its price only when it is at least this fraction of the "
        "stock's shares; smaller trades move it proportionally less (so a 1-share trade barely moves anything).",
    ),
    "market.reference_damping_min": (
        Decimal("30"),
        "Floor, in shares, on the size at which a trade fully resets the reference price.",
    ),
    "market.calm_hourly_move": (
        Decimal("0.08"),
        "Outside tournament windows, a stock's reference price may move at most this fraction per hour (trades can still "
        "happen at any price inside the band; the reference just follows slowly). Keeps a quiet market calm.",
    ),
    "market.event_hourly_move": (
        Decimal("0.35"),
        "The same limit while a tournament is about to start, running, or has just finished (prices are allowed to "
        "move around events).",
    ),
    "market.target_yield": (
        Decimal("0.10"),
        "Yearly dividend yield used to turn a stock's expected dividends into its fair price (fair = dividends per share / "
        "this). It sets the price LEVEL of the whole market: chosen at launch so total market value is a multiple of the "
        "cash players hold (scripts/simulate_price_history.py --market-multiple), not a ceiling on prices.",
    ),
    "market.anchor_value": (
        Decimal("0"),
        "0 = off (fair price = dividends per share / market.target_yield, so the price LEVEL follows the size of the dividend "
        "pools). Above 0 = the total fair value of the whole market in dollars: the yield is then solved automatically so every "
        "stock's fair price adds up to this, and a stock's fair price is just its SHARE of all expected dividends. Bigger or "
        "smaller pools then change what holding a stock pays, never the price level; only relative dividends move prices.",
    ),
    "dividend.platform_fee_pct": (
        Decimal("0.0"),
        "Fraction of each dividend pool kept by the platform before distribution to shareholders. "
        "Also a simulation inflation-control lever.",
    ),
    "bot_liquidity.num_levels": (
        Decimal("5"),
        "Number of bid/ask ladder levels the House posts per side when providing bot liquidity.",
    ),
    "bot_liquidity.step_pct": (
        Decimal("0.01"),
        "Percentage price step between consecutive bot ladder levels.",
    ),
    "bot_liquidity.spread_pct": (
        Decimal("0.02"),
        "Percentage offset of the innermost bot bid/ask quote from the center price.",
    ),
    "bot_liquidity.qty_per_level": (
        Decimal("50"),
        "Shares posted per bot ladder level, per side.",
    ),
    "fees.transaction_fee_pct": (
        Decimal("0.001"),
        "Flat percentage fee (0.1% by default) charged to the TAKER (aggressor) side of every trade fill -- maker side pays "
        "nothing. Collected fees are credited to the House account (they leave players' wallets but stay in the "
        "economy; see app/services/order_service.py). Was 0.25% until it was lowered to 0.1%.",
    ),
    "auction.entry_fee": (
        Decimal("10000"),
        "One-time flat fee charged when a user joins a player-share IPO auction round (not per bid -- "
        "one fee unlocks bidding on every player in that round). Matches the simulation's $10,000 flat "
        "auction entry fee. See app/services/auction_service.py.",
    ),
    "dividend.performance_eval_pool": (
        Decimal("300000"),
        "Dividend pool for ONE Performance Evaluation cup (a set-lobby event). Paid per game WON, not per placement: "
        "each game win is worth `dividend.performance_eval_win_share` of this pool, split across the winning team's "
        "players (so a trio's win pays each player $25,000 by default). See dividend_service.performance_eval_pool.",
    ),
    "dividend.performance_eval_win_share": (
        Decimal("0.25"),
        "Fraction of a Performance Evaluation cup's pool that one game win is worth (default a quarter), divided "
        "among the winning team's members.",
    ),
    "dividend.cash_cup_pool": (
        Decimal("300000"),
        "Fixed synthetic dividend pool paid out for a Cash Cup tournament, used instead of a real-world "
        "prize pool. Matches the simulation's locked-in economics (36 cash cups/chapter x $300k = "
        "$10.8M). See economic_params_service.get_fixed_tournament_pool.",
    ),
    "dividend.fncs_pool": (
        Decimal("1500000"),
        "Fixed synthetic dividend pool paid out for an FNCS qualifier/finals tournament. Matches the "
        "simulation's locked-in economics (3 FNCS/chapter x $1.5M = $4.5M).",
    ),
    "dividend.qualifier_pool": (
        Decimal("150000"),
        "Fixed synthetic dividend pool paid out for a qualifier-style set-lobby event (e.g. FNCS Solo Reload Heats / "
        "Last Chance Qualifier): half a Cash Cup, because it is a stepping stone to a bigger event rather than the "
        "event itself.",
    ),
    "dividend.global_pool": (
        Decimal("3000000"),
        "Fixed synthetic dividend pool paid out for the Global Championship tournament. Matches the "
        "simulation's locked-in economics (1 Global/chapter x $3M = $3M).",
    ),
    "wallet.starting_balance": (
        Decimal("1000000"),
        "Fantasy cash every new user is credited with automatically at registration, matching the "
        "simulation's $1,000,000-per-participant starting capital (see app/api/v1/auth.py). This is the "
        "ONLY source of starting cash -- the self-serve /wallet/deposit endpoint is admin-gated for "
        "top-ups so the simulated economy's total money supply stays meaningful.",
    ),
    # --- Bot trading population (app/services/bot_trading_service.py) ---
    # Ported from, but not identical to, the validated Python economy
    # simulator's SimConfig -- the live backend has no rumor/news/ELO
    # systems, so only the archetypes with a real live-data equivalent
    # were carried over. See bot_trading_service.py's module docstring
    # for exactly which simulator strategies were kept, dropped, or
    # simplified, and why.
    "bots.population_size": (
        Decimal("160"),
        "Target number of bot trader accounts to maintain. Each admin-triggered or scheduled tick tops "
        "the population up to this count if any bots are missing, but never removes existing bots.",
    ),
    "bots.participation_rate": (
        Decimal("0.4"),
        "Fraction of the bot population that acts on any given tick (matches the simulator's default). "
        "Keeps the whole population from hammering the order book simultaneously every tick.",
    ),
    "bots.max_trade_cash_fraction": (
        Decimal("0.25"),
        "Ceiling on how much of a bot's available cash it will commit to a single buy, before its "
        "per-strategy size multiplier and a random 30-100% dampener are applied.",
    ),
    "bots.max_trade_share_fraction": (
        Decimal("0.5"),
        "Ceiling on what fraction of a bot's own holding of a player it will sell in a single order, "
        "before its per-strategy size multiplier and a random 40-100% dampener are applied.",
    ),
    "bots.limit_order_probability": (
        Decimal("0.5"),
        "Default chance a bot places a resting limit order instead of an immediate quick order, for "
        "strategies without their own override (see STRATEGY_PROFILE in bot_trading_service.py).",
    ),
    "bots.limit_order_offset": (
        Decimal("0.03"),
        "How far off the current price a bot's limit order is placed: buys at price*(1-offset), sells "
        "at price*(1+offset). This is exactly the kind of 'probably won't fill' resting order that keeps "
        "the book looking like a real market without necessarily executing.",
    ),
    "bots.max_liquidity_take_fraction": (
        Decimal("0.6"),
        "Ceiling on how much of the visible opposite-side book depth a bot's quick order will sweep in "
        "one go, so a single bot can't single-handedly drain the book in one tick.",
    ),
    "bots.mm_quote_size_fraction": (
        Decimal("0.05"),
        "For the liquidity_provider archetype: fraction of its cash (bid side) or holding (ask side, x4) "
        "quoted per player per tick.",
    ),
    "bots.mm_edge": (
        Decimal("0.0015"),
        "Market makers quote their value minus/plus (transaction fee + this edge) on each side, so the spread they leave "
        "is about twice (fee + edge). Replaces the old wide mm_spread_offset.",
    ),
    "bots.mm_spread_offset": (
        Decimal("0.02"),
        "For the liquidity_provider archetype: half-spread around the current price for its bid/ask quotes.",
    ),
}

# Tournament tiers that use a fixed synthetic dividend pool instead of a
# real-world prize pool, and which DEFAULTS key holds that pool's dollar
# amount. Keyed by app.models.tournament.TournamentType value. Tournament
# types not listed here (OTHER) fall back to the original behavior:
# an admin-entered `Tournament.prize_pool` split by the placement curve, or
# an exact `PlacementResult.prize_won` per player if that's known.
# MAJOR is handled separately in get_fixed_tournament_pool (it depends on whether the major is online or a LAN).
FIXED_POOL_PARAM_BY_TOURNAMENT_TYPE: dict[str, str] = {
    "cash_cup": "dividend.cash_cup_pool",
    "fncs_qualifier": "dividend.qualifier_pool",
    "fncs_finals": "dividend.fncs_pool",
    "global_championship": "dividend.global_pool",
    "performance_eval": "dividend.performance_eval_pool",
}

# A MAJOR with one of these regions (or none -- Osirion leaves a cross-region event's region blank) is an onsite LAN
# and pays the Global-sized pool; a major run inside one region (NAC, EU, ...) is an online event and pays the FNCS pool.
_LAN_REGION_KEYS = {"", "MULTI", "ONSITE", "LAN", "GLOBAL", "INTL", "INTERNATIONAL", "WORLD"}


def is_lan_region(region: str | None) -> bool:
    return (region or "").strip().upper() in _LAN_REGION_KEYS


def get_fixed_tournament_pool(db: Session, tournament_type: str, region: str | None = None) -> Decimal | None:
    """Returns the fixed synthetic pool amount for this tournament type
    (per the locked-in economy design), or None if this tournament type
    should use its own admin-entered `prize_pool` instead (see
    FIXED_POOL_PARAM_BY_TOURNAMENT_TYPE above).

    `region` only matters for MAJOR: an online (single-region) major pays the FNCS pool, a LAN major the Global pool."""
    type_value = tournament_type.value if hasattr(tournament_type, "value") else tournament_type
    if type_value == "major":
        return get_param(db, "dividend.global_pool" if is_lan_region(region) else "dividend.fncs_pool")
    param_key = FIXED_POOL_PARAM_BY_TOURNAMENT_TYPE.get(type_value)
    if param_key is None:
        return None
    return get_param(db, param_key)


def get_tournament_pool(
    db: Session, tournament_type: str, region: str | None = None, format_rules: dict | None = None, multipliers: dict[str, Decimal] | None = None
) -> Decimal | None:
    """The dividend pool a tournament pays, region multiplier included -- THE one lookup every payout, preview, valuation
    and calendar row uses. A tournament tracked under the format rules (engine/format_policy.py) carries its own pool
    parameter (Cash Cup / qualifier pool by lobby type and stage); otherwise the tier's fixed pool applies. None means the
    tournament uses its own admin-entered prize_pool. A caller with many tournaments can pass get_region_multipliers(db) in
    as `multipliers`, so the table is read once."""
    param_key = (format_rules or {}).get("pool_param")
    base = get_param(db, param_key) if param_key in DEFAULTS else get_fixed_tournament_pool(db, tournament_type, region)
    if base is None:
        return None
    return base * get_region_multiplier(db, region, multipliers)


# Old default -> new default for knobs retuned for a livelier market. An existing row is moved to the new value only if it
# still holds the old default AND no admin ever edited it, so deliberate admin changes are never overwritten.
RETUNED: dict[str, tuple[Decimal, Decimal]] = {
    "market.calm_hourly_move": (Decimal("0.02"), Decimal("0.08")),
    "market.event_hourly_move": (Decimal("0.12"), Decimal("0.35")),
    "market.reference_damping_fraction": (Decimal("0.01"), Decimal("0.004")),
    "market.reference_damping_min": (Decimal("100"), Decimal("30")),
    "fees.transaction_fee_pct": (Decimal("0.0025"), Decimal("0.001")),
}


def get_param(db: Session, key: str) -> Decimal:
    row = db.get(PlatformParameter, key)
    if row is not None and key in RETUNED and row.updated_by_admin_id is None:
        old, new = RETUNED[key]
        if row.value == old:
            row.value = new
            db.flush()
    if row is None:
        if key not in DEFAULTS:
            raise KeyError(f"Unknown platform parameter '{key}'")
        default_value, description = DEFAULTS[key]
        row = PlatformParameter(key=key, value=default_value, description=description)
        db.add(row)
        db.flush()
    return row.value


def set_param(db: Session, key: str, value: Decimal, admin_id: uuid.UUID | None = None) -> PlatformParameter:
    row = db.get(PlatformParameter, key)
    if row is None:
        _, description = DEFAULTS.get(key, (None, None))
        row = PlatformParameter(key=key, value=value, description=description, updated_by_admin_id=admin_id)
        db.add(row)
    else:
        row.value = value
        row.updated_by_admin_id = admin_id
    db.flush()
    return row


def get_all_params(db: Session) -> list[PlatformParameter]:
    """Ensures every key in DEFAULTS has a row (seeding any missing ones),
    then returns all of them -- used by the admin "list current
    parameters" endpoint."""
    for key in DEFAULTS:
        get_param(db, key)
    db.flush()
    return db.query(PlatformParameter).order_by(PlatformParameter.key).all()


# Default per-region payout scale factor, applied on top of a tournament
# tier's fixed dividend pool (see FIXED_POOL_PARAM_BY_TOURNAMENT_TYPE)
# before it's split among shareholders. EU and NA East (NAC / NAE) are the largest
# competitive Fortnite regions and default to full payout (1.0); every
# other region scales down roughly with relative competitive scene size.
# DEFAULT_REGION_KEY is the fallback used for a region string with no row
# of its own (including tournaments with no region set at all) -- see
# get_region_multiplier below. All admin-adjustable via
# GET/POST /admin/region-multipliers, same pattern as the placement curve.
DEFAULT_REGION_MULTIPLIERS: dict[str, Decimal] = {
    "EU": Decimal("1.00"),
    "NAC": Decimal("1.00"),
    "NAE": Decimal("1.00"),
    "NAW": Decimal("0.90"),
    "BR": Decimal("0.75"),
    "ASIA": Decimal("0.60"),
    "OCE": Decimal("0.55"),
    "ME": Decimal("0.45"),
    DEFAULT_REGION_KEY: Decimal("0.50"),
}


def get_region_multipliers(db: Session) -> dict[str, Decimal]:
    """Ensures every default region row exists (seeding any missing ones
    the first time this is called, same pattern as get_placement_curve),
    then returns all of them keyed by region string."""
    rows = db.query(RegionMultiplier).all()
    existing = {row.region for row in rows}
    missing = [r for r in DEFAULT_REGION_MULTIPLIERS if r not in existing]
    if missing:
        for region in missing:
            db.add(RegionMultiplier(region=region, multiplier=DEFAULT_REGION_MULTIPLIERS[region]))
        db.flush()
        rows = db.query(RegionMultiplier).all()
    return {row.region: row.multiplier for row in rows}


def get_region_multiplier(db: Session, region: str | None, multipliers: dict[str, Decimal] | None = None) -> Decimal:
    """Resolves ONE region's scale factor. No region at all (blank, or a
    multi-region field Osirion couldn't split by region -- see
    osirion_service.auto_track_new_tournaments) is treated as "unscoped"
    and pays the full, unscaled pool (1.0) rather than being silently
    penalized for missing data. A region string that IS present but not
    recognized in the table falls back to DEFAULT_REGION_KEY's row
    instead."""
    if is_lan_region(region):
        return Decimal("1.0")
    if multipliers is None:
        multipliers = get_region_multipliers(db)
    normalized = region.strip().upper()
    if normalized in multipliers:
        return multipliers[normalized]
    return multipliers.get(DEFAULT_REGION_KEY, Decimal("1.0"))


def set_region_multiplier(db: Session, region: str, multiplier: Decimal) -> RegionMultiplier:
    normalized = region.strip().upper()
    row = db.get(RegionMultiplier, normalized)
    if row is None:
        row = RegionMultiplier(region=normalized, multiplier=multiplier)
        db.add(row)
    else:
        row.multiplier = multiplier
    db.flush()
    return row


def get_placement_curve(db: Session) -> dict[int, Decimal]:
    rows = db.query(DividendPlacementCurveEntry).all()
    if not rows:
        for placement, fraction in DEFAULT_PLACEMENT_CURVE.items():
            db.add(DividendPlacementCurveEntry(placement=placement, pool_fraction=fraction))
        db.flush()
        rows = db.query(DividendPlacementCurveEntry).all()
    return {row.placement: row.pool_fraction for row in rows}


def set_placement_curve_entry(db: Session, placement: int, pool_fraction: Decimal) -> DividendPlacementCurveEntry:
    row = db.get(DividendPlacementCurveEntry, placement)
    if row is None:
        row = DividendPlacementCurveEntry(placement=placement, pool_fraction=pool_fraction)
        db.add(row)
    else:
        row.pool_fraction = pool_fraction
    db.flush()
    return row
