"""
FastAPI application entrypoint.

Run locally with:  uvicorn app.main:app --reload
(see README_SETUP.md for the full setup sequence -- database migration,
.env file, etc. -- this will fail fast with a clear connection error if
DATABASE_URL isn't reachable yet, which is expected before you've done
that setup).
"""
import asyncio
import logging
import random
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from app.api.v1 import account, admin, auctions, auth, dividends, first_visit, leaderboard, markets, notifications, orders, players, stats, tournaments, treasury, wallet, ws
from app.core import perf
from app.core.config import settings
from app.core.malloc_tuning import return_big_blocks
from app.core.perf import PerfMiddleware
from app.db.session import SessionLocal, engine
from app.services import bot_trading_service, lease_service, maintenance_service, open_rounds_service, osirion_service, qualifier_service

return_big_blocks()  # before any worker thread starts

logger = logging.getLogger("forecast.bots")
osirion_logger = logging.getLogger("forecast.osirion")

# After a cold start (the free host wakes the app when someone opens the site) the first requests compete with these
# background loops for a small shared CPU. Starting the loops a little later lets those first pages load first; once they
# run, they run exactly as before. (The market lease is still claimed before anything else, see `lifespan`.)
STARTUP_DELAY_BOTS = 20
STARTUP_DELAY_OSIRION = 12
STARTUP_DELAY_MAINTENANCE = 30
STARTUP_DELAY_EXPIRY = 30


def _run_one_bot_tick(rng: random.Random) -> None:
    """Runs on a worker thread (see asyncio.to_thread below) with its own
    plain SessionLocal(), NOT the request-scoped `get_db` dependency --
    there is no HTTP request driving this, it's a background loop."""
    if not lease_service.holds_lease():
        return  # another instance runs the market
    db = SessionLocal()
    try:
        result = bot_trading_service.run_bot_tick(db, rng)
        logger.info("Bot tick: %s", result)
    finally:
        db.close()


async def _bot_tick_loop() -> None:
    """Runs for the lifetime of the process (see `lifespan` below). A
    short initial delay lets the app finish starting before the first DB
    hit; after that it ticks on BOT_TICK_INTERVAL_SECONDS. Any exception
    from a single tick is logged and swallowed -- one bad tick (e.g. a
    momentary DB hiccup) should never kill bot trading for the rest of
    the process's life, since there's no supervisor restarting this loop
    the way `uvicorn --reload` restarts the whole process on a code
    change."""
    rng = random.Random()
    await asyncio.sleep(STARTUP_DELAY_BOTS)  # let the first page loads after a wake-up be served before bots start working
    while True:
        try:
            await asyncio.to_thread(_run_one_bot_tick, rng)
        except Exception:
            logger.exception("Bot tick failed -- will retry next interval.")
        await asyncio.sleep(settings.BOT_TICK_INTERVAL_SECONDS)


_LAST_LIST_REFRESH = {"t": -1e9}


