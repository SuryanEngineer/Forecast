"""Region tracking check: what Osirion offers per region, what the platform will track, and what it already tracks.

Read-only. Run from forecast-backend with the venv active:   python scripts\\check_regions.py
"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.session import SessionLocal  # noqa: E402
from app.models.tournament import Tournament  # noqa: E402
from app.services import osirion_service  # noqa: E402


def main() -> None:
    allowed = sorted(osirion_service.ALLOWED_TRACKING_REGIONS)
    print(f"Tracked regions: {', '.join(allowed)}   (LAN / global events are always tracked)\n")
    print("== What Osirion lists, per region query (windows, by the region tag on each event) ==")
    for r in allowed:
        try:
            ws = osirion_service._list_windows_for_region(r, True)
        except Exception as exc:  # noqa: BLE001
            print(f"  {r:4} query FAILED: {exc}")
            continue
        tags = Counter(osirion_service._region_key(w.regions) for w in ws)
        print(f"  {r:4} query: {len(ws):4} windows   tags: {dict(sorted(tags.items()))}")

    merged = osirion_service.list_available_windows(include_historic_data=True)
    tags = Counter(osirion_service._region_key(w.regions) for w in merged)
    print(f"\n== Merged and de-duplicated: {len(merged)} windows   tags: {dict(sorted(tags.items()))}")
    in_scope = [w for w in merged if osirion_service._region_key(w.regions) in osirion_service.ALLOWED_TRACKING_REGIONS or osirion_service._region_key(w.regions) in ("ONSITE", "MULTI")]
    print(f"   inside the tracking scope (or LAN): {len(in_scope)}")
    nae = [w for w in merged if osirion_service._region_key(w.regions) == "NAE"]
    print(f"   windows Osirion tags NAE: {len(nae)}" + ("" if nae else "   (none: Osirion files North America East events under NAC)"))
    for w in nae[:10]:
        print(f"     - {w.display_name}")

    db = SessionLocal()
    try:
        rows = db.query(Tournament.region).all()
        c = Counter((r[0] or "LAN/multi") for r in rows)
        print(f"\n== Tournaments already in the database, by region: {dict(sorted(c.items()))}")
        mult = osirion_service.economic_params_service.get_region_multipliers(db) if hasattr(osirion_service, "economic_params_service") else None
        if mult is None:
            from app.services import economic_params_service
            mult = economic_params_service.get_region_multipliers(db)
        print(f"   NAE payout multiplier: {mult.get('NAE')}   NAC: {mult.get('NAC')}   EU: {mult.get('EU')}")
        db.commit()
    finally:
        db.close()


if __name__ == "__main__":
    main()
