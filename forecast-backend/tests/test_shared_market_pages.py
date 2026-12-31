"""The public market pages share one valuation and refresh behind the visitor: same numbers, no waiting (throwaway SQLite)."""
import os
import random
import sys
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TMP = tempfile.mkdtemp(prefix="forecast_pages_")
os.environ.update({
    "FORECAST_ENV_FILE": os.path.join(_TMP, "none.env"), "DATABASE_URL": f"sqlite:///{os.path.join(_TMP, 't.db')}",
    "REDIS_ENABLED": "false", "BOT_TRADING_ENABLED": "false", "OSIRION_SYNC_ENABLED": "false",
})

import app.main  # noqa: E402,F401  (registers every model)
from app.core import ttl_cache  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
from app.models.order import Order, OrderKind, OrderSide, OrderStatus  # noqa: E402
from app.models.player import Player, Position, PriceSnapshot  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.wallet import Wallet  # noqa: E402
from app.services import market_data_service, portfolio_service, valuation_service  # noqa: E402

KEY = ("test-page",)


def _seed(db, players=200, users=12):
    rnd = random.Random(7)
    now = datetime.now(timezone.utc)
    ps = [Player(id=uuid.UUID(int=i + 1), gamertag=f"p{i:04d}", total_shares_outstanding=10_000, is_active=i % 20 != 0,
                 ipo_price=Decimal(rnd.randint(200, 9000)) / 100) for i in range(players)]
    us = [User(id=uuid.UUID(int=10_000 + i), email=f"u{i}@example.com", password_hash="x", display_name=f"u{i}") for i in range(users)]
    db.add_all(ps + us)
    db.flush()
    for u in us:
        db.add(Wallet(user_id=u.id, cash_balance=Decimal(rnd.randint(100, 9000)), held_balance=Decimal("0")))
        for p in rnd.sample(ps, 15):
            db.add(Position(user_id=u.id, player_id=p.id, quantity=rnd.randint(1, 400), average_cost=p.ipo_price))
    for p in ps:
        for h in (1, 30):
            db.add(PriceSnapshot(player_id=p.id, price=p.ipo_price * Decimal(rnd.randint(90, 110)) / 100, volume=rnd.randint(0, 3),
                                 recorded_at=now - timedelta(hours=h)))
        for side, lo in ((OrderSide.BUY, 85), (OrderSide.SELL, 102)):
            if rnd.random() < 0.5:
                db.add(Order(user_id=rnd.choice(us).id, player_id=p.id, side=side, order_kind=OrderKind.LIMIT, status=OrderStatus.OPEN,
                             quantity=rnd.randint(1, 50), limit_price=(p.ipo_price * Decimal(rnd.randint(lo, lo + 13)) / 100).quantize(Decimal("0.01"))))
    db.commit()


def _wait_idle(key):
    for _ in range(200):
        if key not in ttl_cache._inflight:
            return
        time.sleep(0.01)
    raise AssertionError("refresh never finished")