def _run_one_osirion_sync() -> None:
    """Runs on a worker thread, its own plain SessionLocal() -- same
    pattern as `_run_one_bot_tick` above. Auto-tracks any newly-eligible
    tournament first (see osirion_service.auto_track_new_tournaments,
    gated on settings.OSIRION_AUTO_TRACK_ENABLED), then syncs standings
    for everything currently tracked -- a no-op sync (queries zero
    mappings) until at least one tournament is tracked, whether that
    happened automatically or via the manual admin endpoint."""
    if not lease_service.holds_lease():
        return  # finalizing a tournament re-rates prices: only the market's primary instance does it
    db = SessionLocal()
    try:
        if settings.OSIRION_AUTO_TRACK_ENABLED:
            auto_track_result = osirion_service.auto_track_new_tournaments(db)
            if auto_track_result.tracked or auto_track_result.entrants_seeded or auto_track_result.errors:
                osirion_logger.info(
                    "Osirion auto-track: seen=%d tracked=%d skipped_already=%d skipped_unclassified=%d "
                    "skipped_season_dedup=%d skipped_not_finals=%d entrants_seeded=%d errors=%s",  # (season dedup is retired: always 0)
                    auto_track_result.windows_seen, auto_track_result.tracked,
                    auto_track_result.skipped_already_tracked, auto_track_result.skipped_unclassified,
                    auto_track_result.skipped_season_dedup, auto_track_result.skipped_not_finals,
                    auto_track_result.entrants_seeded, auto_track_result.errors,
                )

        results = osirion_service.sync_all_tracked(db)
        # Earlier rounds (qualifiers) of tracked Finals: small page budget per pass; the bots read these.
        try:
            q = qualifier_service.sync_qualifiers(db)
            if q.pages_fetched or q.errors:
                osirion_logger.info(
                    "Qualifier sync: rounds=%d pages=%d stored=%d completed=%d errors=%s",
                    q.windows_known, q.pages_fetched, q.results_stored, q.windows_completed, q.errors[:3],
                )
        except Exception:  # noqa: BLE001
            osirion_logger.exception("Qualifier sync raised")
        # Finished open qualifier rounds: a couple of pages per pass into the small search index (no-op once done).
        try:
            o = open_rounds_service.index_pass(db)
            if o["pages"]:
                osirion_logger.info("Open-round index: pages=%d entries=%d rounds_done=%d", o["pages"], o["entries"], o["rounds_done"])
        except Exception:  # noqa: BLE001
            osirion_logger.exception("Open-round index pass raised")
        # The calendar's announced events and the open-rounds list are refreshed HERE (first pass after a start, then about
        # every 10 minutes) so page requests only ever read what is already stored and never wait on Osirion.
        now_m = time.monotonic()
        if now_m - _LAST_LIST_REFRESH["t"] > 600:
            _LAST_LIST_REFRESH["t"] = now_m
            try:
                osirion_service.list_announced_events(db, force=True)
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
                osirion_logger.exception("Announced-events refresh raised")
            try:
                open_rounds_service.refresh_open_rounds(db)
            except Exception:  # noqa: BLE001
                osirion_logger.exception("Open-rounds refresh raised")
        for result in results:
            if result.error:
                osirion_logger.warning("Osirion sync error for tournament %s: %s", result.tournament_id, result.error)
            elif result.matched or result.unmatched_usernames:
                osirion_logger.info(
                    "Osirion sync: tournament=%s matched=%d unmatched=%s finalized=%s",
                    result.tournament_id, result.matched, result.unmatched_usernames, result.finalized,
                )
    finally:
        db.close()


async def _osirion_sync_loop() -> None:
    """Runs for the lifetime of the process (see `lifespan` below), same
    pattern as `_bot_tick_loop`. See app/services/osirion_service.py for
    what an actual sync pass does."""
    await asyncio.sleep(STARTUP_DELAY_OSIRION)
    while True:
        try:
            await asyncio.to_thread(_run_one_osirion_sync)
        except Exception:
            osirion_logger.exception("Osirion sync pass failed -- will retry next interval.")
        await asyncio.sleep(settings.OSIRION_SYNC_INTERVAL_SECONDS)


maintenance_logger = logging.getLogger("forecast.maintenance")


def _run_one_maintenance_pass() -> None:
    if not lease_service.holds_lease():
        return
    db = SessionLocal()
    try:
        result = maintenance_service.run_maintenance_pass(db)
        if result.get("payouts_processed") or result.get("season_actions") or result.get("treasury_accrued"):
            maintenance_logger.info("Maintenance: %s", result)
    finally:
        db.close()


async def _maintenance_loop() -> None:
    """Pays pending dividends, accrues treasury interest, snapshots portfolios, rolls seasons (see
    app/services/maintenance_service.py). Works with no Redis / worker process."""
    await asyncio.sleep(STARTUP_DELAY_MAINTENANCE)
    while True:
        try:
            await asyncio.to_thread(_run_one_maintenance_pass)
        except Exception:
            maintenance_logger.exception("Maintenance pass failed -- will retry next interval.")
        try:
            await asyncio.to_thread(first_visit.keep_pages_ready)
        except Exception:
            maintenance_logger.exception("Keeping the first pages ready failed -- will retry next interval.")
        await asyncio.sleep(60)


