"""The tournament calendar reads its settings once, not once per tournament, and shows the same pools (throwaway SQLite)."""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TMP = tempfile.mkdtemp(prefix="forecast_calendar_")
os.environ.update({
    "FORECAST_ENV_FILE": os.path.join(_TMP, "none.env"), "DATABASE_URL": f"sqlite:///{os.path.join(_TMP, 't.db')}",
    "REDIS_ENABLED": "false", "BOT_TRADING_ENABLED": "false", "OSIRION_SYNC_ENABLED": "false",
})

from sqlalchemy import event  # noqa: E402

import app.main  # noqa: E402,F401  (registers every model)
from app.api.v1 import tournaments as api  # noqa: E402
from app.core import ttl_cache  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
from app.models.tournament import Tournament, TournamentStatus, TournamentType  # noqa: E402
from app.services import economic_params_service as params  # noqa: E402

NOW = datetime.now(timezone.utc)
REGIONS = ["EU", "NAC", "ASIA", "Somewhere", None]


def add(db, count, start=0):
    types = list(TournamentType)
    keys = [k for k in params.DEFAULTS if k.startswith("dividend.") and k.endswith("_pool")]
    for i in range(start, start + count):
        db.add(Tournament(
            name=f"T{i}", tournament_type=types[i % len(types)], region=REGIONS[i % len(REGIONS)], prize_pool=Decimal(1000 + i),
            start_time=NOW + timedelta(hours=i - 40), end_time=NOW + timedelta(hours=i - 38),
            status=TournamentStatus.FINALIZED if i % 2 else TournamentStatus.SCHEDULED,
            format_rules={"pool_param": keys[i % len(keys)]} if i % 3 == 0 else None))
    db.commit()


def queries(fn):
    seen = []
    listener = lambda *a: seen.append(a[2])
    event.listen(engine, "before_cursor_execute", listener)
    try:
        return fn(), len(seen)
    finally:
        event.remove(engine, "before_cursor_execute", listener)


class CalendarSpeed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)
        with SessionLocal() as db:
            add(db, 70)
            api._build_calendar(db, True)  # creates any missing settings rows

    def build(self):
        with SessionLocal() as db:
            return api._build_calendar(db, True)

    def test_every_pool_matches_the_one_lookup_payouts_use(self):
        rows = {r.id: r for r in self.build()}
        self.assertGreaterEqual(len(rows), 70)
        with SessionLocal() as db:
            for t in db.query(Tournament).all():
                pool = params.get_tournament_pool(db, t.tournament_type, t.region, t.format_rules)
                self.assertEqual(rows[t.id].total_dividend_pool, t.prize_pool if pool is None else pool, t.name)

    def test_more_tournaments_do_not_mean_more_queries(self):
        _, before = queries(self.build)
        with SessionLocal() as db:
            add(db, 210, start=1050)
        rows, after = queries(self.build)
        self.assertGreaterEqual(len(rows), 280)
        self.assertEqual(after, before)
        self.assertLess(after, 12)

    def test_old_calendar_is_rebuilt_not_shown(self):
        key = ("old-calendar",)
        ttl_cache.cached_db_call(key, 0, None, lambda _s: "old", max_age=600)
        with mock.patch.object(ttl_cache.time, "monotonic", return_value=ttl_cache.time.monotonic() + 601):
            self.assertEqual(ttl_cache.cached_db_call(key, 10, None, lambda _s: "new", max_age=600), "new")


if __name__ == "__main__":
    unittest.main()
