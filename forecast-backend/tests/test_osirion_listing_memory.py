"""Trimmed Osirion listings must plan exactly like full ones, and must not keep the raw history alive (throwaway SQLite)."""
import json
import os
import sys
import tempfile
import tracemalloc
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TMP = tempfile.mkdtemp(prefix="forecast_listing_")
os.environ.update({
    "FORECAST_ENV_FILE": os.path.join(_TMP, "none.env"), "DATABASE_URL": f"sqlite:///{os.path.join(_TMP, 't.db')}",
    "REDIS_ENABLED": "false", "BOT_TRADING_ENABLED": "false", "OSIRION_SYNC_ENABLED": "false",
})

from app.services import osirion_service as osirion  # noqa: E402
from app.services.qualifier_service import parse_advance_cutoff  # noqa: E402

NOW = datetime.now(timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _tournament(region, i, days_ago, ranks=8):
    begin = NOW - timedelta(days=days_ago)
    windows = []
    for r in range(4):
        reward = "ecomm" if r == 3 else "token"
        windows.append({
            "eventWindowId": f"{region}_{i}_w{r}", "round": r, "beginTime": _iso(begin + timedelta(hours=r)),
            "endTime": _iso(begin + timedelta(hours=r + 1)), "playlistId": "playlist_reload_duo", "matchCap": 10 + r,
            "scoreLocations": [{
                "leaderboardEventId": f"{region}_{i}", "leaderboardEventWindowId": f"{region}_{i}_lb{r}", "isMain": True,
                "scoringRules": [{"trackedStat": "PLACEMENT_STAT_INDEX", "rewardTiers": [{"keyValue": k, "pointsEarned": k} for k in range(20)]}],
                "payoutTables": [{"scoringType": "rank", "ranks": [
                    {"threshold": 100 * (k + 1), "payouts": [
                        {"rewardType": reward, "rewardMode": "standard", "value": f"adv_{i}_{k}", "quantity": 1},
                        {"rewardType": "game", "rewardMode": "standard", "value": f"spray_{i}_{k}", "quantity": 1},
                    ]} for k in range(ranks)]}],
            }],
        })
    return {"eventId": f"{region}_{i}", "eventGroup": "Season_Reload", "regions": [region], "platforms": ["Windows", "PS5"] if i % 5 else ["PS5"],
            "displayData": {"longFormatTitle": f"Reload Duos {i}", "description": "x" * 300}, "eventWindows": windows}


def _fake_listing(per_region, ranks=8):
    def fake(region=None, include_historic_data=False):
        # Through JSON, like a real response: every call builds brand-new objects.
        return json.loads(json.dumps([_tournament(region, i, i, ranks) for i in range(per_region)]))
    return fake


class TrimmedListing(unittest.TestCase):
    def test_slim_matches_full_for_everything_read_after_listing(self):
        with mock.patch.object(osirion.osirion_client, "list_tournaments", _fake_listing(12)):
            full = osirion.list_available_windows(include_historic_data=True)
            slim = osirion.list_available_windows(include_historic_data=True, slim=True)
        self.assertEqual(len(full), len(slim))
        self.assertGreater(len(full), 0)
        for f, s in zip(full, slim):
            for name in f.__dataclass_fields__:
                if not name.startswith("raw_"):
                    self.assertEqual(getattr(f, name), getattr(s, name), name)
            lb = f.leaderboard_event_window_id
            self.assertEqual(parse_advance_cutoff(f.raw_event_window, lb), parse_advance_cutoff(s.raw_event_window, lb))
            self.assertEqual(osirion.platform_restriction(f), osirion.platform_restriction(s))
            self.assertEqual(osirion._match_cap(f), osirion._match_cap(s))
            self.assertEqual(f.raw_event_window["playlistId"], s.raw_event_window["playlistId"])
        self.assertTrue(any(parse_advance_cutoff(w.raw_event_window, w.leaderboard_event_window_id) for w in slim))

    def test_ended_after_equals_filtering_afterwards_and_keeps_full_raw(self):
        floor = NOW - timedelta(days=3)
        with mock.patch.object(osirion.osirion_client, "list_tournaments", _fake_listing(12)):
            everything = osirion.list_available_windows(include_historic_data=True)
            recent = osirion.list_available_windows(include_historic_data=True, ended_after=floor)
        expected = [w for w in everything if (w.end_time or w.begin_time) is None or (w.end_time or w.begin_time) >= floor]
        self.assertEqual(recent, expected)  # includes the full raw dicts track_tournament archives
        self.assertLess(len(recent), len(everything))

    def test_slim_listing_holds_far_less_memory(self):
        def measure(**kw):
            with mock.patch.object(osirion.osirion_client, "list_tournaments", _fake_listing(120, ranks=40)):
                tracemalloc.start()
                try:
                    kept = osirion.list_available_windows(include_historic_data=True, **kw)
                    held, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
            self.assertTrue(kept)
            return held, peak

        full_held, _ = measure()
        recent_held, _ = measure(ended_after=NOW - timedelta(days=3))
        slim_held, _ = measure(slim=True)
        print(f"held MB full={full_held/1e6:.1f} slim={slim_held/1e6:.1f} recent={recent_held/1e6:.1f}")
        self.assertLess(slim_held, full_held * 0.6)
        self.assertLess(recent_held, full_held * 0.2)


if __name__ == "__main__":
    unittest.main()
