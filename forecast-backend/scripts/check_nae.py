"""NAE coverage check: every North America East event Osirion lists, what the platform's rules would do with each, and
whether it is already tracked. Read-only (no writes, no per-window lobby lookups).

Run from forecast-backend with the venv active:   python scripts\\check_nae.py            (all of 2026 and later)
                                                   python scripts\\check_nae.py --region NAC   (same report for another region)
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.session import SessionLocal  # noqa: E402
from app.models.osirion import OsirionTournamentMapping  # noqa: E402
from app.models.tournament import Tournament  # noqa: E402
from app.services import osirion_service  # noqa: E402


def _d(dt) -> str:
    return dt.strftime("%Y-%m-%d") if dt else "?"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="NAE")
    ap.add_argument("--min-year", type=int, default=2026)
    args = ap.parse_args()
    region = args.region.upper()

    allw = osirion_service._list_windows_for_region(region, True)
    cutoff = datetime(args.min_year, 1, 1, tzinfo=timezone.utc)
    ws = [w for w in allw if osirion_service._region_key(w.regions) == region and (w.begin_time is None or w.begin_time >= cutoff)]
    print(f"Osirion lists {len(ws)} {region} windows from {args.min_year} on (of {len(allw)} in that query).\n")

    print("== By event family (event id without the region suffix) ==")
    fam: dict[str, list] = defaultdict(list)
    for w in ws:
        fam[w.event_id.replace(f"_{region}", "")].append(w)
    for k, v in sorted(fam.items(), key=lambda kv: min((x.begin_time for x in kv[1] if x.begin_time), default=datetime.max.replace(tzinfo=timezone.utc))):
        cash = sum(1 for x in v if x.has_cash_payout)
        zb = sum(1 for x in v if x.is_zero_build)
        print(f"  {k[:62]:62} windows={len(v):3} cash={cash:3} zb={zb:3}  {_d(min((x.begin_time for x in v if x.begin_time), default=None))} -> {_d(max((x.begin_time for x in v if x.begin_time), default=None))}")

    db = SessionLocal()
    try:
        planned, skips = osirion_service.plan_windows(db, ws, check_lobby=lambda w: None)
        tracked_keys = {(m.leaderboard_event_id, m.leaderboard_event_window_id) for m in db.query(OsirionTournamentMapping).all()}
        print("\n== What the tracking rules do with them ==")
        print(f"  would track: {len(planned)}   skipped: {dict(sorted(skips.items()))}")
        print("\n== Would-track list (T = already tracked, . = NOT tracked yet) ==")
        now = datetime.now(timezone.utc)
        missing_past = missing_future = 0
        for p in sorted(planned, key=lambda p: p.window.begin_time or datetime.min.replace(tzinfo=timezone.utc)):
            w = p.window
            done = any((s.leaderboard_event_id, s.leaderboard_event_window_id) in tracked_keys for s in (p.siblings or [w]))
            mark = "T" if done else "."
            if not done:
                if w.end_time and w.end_time < now:
                    missing_past += 1
                else:
                    missing_future += 1
            print(f"  [{mark}] {_d(w.begin_time)}  {p.tournament_type.value:15} {w.display_name[:70]}")
        print(f"\n  not tracked yet: {missing_future} current/upcoming (the sync loop adds these within about a minute of a deploy), "
              f"{missing_past} already finished (add with: python scripts\\track_missing_finals.py)")

        print("\n== Why each family is or is not tracked (one sample window per family) ==")
        from app.services import tournament_classification_service as _tcs
        from app.engine import tracking_policy as _tp
        planned_events = {p.window.event_id for p in planned}
        for k, v in sorted(fam.items()):
            w = sorted(v, key=lambda x: x.begin_time or datetime.max.replace(tzinfo=timezone.utc))[0]
            if w.is_zero_build:
                why = "Zero Build (never tracked)"
            elif w.event_id in planned_events:
                why = "TRACKED"
            else:
                ttype = _tcs.classify(db, w.classification_text)
                if _tp.is_hidden_family(w.classification_text):
                    why = "hidden family (removed on purpose)"
                elif ttype is None:
                    why = "NO CLASSIFICATION RULE matches this name"
                elif ttype.value == "performance_eval" and not any(x.has_cash_payout for x in v):
                    why = "Performance Evaluation, no cash payout published yet"
                elif not any(x.has_cash_payout for x in v):
                    why = "no cash payout published"
                else:
                    why = f"classified {ttype.value}, but not planned (lobby / edition rules)"
            cash = [x.top_cash_amount for x in v if x.has_cash_payout]
            print(f"  {k[:46]:46} -> {why}")
            print(f"      name: {w.display_name[:60]} | top cash: {max(cash) if cash else 0} | text: {w.classification_text[:90]!r}")

        print(f"\n== {region} tournaments in the database ==")
        rows = db.query(Tournament).filter(Tournament.region == region).order_by(Tournament.start_time).all()
        for t in rows:
            print(f"  {_d(t.start_time)}  {t.tournament_type.value:15} {t.status.value:15} {t.name[:70]}")
        if not rows:
            print("  (none)")
        print(f"\n  by type: {dict(Counter(t.tournament_type.value for t in rows))}")
        db.rollback()
    finally:
        db.close()


if __name__ == "__main__":
    main()
