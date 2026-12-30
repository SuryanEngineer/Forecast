"""Bot ticks reuse unchanged price statistics and keep memory cleanups short, without changing any figure."""
import gc
import os
import random
import sys
import tempfile
import unittest
import uuid
from collections import deque
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TMP = tempfile.mkdtemp(prefix="forecast_pauses_")
os.environ.update({
    "FORECAST_ENV_FILE": os.path.join(_TMP, "none.env"), "DATABASE_URL": f"sqlite:///{os.path.join(_TMP, 't.db')}",
    "REDIS_ENABLED": "false", "BOT_TRADING_ENABLED": "false", "OSIRION_SYNC_ENABLED": "false",
})

from datetime import datetime, timedelta, timezone  # noqa: E402

import app.main  # noqa: E402,F401  (registers every model)
from app.db.base import Base  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
from app.models.player import Player, PriceSnapshot  # noqa: E402
from app.services import bot_trading_service as bots  # noqa: E402

NOW = datetime.now(timezone.utc)


def expected(prices):
    prices = list(prices)
    if not prices:
        return None, None, Decimal("0")
    change = (prices[0] - prices[-1]) / prices[-1] if len(prices) >= 2 and prices[-1] > 0 else Decimal("0")
    return prices[0], sum(prices, Decimal("0")) / len(prices), change


class BotTickPauses(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)

    def setUp(self):
        bots.reset_caches()
        self.addCleanup(bots.reset_caches)

    def test_price_statistics_stay_right_as_new_trades_arrive(self):
        rnd = random.Random(2)
        with SessionLocal() as db:
            ids = [uuid.uuid4() for _ in range(30)]
            db.add_all([Player(id=pid, gamertag=str(pid), ipo_price=Decimal("20")) for pid in ids])
            db.flush()
            for pid in ids[:-3]:  # the last three have never traded
                for m in range(rnd.randint(1, 25)):
                    db.add(PriceSnapshot(player_id=pid, price=Decimal(rnd.randint(100, 9000)) / 100, volume=1, recorded_at=NOW - timedelta(minutes=60 + m)))
            db.commit()
            for step in range(6):
                buckets, _ = bots._price_history(db, ids, "roster")
                stats = bots._history_stats(buckets, ids)
                for pid in ids:
                    self.assertEqual(stats[pid], expected(buckets[pid]))
                for pid in rnd.sample(ids, 4):
                    db.add(PriceSnapshot(player_id=pid, price=Decimal(rnd.randint(100, 9000)) / 100, volume=1, recorded_at=NOW + timedelta(seconds=step)))
                db.commit()

    def test_unchanged_players_are_not_worked_out_again(self):
        pid = uuid.uuid4()
        buckets = {pid: deque([Decimal("3"), Decimal("2")], maxlen=20)}
        first = bots._history_stats(buckets, [pid])[pid]
        self.assertIs(bots._history_stats(buckets, [pid])[pid], first)

    def test_cleanup_freezes_what_survives_and_fully_rechecks_each_hour(self):
        self.addCleanup(gc.unfreeze)
        self.addCleanup(bots._MEM_META.update, last=0.0, full=0.0)
        with SessionLocal() as db, mock.patch.object(gc, "unfreeze") as unfreeze, mock.patch.object(bots.time, "monotonic") as clock:
            bots._MEM_META.update(last=0.0, full=0.0)
            clock.return_value = 10_000.0
            bots._memory_watch(db)
            self.assertGreater(gc.get_freeze_count(), 0)
            clock.return_value += bots.MEMORY_LOG_SECONDS
            bots._memory_watch(db)
            self.assertEqual(unfreeze.call_count, 1)
            clock.return_value += bots.GC_FULL_SECONDS
            bots._memory_watch(db)
            self.assertEqual(unfreeze.call_count, 2)


if __name__ == "__main__":
    unittest.main()