def _expire_orders_once() -> int:
    if not lease_service.holds_lease():
        return 0
    from app.services import order_service

    db = SessionLocal()
    try:
        n = order_service.expire_due_orders(db)
        n += order_service.heal_crossed_books(db)
        try:
            order_service.drift_references_to_trades(db)
        except Exception:
            db.rollback()
            maintenance_logger.exception("Reference drift pass failed -- will retry")
        try:
            fixed = order_service.reconcile_holds(db)
            if fixed["cancelled"] or fixed["released"]:
                maintenance_logger.warning("Resting-order reconcile: %s", fixed)
        except Exception:
            db.rollback()
            maintenance_logger.exception("Resting-order reconcile failed -- will retry")
        return n
    finally:
        db.close()


async def _order_expiry_loop() -> None:
    """Cancels limit orders whose optional time limit has passed (and frees their cash / shares). Runs on the lease holder."""
    await asyncio.sleep(STARTUP_DELAY_EXPIRY)
    while True:
        try:
            n = await asyncio.to_thread(_expire_orders_once)
            if n:
                maintenance_logger.info("Expired %d limit order(s)", n)
        except Exception:
            maintenance_logger.exception("Order expiry sweep failed -- will retry")
        await asyncio.sleep(20)


lease_logger = logging.getLogger("forecast.lease")


def _renew_lease_once() -> None:
    db = SessionLocal()
    try:
        lease_service.acquire_or_renew(db)
    finally:
        db.close()


async def _lease_loop() -> None:
    """Keeps this process's claim on the market lease alive (or takes it over when the holder is gone)."""
    while True:
        try:
            await asyncio.to_thread(_renew_lease_once)
        except Exception:
            lease_logger.exception("Lease renewal failed -- will retry")
        await asyncio.sleep(lease_service.HEARTBEAT_SECONDS)


def _release_lease_once() -> None:
    db = SessionLocal()
    try:
        lease_service.release(db)
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks: list[asyncio.Task] = []

    if settings.ENV.lower() == "production" and not settings.DEMO_MODE:
        if settings.JWT_SECRET_KEY.startswith("CHANGE_ME") or len(settings.JWT_SECRET_KEY) < 24:
            # Anyone could forge a login token for any account (including admin) with the public default secret.
            raise RuntimeError("Refusing to start: JWT_SECRET_KEY is the insecure default or too short. Set a long random value.")
        if settings.CORS_ORIGINS.strip() == "*":
            logging.getLogger("forecast.config").warning("CORS_ORIGINS is '*': set it to the website's URL so other sites can't call the API.")

    try:
        from app.services import email_service

        email_service.log_status()  # one clear line in the logs if password-reset emails can't actually go out
    except Exception:
        logging.getLogger("forecast.email").exception("Could not report email status")

    lease_service.mark_server()
    if lease_service.enabled():
        # Claim (or wait for) the market lease BEFORE any loop that matches orders starts.
        try:
            await asyncio.to_thread(_renew_lease_once)
        except Exception:
            lease_logger.exception("Initial lease attempt failed -- the heartbeat will retry")
        tasks.append(asyncio.create_task(_lease_loop()))

    if not settings.REDIS_ENABLED:
        # The in-process pub/sub substitute for the live price feed
        # (app/services/local_pubsub.py) needs a reference to this loop
        # so it can safely deliver messages published from worker
        # threads (sync route handlers, asyncio.to_thread calls). This is
        # independent of DEMO_MODE -- see config.py's REDIS_ENABLED.
        from app.services import local_pubsub

        local_pubsub.bind_loop(asyncio.get_running_loop())

    if settings.DEMO_MODE:
        # No Alembic in demo mode -- the ORM models (app/db/base.py's
        # Base.metadata, fully populated once app.models is imported,
        # which app.api.v1's routers already trigger transitively) are
        # the schema source of truth. create_all only creates tables that
        # don't already exist, so this is safe to run on every startup.
        from app.db.base import Base

        Base.metadata.create_all(bind=engine)

        from app.services.demo_tournament_service import demo_tournament_loop

        tasks.append(asyncio.create_task(demo_tournament_loop()))

    if settings.BOT_TRADING_ENABLED:
        tasks.append(asyncio.create_task(_bot_tick_loop()))

    tasks.append(asyncio.create_task(_maintenance_loop()))
    tasks.append(asyncio.create_task(_order_expiry_loop()))

    if settings.OSIRION_SYNC_ENABLED:
        tasks.append(asyncio.create_task(_osirion_sync_loop()))

    yield

    for task in tasks:
        task.cancel()
    if lease_service.enabled():
        try:
            await asyncio.to_thread(_release_lease_once)  # clean hand-over: the next instance takes over within seconds
        except Exception:
            lease_logger.exception("Could not release the lease (it will simply expire)")