class SharedMarketPages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)
        with SessionLocal() as db:
            _seed(db)

    def setUp(self):
        ttl_cache.clear()
        self.db = SessionLocal()
        self.addCleanup(self.db.close)

    def test_shared_valuer_gives_the_same_numbers(self):
        fresh = valuation_service.Valuer(self.db)
        shared = valuation_service.shared_valuer(self.db)
        self.assertIs(shared, valuation_service.shared_valuer(self.db))
        for pid in fresh.ref:
            for _ in range(2):  # second pass reads the remembered quotes
                self.assertEqual(shared.listed(pid), fresh.listed(pid))
                self.assertEqual(shared.buy_sell(pid), fresh.buy_sell(pid))
                self.assertEqual(shared.buy_sell(pid, 25), fresh.buy_sell(pid, 25))
                self.assertEqual(shared.value(pid, 300), fresh.value(pid, 300))

    def test_one_users_net_worth_matches_the_whole_market_run(self):
        everyone = portfolio_service.compute_net_worths(self.db)
        self.assertGreater(len(everyone), 5)
        for uid, worth in everyone.items():
            self.assertEqual(portfolio_service.compute_net_worths(self.db, [uid])[uid], worth)

    def test_market_list_is_computed_once_for_simultaneous_visitors(self):
        real, calls = market_data_service._list_market_snapshots_uncached, []

        def slow(*args):
            calls.append(1)
            time.sleep(0.2)
            return real(*args)

        def visit():
            with SessionLocal() as db:
                market_data_service.list_market_snapshots(db)

        with mock.patch.object(market_data_service, "_list_market_snapshots_uncached", slow):
            threads = [threading.Thread(target=visit) for _ in range(5)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(len(calls), 1)

    def test_callers_cannot_reorder_the_shared_list(self):
        first = market_data_service.list_market_snapshots(self.db)
        order = [s["id"] for s in first]
        first.reverse()
        self.assertEqual([s["id"] for s in market_data_service.list_market_snapshots(self.db)], order)

    def test_expired_page_is_returned_at_once_and_refreshed_with_its_own_session(self):
        sessions, release = [], threading.Event()

        def compute(session):
            sessions.append(session)
            if len(sessions) > 1:
                release.wait(5)
            return len(sessions)

        self.assertEqual(ttl_cache.cached_db_call(KEY, 0, self.db, compute), 1)
        started = time.monotonic()
        self.assertEqual([ttl_cache.cached_db_call(KEY, 60, self.db, compute) for _ in range(5)], [1] * 5)
        self.assertLess(time.monotonic() - started, 1)
        release.set()
        _wait_idle(KEY)
        self.assertEqual(ttl_cache.cached_db_call(KEY, 60, self.db, compute), 2)
        self.assertEqual(len(sessions), 2)
        self.assertIs(sessions[0], self.db)
        self.assertIsNot(sessions[1], self.db)

    def test_failed_refresh_keeps_the_last_page_and_tries_again(self):
        ttl_cache.cached_db_call(KEY, 0, self.db, lambda _s: "old")

        def broken(_s):
            raise RuntimeError("database down")

        with self.assertLogs("forecast.cache", "ERROR"):
            self.assertEqual(ttl_cache.cached_db_call(KEY, 60, self.db, broken), "old")
            _wait_idle(KEY)
        self.assertEqual(ttl_cache.cached_db_call(KEY, 60, self.db, lambda _s: "new"), "old")
        _wait_idle(KEY)
        self.assertEqual(ttl_cache.cached_db_call(KEY, 60, self.db, broken), "new")

    def test_very_old_page_is_not_shown(self):
        ttl_cache.cached_db_call(KEY, 0, self.db, lambda _s: "old")
        with mock.patch.object(ttl_cache, "_PAGE_MAX_AGE", 0.0):
            self.assertEqual(ttl_cache.cached_db_call(KEY, 60, self.db, lambda _s: "new"), "new")

    def test_first_visit_finds_every_page_ready(self):
        from fastapi.testclient import TestClient

        from app.api.v1 import first_visit

        self.assertEqual(first_visit.keep_pages_ready(), len(first_visit._PAGES))
        self.assertEqual(first_visit.keep_pages_ready(), 0)  # still young: nothing to do
        api = "/api/v1/markets"
        wanted = [f"{api}/summary", "/api/v1/leaderboard"] + [
            f"{api}?page=1&page_size={size}&sort={sort}" for size, sort in ((5, "price_desc"), (60, "price_desc"), (4, "price_desc"), (5, "gainers"), (5, "losers"))]
        client = TestClient(app.main.app)
        never = AssertionError("a visitor had to wait for a rebuild")
        with mock.patch.object(ttl_cache, "cached_call", side_effect=never):
            ready = [client.get(url) for url in wanted]
        self.assertEqual({r.status_code for r in ready}, {200})
        for key, _s, _b in first_visit._PAGES:
            _wait_idle(key)
        ttl_cache.clear()
        for url, r in zip(wanted, ready):
            self.assertEqual(client.get(url).json(), r.json(), url)

    def test_only_old_pages_are_rebuilt(self):
        built = []

        def build(_s):
            built.append(1)
            return len(built)

        self.assertTrue(ttl_cache.refresh_if_old(KEY, 5, build, 100))
        self.assertFalse(ttl_cache.refresh_if_old(KEY, 5, build, 100))
        with mock.patch.object(ttl_cache.time, "monotonic", return_value=time.monotonic() + 101):
            self.assertTrue(ttl_cache.refresh_if_old(KEY, 5, build, 100))
        self.assertEqual(ttl_cache.cached_db_call(KEY, 5, self.db, build), 2)


if __name__ == "__main__":
    unittest.main()