app = FastAPI(
    title="Forecast API",
    description="Backend for the Forecast fantasy Fortnite stock market.",
    version="0.1.0",
    lifespan=lifespan,
)

# Compress anything over 1 KB (market pages, leaderboards and tournament results are large JSON and shrink ~5-10x).
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(PerfMiddleware)  # times every request (see /health -> perf)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.CORS_ORIGINS.split(",")],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

API_PREFIX = "/api/v1"
app.include_router(auth.router, prefix=API_PREFIX)
app.include_router(wallet.router, prefix=API_PREFIX)
app.include_router(players.router, prefix=API_PREFIX)
app.include_router(orders.router, prefix=API_PREFIX)
app.include_router(tournaments.router, prefix=API_PREFIX)
app.include_router(dividends.router, prefix=API_PREFIX)
app.include_router(treasury.router, prefix=API_PREFIX)
app.include_router(admin.router, prefix=API_PREFIX)
app.include_router(auctions.router, prefix=API_PREFIX)
app.include_router(markets.router, prefix=API_PREFIX)
app.include_router(leaderboard.router, prefix=API_PREFIX)
app.include_router(account.router, prefix=API_PREFIX)
app.include_router(stats.router, prefix=API_PREFIX)
app.include_router(notifications.router, prefix=API_PREFIX)
app.include_router(ws.router, prefix=API_PREFIX)


_STARTED_AT = time.time()


def _proc_status() -> dict:
    """Process memory straight from Linux (/proc/self/status); empty on Windows/macOS."""
    out: dict = {}
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                key, _, rest = line.partition(":")
                if key in ("VmRSS", "VmHWM", "Threads"):
                    out[key] = int(rest.split()[0])
    except (OSError, ValueError, IndexError):
        return {}
    return out


@app.get("/health")
def health() -> dict:
    # Memory is here because Render's free plan shows no memory graph: poll this URL to watch for growth. rss_mb = memory now,
    # peak_mb = the highest it has been since the process started (a restart resets both; uptime_s says how long ago).
    p = _proc_status()
    out: dict = {"status": "ok", "env": settings.ENV, "uptime_s": int(time.time() - _STARTED_AT)}
    if p:
        out.update(rss_mb=round(p.get("VmRSS", 0) / 1024), peak_mb=round(p.get("VmHWM", 0) / 1024), threads=p.get("Threads"))
    try:  # bot loop activity since this process started: ticks run, orders placed, flow trades, tick durations
        from app.services import bot_trading_service

        out["bots"] = {**bot_trading_service.STATS, "flow": dict(bot_trading_service.FLOW_DIAG)}
    except Exception:  # noqa: BLE001 -- /health must always answer
        pass
    try:  # which endpoints take the most time, and the slowest recent requests
        out["perf"] = perf.snapshot()
        out["db_pool"] = engine.pool.status()
    except Exception:  # noqa: BLE001
        pass
    return out
