#!/usr/bin/env python3
"""
Forecast SYSTEM CHECK -- exercises every major component end-to-end against a THROWAWAY SQLite database (it never
touches your real Supabase/Postgres data, .env, or Redis) and prints PASS/FAIL for each check.

    cd forecast-backend
    python3 scripts/system_check.py            # full run (~20-40 s; includes two short sleeps for dividend timing)
    python3 scripts/system_check.py --keep     # keep the temp database file for inspection

Covers: registration / validation / usernames, login + lockout, emailed reset codes (wrong code, reuse, token
revocation), email change, profile (name cooldown, tags, password change, delete), session heartbeats,
trading (limit / quick / fees / ledger reconciliation / share conservation), TOURNAMENT -> DIVIDEND payouts (record
date, conservation, no double pay, stuck-payout sweeper, fewer-holders rounding guard), treasury accrual, seasons
(SP maths, ranks, finalize, history), lifetime stats identities, daily snapshots, leaderboards, analytics report, and a
bot tick. Exit code is non-zero if anything fails.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

parser = argparse.ArgumentParser()
parser.add_argument("--keep", action="store_true")
ARGS = parser.parse_args()

# ---- Isolated environment: MUST be set before any `app` import --------------------------------------------------
_TMP = tempfile.mkdtemp(prefix="forecast_check_")
_DB_FILE = os.path.join(_TMP, "check.db")
os.environ.update({
    "FORECAST_ENV_FILE": os.path.join(_TMP, "does-not-exist.env"),
    "DATABASE_URL": f"sqlite:///{_DB_FILE}",
    "REDIS_ENABLED": "false",
    "DEMO_MODE": "false",
    "BOT_TRADING_ENABLED": "false",
    "OSIRION_SYNC_ENABLED": "false",
    "EMAIL_PROVIDER": "console",
    "EMAIL_CODE_MIN_RESEND_SECONDS": "0",
    "EMAIL_CODE_MAX_PER_HOUR": "100",
    "PASSWORD_RESET_MAX_PER_IP_10MIN": "1000",  # the IP backstop is exercised separately in the delivery section
    "JWT_SECRET_KEY": "system-check-secret",
})
sys.path.insert(0, ".")

from fastapi.testclient import TestClient  # noqa: E402

from app.db.base import Base  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402
import app.models  # noqa: E402,F401
from app.core.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.models.account import PortfolioSnapshot, SeasonEntry, UserSession  # noqa: E402
from app.models.dividend import DividendLineItem, DividendPayout, DividendPayoutStatus  # noqa: E402
from app.models.order import OrderSide  # noqa: E402
from app.models.player import Position, PriceSnapshot  # noqa: E402
from app.models.tournament import Tournament, TournamentStatus, TournamentType  # noqa: E402
from app.models.treasury import TreasuryHolding  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.wallet import LedgerEntry, LedgerEntryType, Wallet  # noqa: E402
from app.engine.dividend_calculator import compute_dividend_distribution  # noqa: E402
from app.services import (  # noqa: E402
    account_service, analytics_service, book_price_service, bot_trading_service, book_registry, economic_params_service, email_service,
    house_account, leaderboard_service, maintenance_service, order_service, player_service, portfolio_service,
    retention_service, season_service, stats_service, tournament_service, treasury_service, wallet_service,
)

# ---- tiny harness ------------------------------------------------------------------------------------------------
RESULTS: list[tuple[str, bool, str]] = []
_section = ""


def section(name: str) -> None:
    global _section
    _section = name
    print(f"\n== {name} ==")


def check(label: str, cond: bool, detail: str = "") -> bool:
    RESULTS.append((f"{_section}: {label}", bool(cond), detail))
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}" + (f"  -- {detail}" if detail and not cond else ""))
    return bool(cond)


def guarded(fn):
    """Run a section; an unexpected exception becomes a FAIL (with traceback) instead of aborting the whole run."""
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except Exception as exc:  # noqa: BLE001
            check(f"{fn.__name__} ran without crashing", False, f"{type(exc).__name__}: {exc}")
            traceback.print_exc()
    return wrapper


OUTBOX: list[dict] = []


def _capture(to_email, subject, text_body, html_body=None):
    OUTBOX.append({"to": to_email, "subject": subject, "text": text_body, "html": html_body})
    return True


email_service.send_email = _capture  # nothing is ever really sent
email_service.NOTICES_IN_BACKGROUND = False  # security notices go out inline here so the assertions are deterministic


def last_code(to: str) -> str | None:
    for m in reversed(OUTBOX):
        if m["to"] == to:
            found = re.search(r"\b(\d{6})\b", m["subject"]) or re.search(r"\b(\d{6})\b", m["text"])
            if found:
                return found.group(1)
    return None


client = TestClient(app)  # (no `with`: skips the background loops in lifespan)
PW = "Sup3rSecret!"


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def register(email: str, name: str, password: str = PW, terms: bool = True):
    return client.post("/api/v1/auth/register", json={"email": email, "password": password, "display_name": name, "accept_terms": terms})


# =====================================================================================================================
@guarded
def check_pure_logic() -> None:
    section("Pure logic")
    # Dividend maths: conservation incl. awkward rounding.
    per, pays, fee = compute_dividend_distribution(Decimal("1000.01"), Decimal("1000"), [("a", Decimal("333")), ("b", Decimal("667"))], Decimal("0.05"))
    check("dividend payouts + fee == pool exactly (largest-remainder rounding)", sum(a for _, a in pays) + fee == Decimal("1000.01"), f"{sum(a for _, a in pays)} + {fee}")
    # Holders hold LESS than shares_outstanding: must not over-pay.
    per2, pays2, fee2 = compute_dividend_distribution(Decimal("1000.00"), Decimal("1000"), [("a", Decimal("10"))], Decimal("0"))
    check("holders owning only 10/1000 shares receive exactly 10 x per-share (no over-pay)", pays2[0][1] == Decimal("10.00"), str(pays2))
    # Season maths
    check("SP never negative", season_service.points_for_return(-20.0) == 0)
    check("+10% return = 1000 SP = Gold III", season_service.points_for_return(10.0) == 1000 and season_service.rank_for_points(1000) == "Gold III")
    check("80% return = Unreal", season_service.rank_for_points(season_service.points_for_return(80.0)) == "Unreal")
    # Order-book-aware listed price
    D = Decimal
    ep = book_price_service.effective_price
    check("price stays at the last trade when it sits inside the spread", ep(D("10"), D("9.5"), D("10.5")) == D("10.00"))
    check("a bid above the last trade lifts the listed price to the bid", ep(D("10"), D("10.4"), D("12")) == D("10.40"))
    check("an ask below the last trade drops the listed price to the ask", ep(D("10"), D("8"), D("9.6")) == D("9.60"))
    check("the book can move the price at most 6% from the last trade", ep(D("10"), D("30"), None) == D("10.60") and ep(D("10"), None, D("1")) == D("9.40"))
    check("no orders -> the last trade", ep(D("10"), None, None) == D("10.00"))
    # Fair price = projected yearly dividends per share / target yield (10%), so price follows earnings one-for-one
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    ff = bot_trading_service._fair_from_income
    check("fair price: $10/share a year at a 10% yield = $100", ff(10.0) == D("100.0000"), str(ff(10.0)))
    check("fair price follows earnings one-for-one (10x the dividends = 10x the price)", ff(30.0) == 10 * ff(3.0))
    check("a stock that pays nothing is worth the floor, not zero", ff(0.0) == D(str(bot_trading_service.FAIR_MIN)) == ff(None))
    check("fair price is capped", ff(10_000_000.0) == D(str(bot_trading_service.FAIR_MAX)))
    _now = _dt.now(_tz.utc)
    inc = bot_trading_service.income_at
    check("income: last 12 months of results, old ones drop out", inc([(_now - _td(days=10), 500.0), (_now - _td(days=400), 9000.0)], _now, _now - _td(days=500)) == 500.0)
    check("income: short history is scaled up to a year (but never by more than 365/90)", abs(inc([(_now - _td(days=5), 100.0)], _now, _now - _td(days=20)) - 100.0 * 365 / 90) < 1e-6)
    # Quick-trade slippage is capped so one huge order cannot set an absurd price
    from app.engine.matching_engine import OrderBook
    from app.engine.quick_trade_pricing import MAX_SYNTHETIC_IMPACT, execute_quick_order
    from app.engine.types import Side
    res = execute_quick_order(OrderBook("p"), "o1", Side.BUY, D("100000"), D("1000"), fallback_reference_price=D("10"))
    check("synthetic quick-buy price is capped at +25% of the reference", res.fills and res.fills[0].price == D("10") * (1 + MAX_SYNTHETIC_IMPACT), str(res.fills[0].price if res.fills else None))
    # Market policy: reference price, listed price, sell-everything value, fluke shrinkage, news pass-through
    from app.engine import market_policy as mp
    from app.services import fair_price_service, rerate_service
    check("band clamps a price to 0.5x-2x of fair", mp.clamp_to_band(D("500"), D("100")) == D("200.0") and mp.clamp_to_band(D("1"), D("100")) == D("50.0"))
    check("a 1-share trade at a silly price barely moves the reference price", D("100") < mp.reference_after_trade(D("100"), D("2000"), D("1"), D("200"), D("100")) < D("110"))
    check("a big trade resets the reference (inside the band)", mp.reference_after_trade(D("100"), D("150"), D("400"), D("200"), D("100")) == D("150") and mp.reference_after_trade(D("100"), D("9000"), D("400"), D("200"), D("100")) == D("200.0"))
    _inc, _sh = [0.5, 3.0, 12.0, 40.0, 200.0], [10_000] * 5
    _y = mp.solve_target_yield(_inc, _sh, 5_000_000.0)
    _total = sum(min(5000.0, max(1.0, i / _y)) * s for i, s in zip(_inc, _sh))
    check("launch calibration: the solved yield makes the market's total value hit the chosen target", abs(_total - 5_000_000.0) < 1.0 and 0.01 < _y < 1.0, f"y={_y:.4f} total={_total:,.0f}")
    check("launch calibration: a bigger market value means a lower yield", mp.solve_target_yield(_inc, _sh, 8_000_000.0) < _y)
    from decimal import Decimal as _D
    check("calm market: the reference may not move more than the cap from its anchor", mp.limit_drift(_D("130"), _D("100"), _D("0.02")) == _D("102.00") and mp.limit_drift(_D("50"), _D("100"), _D("0.02")) == _D("98.00") and mp.limit_drift(_D("101"), _D("100"), _D("0.02")) == _D("101"))
    from app.services import economic_params_service as _ep
    check("majors: a cross-region (LAN) major is Global-sized, a single-region major is FNCS-sized", _ep.is_lan_region(None) and _ep.is_lan_region("ONSITE") and not _ep.is_lan_region("NAC"))
    from app.models.tournament import TournamentType as _TT
    from app.services import tournament_classification_service as _tc
    _rules = sorted(_tc.DEFAULT_RULES, key=lambda r: r[2])
    def _cls(name):
        for pat, typ, _pri, _d in _rules:
            if pat in name.lower():
                return typ
        return "none"
    check("Last Chance is classified as a qualifier, ahead of the Global rules", _cls("FNCS Global Championship Last Chance - Round 1") == _TT.FNCS_QUALIFIER and _cls("Fortnite Global Championship") == _TT.GLOBAL_CHAMPIONSHIP)
    check("listed price = midpoint, House quotes at the reference (bids below it don't count)", mp.listed_price(D("100"), D("90"), D("110")) == D("100.00") and mp.listed_price(D("100"), D("104"), None) == D("102.00"))
    check("listed price pull is capped at 6%", mp.listed_price(D("100"), D("500"), None) == D("106.00"))
    liq = mp.liquidation_value(100, D("10"), [(D("50"), 40), (D("9"), 30)], D("1000"), D("0.15"), D("0.25"))
    check("sell-everything value: bids capped at the reference, House takes the rest with slippage", abs(liq - (D("400") + D("270") + D("30") * D("10") * D("0.9955"))) < D("0.0001"), str(liq))
    check("a huge position is worth less per share (House slippage at its cap)", mp.liquidation_value(10000, D("10"), [], D("100"), D("0.15"), D("0.25")) == D("75000.00"))
    sh = fair_price_service.shrunk_income
    check("fluke shrinkage: 1 result is mostly the roster median, 30 results mostly its own", abs(sh(1000.0, 1, 100.0) - (1000 / 7 + 100 * 6 / 7)) < 1e-9 and sh(1000.0, 30, 100.0) > 800 and sh(5.0, 0, 100.0) == 0.0)
    nm = rerate_service.news_move
    check("news re-rate: fair x2 moves the reference up (damped), no news changes nothing", 1.5 < nm(50.0, 100.0) < 2.0 and nm(100.0, 100.0) == 1.0 and nm(100.0, 1e9) <= 2.02)
    check("rank steps are ordered", [r for r, _ in season_service.RANKS][0] == "Bronze I" and [r for r, _ in season_service.RANKS][-1] == "Unreal")
    # Names / validation
    db = SessionLocal()
    try:
        ok = lambda n: _raises(lambda: account_service.validate_display_name(db, n)) is None  # noqa: E731
        check("good usernames accepted", ok("jakelopez04") and ok("sweatybanana") and ok("Grape_Fan"))
        check("too short / bad chars / reserved rejected", not ok("ab") and not ok("bad name!") and not ok("admin"))
        check("profanity (incl. leetspeak) rejected", not ok("fuuuck_you") and not ok("sh1thead") and not ok("DickPro"))
        check("innocent look-alikes accepted (grape, peacock)", ok("grapejuice") and ok("peacock77"))
    finally:
        db.close()
    check("weak passwords rejected", _raises(lambda: account_service.validate_password("short1")) is not None
          and _raises(lambda: account_service.validate_password("allletters")) is not None
          and _raises(lambda: account_service.validate_password("Sup3rSecret!")) is None)


def _raises(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return exc
    return None


# =====================================================================================================================
@guarded
def check_auth_flows() -> None:
    section("Registration & login")
    r = register("alice@forecastcheck.dev", "alice_a", terms=False)
    check("registration requires accepting terms", r.status_code == 400, r.text)
    r = register("alice@forecastcheck.dev", "alice_a", password="short")
    check("short password rejected", r.status_code in (400, 422), r.text)
    r = register("alice@forecastcheck.dev", "alice_a")
    check("register OK", r.status_code == 201, r.text)
    token_a = r.json().get("access_token", "")
    check("duplicate email rejected (case-insensitive)", register("ALICE@forecastcheck.dev", "other_name").status_code == 409)
    check("duplicate username rejected (case-insensitive)", register("x@forecastcheck.dev", "ALICE_A").status_code == 400)
    check("no verification email is sent at signup", last_code("alice@forecastcheck.dev") is None)

    me = client.get("/api/v1/auth/me", headers=auth(token_a)).json()
    check("/auth/me returns profile fields", me.get("display_name") == "alice_a" and "email_verified" not in me, str(me))

    w = client.get("/api/v1/wallet/me", headers=auth(token_a)).json()
    start = economic_params_service.DEFAULTS["wallet.starting_balance"][0]
    check("new user got the starting balance", Decimal(str(w["cash_balance"])) == Decimal(start), str(w))

    check("login works (email is case-insensitive)", client.post("/api/v1/auth/login", json={"email": "ALICE@forecastcheck.dev", "password": PW}).status_code == 200)
    bad = client.post("/api/v1/auth/login", json={"email": "alice@forecastcheck.dev", "password": "wrong-pass1"})
    nouser = client.post("/api/v1/auth/login", json={"email": "ghost@forecastcheck.dev", "password": "wrong-pass1"})
    check("wrong password and unknown email give the SAME error", bad.status_code == 401 and nouser.status_code == 401 and bad.json() == nouser.json())

    # lockout
    register("lock@forecastcheck.dev", "lock_me")
    for _ in range(settings.LOGIN_MAX_FAILED_ATTEMPTS):
        client.post("/api/v1/auth/login", json={"email": "lock@forecastcheck.dev", "password": "nope-nope1"})
    r = client.post("/api/v1/auth/login", json={"email": "lock@forecastcheck.dev", "password": PW})
    check(f"account locks after {settings.LOGIN_MAX_FAILED_ATTEMPTS} failures (even with the right password)", r.status_code == 429, r.text)

    check("verification endpoints are gone", client.post("/api/v1/auth/email/verify", json={"code": "000000"}, headers=auth(token_a)).status_code in (404, 405))

    section("Forgot password (emailed code)")
    n_before = len(OUTBOX)
    r = client.post("/api/v1/auth/password-reset/request", json={"email": "alice@forecastcheck.dev"})
    r2 = client.post("/api/v1/auth/password-reset/request", json={"email": "nobody@forecastcheck.dev"})
    check("request returns the same message for real and unknown emails", r.status_code == 200 and r.json() == r2.json())
    check("exactly one email was sent (only for the real account)", len(OUTBOX) == n_before + 1 and OUTBOX[-1]["to"] == "alice@forecastcheck.dev")
    mail = OUTBOX[-1]
    check("email is multipart: has plain text + HTML body and a no-reply footer", bool(mail["html"]) and "no-reply" in mail["text"].lower())
    code = last_code("alice@forecastcheck.dev")
    check("code is 6 digits", bool(code) and len(code) == 6)
    r = client.post("/api/v1/auth/password-reset/confirm", json={"email": "alice@forecastcheck.dev", "code": "123456" if code != "123456" else "654321", "new_password": "NewPass123"})
    check("wrong code rejected", r.status_code == 400)
    r = client.post("/api/v1/auth/password-reset/confirm", json={"email": "alice@forecastcheck.dev", "code": code, "new_password": "weak"})
    check("weak new password rejected (code not burned)", r.status_code in (400, 422))
    time.sleep(1.1)  # token iat has 1-second resolution
    r = client.post("/api/v1/auth/password-reset/confirm", json={"email": "alice@forecastcheck.dev", "code": code, "new_password": "NewPass123"})
    check("correct code resets the password", r.status_code == 200, r.text)
    check("old password no longer works", client.post("/api/v1/auth/login", json={"email": "alice@forecastcheck.dev", "password": PW}).status_code == 401)
    r = client.post("/api/v1/auth/login", json={"email": "alice@forecastcheck.dev", "password": "NewPass123"})
    check("new password works", r.status_code == 200)
    check("tokens issued before the reset are revoked", client.get("/api/v1/auth/me", headers=auth(token_a)).status_code == 401)
    r = client.post("/api/v1/auth/password-reset/confirm", json={"email": "alice@forecastcheck.dev", "code": code, "new_password": "Another123"})
    check("a used code can't be reused", r.status_code == 400)
    # attempt limit
    client.post("/api/v1/auth/password-reset/request", json={"email": "alice@forecastcheck.dev"})
    good = last_code("alice@forecastcheck.dev")
    for i in range(settings.EMAIL_CODE_MAX_ATTEMPTS):
        client.post("/api/v1/auth/password-reset/confirm", json={"email": "alice@forecastcheck.dev", "code": f"{i:06d}" if f"{i:06d}" != good else "999999", "new_password": "Another123"})
    r = client.post("/api/v1/auth/password-reset/confirm", json={"email": "alice@forecastcheck.dev", "code": good, "new_password": "Another123"})
    check(f"code burns after {settings.EMAIL_CODE_MAX_ATTEMPTS} wrong guesses (brute-force protection)", r.status_code == 400)

    # ---- delivery failures: a broken mail provider must not lock people out or void a code they already have ------
    section("Forgot password: delivery failures")
    email_service.RETRY_DELAYS = ()  # no waiting between retries in tests
    real_capture = email_service.send_email
    old_max = settings.EMAIL_CODE_MAX_PER_HOUR
    req = "/api/v1/auth/password-reset/request"
    try:
        register("dora@forecastcheck.dev", "dora_d")
        n = len(OUTBOX)
        r = client.post(req, json={"email": "DORA@forecastcheck.dev"})
        check("request works whatever the letter case", r.status_code == 200 and len(OUTBOX) == n + 1 and OUTBOX[-1]["to"] == "dora@forecastcheck.dev")
        dora_code = last_code("dora@forecastcheck.dev")

        state = {"fail": True, "calls": 0}

        def flaky(to_email, subject, text_body, html_body=None):
            state["calls"] += 1
            return False if state["fail"] else real_capture(to_email, subject, text_body, html_body)

        email_service.send_email = flaky
        settings.EMAIL_CODE_MAX_PER_HOUR = 3  # dora already used 1 -- five failed attempts would blow past this if they counted
        replies = [client.post(req, json={"email": "dora@forecastcheck.dev"}) for _ in range(5)]
        check("failed sends still answer 200 with the same message", all(x.status_code == 200 and x.json() == replies[0].json() for x in replies))
        check("every failed send was attempted", state["calls"] == 5)
        r = client.post("/api/v1/auth/password-reset/confirm", json={"email": "dora@forecastcheck.dev", "code": dora_code, "new_password": "DoraPass123"})
        check("a code delivered earlier still works after later sends failed", r.status_code == 200, r.text)

        state["fail"] = False
        n = len(OUTBOX)
        client.post(req, json={"email": "dora@forecastcheck.dev"})
        check("after failures, a new code is delivered (failed sends don't use up the hourly limit)", len(OUTBOX) == n + 1)
        new_code = last_code("dora@forecastcheck.dev")
        r = client.post("/api/v1/auth/password-reset/confirm", json={"email": "dora@forecastcheck.dev", "code": new_code, "new_password": "DoraPass456"})
        check("and that code resets the password", r.status_code == 200, r.text)

        n = len(OUTBOX)
        r = client.post(req, json={"email": "ghost-user@forecastcheck.dev"})
        check("unknown email: same 200 reply, nothing sent", r.status_code == 200 and len(OUTBOX) == n)

        # the per-IP backstop: only the first N requests from one address send anything; the reply never changes
        from app.core.ip_throttle import password_reset_limiter
        password_reset_limiter.clear()
        old_ip = settings.PASSWORD_RESET_MAX_PER_IP_10MIN
        settings.PASSWORD_RESET_MAX_PER_IP_10MIN = 2
        settings.EMAIL_CODE_MAX_PER_HOUR = 100
        try:
            n = len(OUTBOX)
            outs = [client.post(req, json={"email": "dora@forecastcheck.dev"}) for _ in range(4)]
            check("IP backstop: 4 rapid requests all answer 200 with the same message", all(x.status_code == 200 and x.json() == outs[0].json() for x in outs))
            check("IP backstop: only 2 of them sent an email", len(OUTBOX) == n + 2, f"sent {len(OUTBOX) - n}")
        finally:
            settings.PASSWORD_RESET_MAX_PER_IP_10MIN = old_ip
            password_reset_limiter.clear()

        # old codes are cleaned up; fresh ones are untouched
        from datetime import datetime, timedelta, timezone as _tz
        from app.models.account import EmailCode
        from app.services import auth_code_service
        with SessionLocal() as s:
            dora = s.query(User).filter(User.email == "dora@forecastcheck.dev").first()
            fresh_before = s.query(EmailCode).filter(EmailCode.user_id == dora.id).count()
            s.add(EmailCode(user_id=dora.id, purpose="password_reset", code_hash="x" * 64,
                            expires_at=datetime.now(_tz.utc) - timedelta(days=8), created_at=datetime.now(_tz.utc) - timedelta(days=8)))
            s.commit()
            auth_code_service._LAST_PRUNE = 0.0
            removed = auth_code_service.prune(s)
            s.commit()
            check("prune removes only week-old codes", removed == 1 and s.query(EmailCode).filter(EmailCode.user_id == dora.id).count() == fresh_before, f"removed={removed}")
    finally:
        email_service.send_email = real_capture
        settings.EMAIL_CODE_MAX_PER_HOUR = old_max


@guarded
def check_profile_and_sessions() -> None:
    section("Profile / settings")
    token = client.post("/api/v1/auth/login", json={"email": "alice@forecastcheck.dev", "password": "NewPass123"}).json()["access_token"]
    h = auth(token)
    r = client.get("/api/v1/account/profile", headers=h)
    check("profile loads", r.status_code == 200 and r.json()["display_name"] == "alice_a", r.text)
    r = client.post("/api/v1/account/display-name", json={"display_name": "fuck_off"}, headers=h)
    check("inappropriate username refused", r.status_code == 400)
    r = client.post("/api/v1/account/display-name", json={"display_name": "alice_new"}, headers=h)
    check("username change works", r.status_code == 200 and r.json()["display_name"] == "alice_new", r.text)
    r = client.post("/api/v1/account/display-name", json={"display_name": "alice_new2"}, headers=h)
    check("second change blocked by cooldown", r.status_code == 400 and "again" in r.text.lower(), r.text)
    r = client.post("/api/v1/account/tag", json={"tag": "fcst", "tag_color": "#00C8FF"}, headers=h)
    check("tag saved (uppercased)", r.status_code == 200 and r.json()["tag"] == "FCST", r.text)
    r = client.post("/api/v1/account/tag", json={"tag": "x", "tag_color": "#00C8FF"}, headers=h)
    check("1-character tag refused", r.status_code == 400)
    r = client.post("/api/v1/account/tag", json={"tag": "ABC", "tag_color": "#123456"}, headers=h)
    check("off-palette tag colour refused", r.status_code == 400)

    r = client.post("/api/v1/account/change-password", json={"current_password": "wrong-pass1", "new_password": "Brand New 1"}, headers=h)
    check("change password requires the CURRENT password", r.status_code == 400)
    time.sleep(1.1)
    r = client.post("/api/v1/account/change-password", json={"current_password": "NewPass123", "new_password": "Brand New 1"}, headers=h)
    check("change password works and returns a fresh token", r.status_code == 200 and "access_token" in r.json(), r.text)
    fresh = r.json().get("access_token", "")
    check("old token revoked, fresh token valid", client.get("/api/v1/auth/me", headers=h).status_code == 401 and client.get("/api/v1/auth/me", headers=auth(fresh)).status_code == 200)

    # email change
    h = auth(fresh)
    r = client.post("/api/v1/account/email/request-change", json={"new_email": "alice2@forecastcheck.dev", "password": "Brand New 1"}, headers=h)
    check("email change code requested", r.status_code == 200, r.text)
    code = last_code("alice2@forecastcheck.dev")
    r = client.post("/api/v1/account/email/confirm-change", json={"code": code}, headers=h)
    check("email change confirmed with code sent to NEW address", r.status_code == 200 and r.json()["email"] == "alice2@forecastcheck.dev", r.text)

    section("Sessions / analytics tracking")
    r = client.post("/api/v1/auth/heartbeat", headers=h)
    check("heartbeat accepted", r.status_code == 200)
    db = SessionLocal()
    try:
        u = db.query(User).filter(User.email == "alice2@forecastcheck.dev").one()
        n = db.query(UserSession).filter(UserSession.user_id == u.id).count()
        check("login/register/heartbeat created session rows", n >= 1, f"sessions={n}")
        check("last_login_at / login_count recorded", u.last_login_at is not None and (u.login_count or 0) >= 2, f"count={u.login_count}")
    finally:
        db.close()
    r = client.get("/api/v1/account/sessions", headers=h)
    check("recent sessions endpoint works", r.status_code == 200 and len(r.json()) >= 1)


# =====================================================================================================================
@guarded
def check_trading_and_dividends() -> dict:
    section("Trading")
    ctx: dict = {}
    db = SessionLocal()
    try:
        book_registry.reset_book_cache()
        house = house_account.get_or_create_house_user(db)
        db.commit()  # SQLite allows one writer: never hold an open write transaction while calling the API

        def mk(email: str, name: str):
            r = register(email, name)
            return db.query(User).filter(User.email == email).one()

        alice, bob, carl = mk("t_alice@forecastcheck.dev", "t_alice"), mk("t_bob@forecastcheck.dev", "t_bob"), mk("t_carl@forecastcheck.dev", "t_carl")
        ctx.update(alice=alice.id, bob=bob.id, carl=carl.id)
        player = player_service.create_player(db, gamertag="CheckPro", total_shares_outstanding=1000, ipo_price=Decimal("10.0000"), power_rating=70)
        db.commit()
        ctx["player"] = player.id

        a0 = wallet_service.get_or_create_wallet(db, alice.id).cash_balance
        o = order_service.place_quick_order(db, alice.id, player.id, OrderSide.BUY, 10)
        db.commit()
        check("quick buy fills", o.status.value == "filled", o.status.value)
        pos = db.query(Position).filter(Position.user_id == alice.id, Position.player_id == player.id).one()
        check("buyer holds 10 shares", pos.quantity == 10)
        a1 = wallet_service.get_or_create_wallet(db, alice.id).cash_balance
        check("buyer's cash dropped (price + fee)", a1 < a0, f"{a0} -> {a1}")
        fees = db.query(LedgerEntry).join(Wallet, Wallet.id == LedgerEntry.wallet_id).filter(Wallet.user_id == alice.id, LedgerEntry.entry_type == LedgerEntryType.FEE).count()
        check("a transaction fee was charged and logged", fees >= 1)

        total = db.query(Position).filter(Position.player_id == player.id).with_entities(Position.quantity).all()
        check("share conservation: positions sum to total shares outstanding", sum(q for (q,) in total) == 1000, str(sum(q for (q,) in total)))

        # ledger reconciliation for test users: running balance == sum of signed entries
        for label, uid in (("alice", alice.id), ("bob", bob.id)):
            wal = wallet_service.get_or_create_wallet(db, uid)
            s = sum((e.amount for e in db.query(LedgerEntry).filter(LedgerEntry.wallet_id == wal.id).all()), Decimal("0"))
            check(f"{label}: wallet cash == sum of ledger entries", s == wal.cash_balance, f"ledger={s} cash={wal.cash_balance}")
        ctx["alice_before_dividend"] = wallet_service.get_or_create_wallet(db, alice.id).cash_balance
    finally:
        db.close()

    section("Tournament -> dividends")
    db = SessionLocal()
    try:
        time.sleep(1.2)
        start = datetime.now(timezone.utc)  # RECORD DATE: Alice already holds 10; Bob does not yet.
        time.sleep(1.2)
        order_service.place_quick_order(db, ctx["bob"], ctx["player"], OrderSide.BUY, 5)  # Bob buys AFTER the start
        db.commit()
        t = tournament_service.create_tournament(db, name="System Check Cash Cup", tournament_type=TournamentType.CASH_CUP, prize_pool=Decimal("10000.00"), start_time=start)
        db.commit()
        tournament_service.upsert_placement_result(db, t.id, ctx["player"], placement=1, prize_won=Decimal("1000.00"))
        db.commit()
        payouts = tournament_service.finalize_tournament(db, t.id)
        db.commit()
        check("finalize created one payout", len(payouts) == 1)
        rerated = db.query(PriceSnapshot).filter(PriceSnapshot.player_id == ctx["player"], PriceSnapshot.volume == 0, PriceSnapshot.recorded_at >= start).count()
        check("finalizing re-rates the participant's price at once (a no-trade price point toward the new fair value)", rerated == 1, f"{rerated} re-rate points")
        db.expire_all()
        p = db.query(DividendPayout).filter(DividendPayout.tournament_id == t.id).one()
        check("payout reached COMPLETED automatically (no worker/Redis needed)", p.status == DividendPayoutStatus.COMPLETED, p.status.value)
        trn = db.get(Tournament, t.id)
        check("tournament moved to FINALIZED", trn.status == TournamentStatus.FINALIZED, trn.status.value)

        items = db.query(DividendLineItem).filter(DividendLineItem.payout_id == p.id).all()
        by_user = {i.user_id: i for i in items}
        per_share = (p.total_pool_amount - p.platform_fee_amount) / Decimal(p.shares_outstanding_snapshot)
        a = by_user.get(ctx["alice"])
        check("holder at record date (Alice, 10 shares) was paid exactly 10 x per-share", a is not None and a.amount_paid == (per_share * 10).quantize(Decimal("0.01")), f"{a.amount_paid if a else None} vs {(per_share*10)}")
        check("buyer AFTER the start (Bob) earned nothing from this tournament", ctx["bob"] not in by_user)
        check("conservation: line items + platform fee == pool", sum((i.amount_paid for i in items), Decimal("0")) + p.platform_fee_amount == p.total_pool_amount, f"{sum(i.amount_paid for i in items)} + {p.platform_fee_amount} vs {p.total_pool_amount}")
        check("every payout line has a wallet ledger entry", all(i.ledger_entry_id is not None for i in items))
        after = wallet_service.get_or_create_wallet(db, ctx["alice"]).cash_balance
        check("Alice's wallet increased by exactly her dividend", after - ctx["alice_before_dividend"] == a.amount_paid, f"{after - ctx['alice_before_dividend']} vs {a.amount_paid}")

        before = wallet_service.get_or_create_wallet(db, ctx["alice"]).cash_balance
        from app.services import dividend_service
        dividend_service.process_payout(db, p.id)
        db.commit()
        check("re-processing a COMPLETED payout pays nobody twice", wallet_service.get_or_create_wallet(db, ctx["alice"]).cash_balance == before)

        # Stuck-payout sweeper (simulates REDIS enabled + no worker, or a crash)
        t2 = tournament_service.create_tournament(db, name="System Check Cash Cup 2", tournament_type=TournamentType.CASH_CUP, prize_pool=Decimal("5000.00"), start_time=datetime.now(timezone.utc) - timedelta(days=1))
        db.commit()
        pl2 = player_service.create_player(db, gamertag="CheckPro2", total_shares_outstanding=500, ipo_price=Decimal("8.0000"))
        db.commit()
        pr2 = DividendPayout(id=uuid.uuid4(), tournament_id=t2.id, player_id=pl2.id, total_pool_amount=Decimal("500.00"), shares_outstanding_snapshot=500, status=DividendPayoutStatus.PENDING)
        db.add(pr2)
        db.commit()
        n = maintenance_service.sweep_pending_payouts(db)
        db.expire_all()
        check("maintenance sweeper pays a payout stuck in PENDING", n >= 1 and db.get(DividendPayout, pr2.id).status == DividendPayoutStatus.COMPLETED)
        check("...and finalizes its tournament", db.get(Tournament, t2.id).status == TournamentStatus.FINALIZED)
    finally:
        db.close()
    return ctx


@guarded
def check_treasury() -> None:
    section("Treasury")
    db = SessionLocal()
    try:
        u = db.query(User).filter(User.email == "t_carl@forecastcheck.dev").one()
        h = treasury_service.purchase(db, u.id, Decimal("1000.00"))
        db.commit()
        nw = portfolio_service.compute_net_worths(db, [u.id])[u.id]
        check("net worth counts treasury holdings", nw["treasury"] >= Decimal("1000.00"), str(nw))
        h = db.get(TreasuryHolding, h.id)
        h.last_accrued_at = datetime.now(timezone.utc) - timedelta(days=3, hours=1)
        db.commit()
        n = treasury_service.accrue_due_holdings(db)
        db.commit()
        h = db.get(TreasuryHolding, h.id)
        check("catch-up accrual credited ~3 days of interest without any cron", n >= 1 and h.accrued_interest > 0, f"accrued={h.accrued_interest}")
        n2 = treasury_service.accrue_due_holdings(db)
        db.commit()
        check("running it again immediately accrues nothing more (idempotent)", n2 == 0, str(n2))
    finally:
        db.close()


@guarded
def check_seasons_stats(ctx: dict) -> None:
    section("Seasons / leaderboards")
    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        s = season_service.create_season(db, "Check Season", now - timedelta(days=1), now + timedelta(days=30), activate=True)
        db.commit()
        check("season activated with entries for everyone", db.query(SeasonEntry).filter(SeasonEntry.season_id == s.id).count() >= 3)
        rows = season_service.season_standings(db, s)
        check("everyone starts the season at 0 SP, Bronze I", all(r["season_points"] == 0 and r["rank_tier"] == "Bronze I" for r in rows if abs(r["return_pct"]) < 1e-9) and len(rows) >= 3)

        # give Carl a gain: admin-style deposit raises net worth => positive return
        wallet_service.deposit(db, ctx["carl"], Decimal("15000.00"), memo="check: gain")
        db.commit()
        portfolio_service.clear_cache()
        rows = {r["user_id"]: r for r in season_service.season_standings(db, s)}
        db.commit()
        c = rows[ctx["carl"]]
        check("a gain earns Seasonal Points", c["season_points"] > 0 and c["return_pct"] > 0, str(c))
        wallet_service.withdraw(db, ctx["carl"], Decimal("30000.00"), memo="check: loss")
        db.commit()
        portfolio_service.clear_cache()
        rows = {r["user_id"]: r for r in season_service.season_standings(db, s)}
        check("losing money drops SP back to 0 (never negative)", rows[ctx["carl"]]["season_points"] == 0 and rows[ctx["carl"]]["return_pct"] < 0)

        db.commit()
        check("the seasonal leaderboard endpoint is gone (one leaderboard only)", client.get("/api/v1/leaderboard/seasonal").status_code == 404)
        r = client.get("/api/v1/leaderboard")
        check("GET /leaderboard works", r.status_code == 200 and len(r.json()) >= 3)
        board = leaderboard_service.compute_leaderboard(db, 50)
        check("all-time board sorted by net worth", all(board[i]["portfolio_value"] >= board[i + 1]["portfolio_value"] for i in range(len(board) - 1)))
        check("House account is excluded from leaderboards", all(b["display_name"] != "House Liquidity Account" for b in board))

        n = stats_service.snapshot_all(db)
        stats_service.snapshot_all(db)
        db.commit()
        check("daily snapshots are one row per user per day (upsert)", db.query(PortfolioSnapshot).count() == n, f"rows={db.query(PortfolioSnapshot).count()} users={n}")

        # fabricate yesterday for Carl to exercise best/worst day
        yday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        snap = db.query(PortfolioSnapshot).filter(PortfolioSnapshot.user_id == ctx["carl"]).one()
        db.add(PortfolioSnapshot(id=uuid.uuid4(), user_id=ctx["carl"], day=yday, net_worth=snap.net_worth + Decimal("5000"), cash=snap.cash, holdings_value=snap.holdings_value))
        db.commit()

        section("Lifetime stats")
        carl = db.get(User, ctx["carl"])
        st = stats_service.user_stats(db, carl)
        check("stats: total change = net worth - contributed capital", abs(st["total_change"] - (st["net_worth"] - st["contributed_capital"])) < 0.01)
        check("stats: trading earnings identity (change - dividends - interest + fees)", abs(st["trading_earnings"] - (st["total_change"] - st["dividend_earnings"] - st["interest_earnings"] + st["fees_paid"])) < 0.01)
        check("stats: worst day detected from snapshots", st["worst_day"] is not None and st["worst_day"]["change"] < 0, str(st["worst_day"]))
        alice = db.get(User, ctx["alice"])
        sa = stats_service.user_stats(db, alice)
        check("stats: Alice shows 1 buy trade, a biggest trade, and a dividend", sa["total_trades"] >= 1 and sa["biggest_trade"] is not None and sa["dividend_earnings"] > 0, f"trades={sa['total_trades']} div={sa['dividend_earnings']}")
        check("stats: fees paid recorded", sa["fees_paid"] > 0)
        db.commit()
        r = client.post("/api/v1/auth/login", json={"email": "t_alice@forecastcheck.dev", "password": PW})
        r = client.get("/api/v1/stats/me", headers=auth(r.json()["access_token"]))
        check("GET /stats/me works", r.status_code == 200 and "net_worth" in r.json(), r.text[:200])

        # Account activity feed (Portfolio page "Activity")
        hdr = auth(client.post("/api/v1/auth/login", json={"email": "t_alice@forecastcheck.dev", "password": PW}).json()["access_token"])
        r = client.get("/api/v1/wallet/activity?limit=100", headers=hdr)
        feed = r.json() if r.status_code == 200 else {"items": []}
        types = [i["type"] for i in feed["items"]]
        check("activity feed loads", r.status_code == 200 and feed.get("total", 0) >= 3, r.text[:200])
        check("activity feed has the starting deposit, a buy, a fee and the dividend", all(t in types for t in ("deposit", "buy", "fee", "dividend")), str(types))
        buy = next((i for i in feed["items"] if i["type"] == "buy"), None)
        check("buy row names the player with quantity and price", buy is not None and buy["gamertag"] and buy["quantity"] == 10 and buy["price"] is not None, str(buy))
        div = next((i for i in feed["items"] if i["type"] == "dividend"), None)
        check("dividend row names the player and tournament", div is not None and div["gamertag"] and "System Check" in div["detail"], str(div))
        check("hold/release bookkeeping rows are hidden", not any(t in ("order_hold", "order_release") for t in types))
        ats = [i["at"] for i in feed["items"]]
        check("activity is newest first", ats == sorted(ats, reverse=True))
        r2 = client.get("/api/v1/wallet/activity?kind=dividends", headers=hdr).json()
        check("filter: dividends only", r2["items"] and all(i["type"] == "dividend" for i in r2["items"]))
        r3 = client.get("/api/v1/wallet/activity?limit=2&offset=0", headers=hdr).json()
        check("pagination: next_offset set when more rows exist", len(r3["items"]) == 2 and r3["next_offset"] == 2)

        section("Season rollover")
        n_final = season_service.finalize_season(db, s)
        db.commit()
        check("finalize stores final points/rank/position", n_final >= 3 and db.query(SeasonEntry).filter(SeasonEntry.season_id == s.id, SeasonEntry.final_rank.isnot(None)).count() == n_final)
        check("season is closed after finalize", season_service.get_active_season(db) is None)
        hist = season_service.user_season_history(db, ctx["alice"])
        check("history shows the finished season", len(hist) == 1 and hist[0]["name"] == "Check Season")
        actions = None
        s2 = season_service.create_season(db, "Next Season", now - timedelta(hours=1), now + timedelta(days=60))
        db.commit()
        actions = season_service.run_rollover(db)
        db.commit()
        check("rollover auto-activates the scheduled season whose window has begun", any("activated" in a for a in actions) and season_service.get_active_season(db).name == "Next Season", str(actions))
        db.query(SeasonEntry).count()
        nrows = season_service.season_standings(db, season_service.get_active_season(db))
        check("new season: everyone back to 0 SP", all(r["season_points"] == 0 for r in nrows if abs(r["return_pct"]) < 1e-6))
    finally:
        db.close()


@guarded
def check_analytics_and_delete() -> None:
    section("Analytics report")
    db = SessionLocal()
    try:
        rows = analytics_service.user_table(db)
        check("user table lists real users only (no House, no bots)", len(rows) >= 4 and all("system.forecast" not in r["email"] for r in rows), str(len(rows)))
        k = analytics_service.kpis(db, rows)
        check("KPIs computed", k["total_users"] == len(rows) and "active_24h" in k and k["signups_24h"] >= 1, str({x: k[x] for x in ('total_users', 'signups_24h', 'active_24h')}))
        check("trade counts reach the report", any(r["trades"] > 0 for r in rows))
        db.rollback()
    finally:
        db.close()

    section("Account deletion")
    db = SessionLocal()
    try:
        r = register("del@forecastcheck.dev", "delete_me")
        tok = r.json()["access_token"]
        r = client.post("/api/v1/account/delete", json={"password": PW, "confirm": "nope"}, headers=auth(tok))
        check("delete needs the DELETE confirmation", r.status_code == 400)
        r = client.post("/api/v1/account/delete", json={"password": "wrong-pass1", "confirm": "DELETE"}, headers=auth(tok))
        check("delete needs the right password", r.status_code == 400)
        r = client.post("/api/v1/account/delete", json={"password": PW, "confirm": "DELETE"}, headers=auth(tok))
        check("account deleted", r.status_code == 200, r.text)
        check("deleted account can't log in", client.post("/api/v1/auth/login", json={"email": "del@forecastcheck.dev", "password": PW}).status_code in (401, 403))
        check("deleted token rejected", client.get("/api/v1/auth/me", headers=auth(tok)).status_code == 401)
        check("username freed for reuse? (deleted names are anonymised)", register("del2@forecastcheck.dev", "delete_me").status_code == 201)
    finally:
        db.close()


@guarded
def check_book_price_and_retention(ctx: dict) -> None:
    section("Order book -> listed price / retention / calendar")
    if not ctx:
        check("trading context available", False)
        return
    db = SessionLocal()
    try:
        book_registry.reset_book_cache()
        player = player_service.create_player(db, gamertag="BookPro", total_shares_outstanding=1000, ipo_price=Decimal("10.0000"), power_rating=60)
        db.commit()
        pid = player.id
        r = client.get(f"/api/v1/markets/{pid}")
        check("an untraded player lists at its IPO price", r.status_code == 200 and Decimal(str(r.json()["last_price"])) == Decimal("10"), r.text)
        o = order_service.place_limit_order(db, ctx["carl"], pid, OrderSide.BUY, Decimal("12.00"), 12)  # $144 of resting demand above the price
        db.commit()
        from app.core import ttl_cache as _tc  # the API caches a player's page for a few seconds; this check changed the book directly
        _tc.clear()
        r = client.get(f"/api/v1/markets/{pid}")
        with_bid = Decimal(str(r.json()["last_price"]))
        check("a resting bid above the price lifts the listed price a little, never past the bid", Decimal("10") < with_bid < Decimal("12"), r.text)
        listing = client.get("/api/v1/markets?search=BookPro").json()["items"]
        check("the market list shows the same listed price", listing and Decimal(str(listing[0]["last_price"])) == with_bid, str(listing))
        book = client.get(f"/api/v1/markets/{pid}/book").json()
        check("order-book endpoint lists the resting bid", book["bids"] and Decimal(str(book["bids"][0]["price"])) == Decimal("12") and book["bids"][0]["quantity"] == 12, str(book))
        tiny = order_service.place_limit_order(db, ctx["carl"], pid, OrderSide.BUY, Decimal("13.00"), 1)  # $13: too small to move the price
        db.commit()
        r = client.get(f"/api/v1/markets/{pid}")
        check("a dust-sized extra bid barely moves the listed price", abs(Decimal(str(r.json()["last_price"])) - with_bid) <= Decimal("0.05"), r.text)
        order_service.cancel_order(db, ctx["carl"], o.id)
        order_service.cancel_order(db, ctx["carl"], tiny.id)
        db.commit()
        _tc.clear()
        r = client.get(f"/api/v1/markets/{pid}")
        check("cancelling the bids leaves the price where it was", Decimal(str(r.json()["last_price"])) == Decimal("10"), r.text)
        m = r.json()
        check("market data carries a buy and a sell price (buy >= sell)", "buy_price" in m and "sell_price" in m and Decimal(str(m["buy_price"])) >= Decimal(str(m["sell_price"])) > 0, str(m))
        from app.services.exceptions import usd as _usd
        check("money in messages rounds to the cent", _usd("1234.5678901234") == "$1,234.57" and _usd(5) == "$5.00")
        qb = client.get(f"/api/v1/markets/{pid}/quote?side=buy&quantity=3").json()
        qs = client.get(f"/api/v1/markets/{pid}/quote?side=sell&quantity=3").json()
        check("quick-order quote: buy total = shares + fee, sell total = shares - fee, all to the cent",
              qb.get("feasible") and qs.get("feasible")
              and Decimal(str(qb["total"])) == Decimal(str(qb["subtotal"])) + Decimal(str(qb["fee"]))
              and Decimal(str(qs["total"])) == Decimal(str(qs["subtotal"])) - Decimal(str(qs["fee"]))
              and Decimal(str(qb["total"])) > Decimal(str(qs["total"]))
              and Decimal(str(qb["total"])) == Decimal(str(qb["total"])).quantize(Decimal("0.01")), str(qb) + str(qs))
        # Listed price = last real trade, kept between the Sell and Buy prices
        from app.models.player import PriceSnapshot as _PS
        from app.services import valuation_service as _vs
        snap = _PS(id=uuid.uuid4(), player_id=pid, price=Decimal("15"), volume=1)
        db.add(snap)
        db.commit()
        _vs._LAST_TRADE_CACHE["at"] = 0.0
        _tc.clear()
        m2 = client.get(f"/api/v1/markets/{pid}").json()
        check("a last trade above the Buy price lists at the Buy price", Decimal(str(m2["last_price"])) == Decimal(str(m2["buy_price"])), str(m2))
        snap.price = Decimal("0.60")
        db.commit()
        _vs._LAST_TRADE_CACHE["at"] = 0.0
        _tc.clear()
        m3 = client.get(f"/api/v1/markets/{pid}").json()
        check("a last trade below the Sell price lists at the Sell price", Decimal(str(m3["last_price"])) == Decimal(str(m3["sell_price"])), str(m3))
        db.delete(snap)
        db.commit()
        _vs._LAST_TRADE_CACHE["at"] = 0.0
        _tc.clear()
        from app.engine import market_policy as _mp
        check("the minimum share price is $0.50", _mp.MIN_PRICE == Decimal("0.50"))

        # Self-trade block / price band (alice holds shares of the earlier trading-context player)
        from app.services.exceptions import HouseCapacityError, NoLiquidityError, PriceOutOfBandError, SelfTradeError
        check("'House can't buy/sell that many' is a clean liquidity error", issubclass(HouseCapacityError, NoLiquidityError))
        listed_ctx = Decimal(str(client.get(f"/api/v1/markets/{ctx['player']}").json()["last_price"]))
        sell_o = None
        try:
            sell_o = order_service.place_limit_order(db, ctx["alice"], ctx["player"], OrderSide.SELL, (listed_ctx * Decimal("1.05")).quantize(Decimal("0.01")), 1)
            db.commit()
        except PriceOutOfBandError as exc:
            db.rollback()
            check("a limit price outside the fair-value band is refused with the allowed range", "must be between" in str(exc), str(exc))
        if sell_o is not None:
            err = _raises(lambda: order_service.place_limit_order(db, ctx["alice"], ctx["player"], OrderSide.BUY, (listed_ctx * Decimal("1.10")).quantize(Decimal("0.01")), 1))
            db.rollback()
            check("an order that would trade against your own resting order is refused", isinstance(err, (SelfTradeError, PriceOutOfBandError)), repr(err))
            order_service.cancel_order(db, ctx["alice"], sell_o.id)
            db.commit()

        # Retention: old bot-vs-bot trades go, human trades stay
        from app.models.order import Trade
        old = datetime.now(timezone.utc) - timedelta(days=30)
        bot_t = Trade(id=uuid.uuid4(), player_id=pid, price=Decimal("10"), quantity=1, buyer_user_id=ctx["alice"], seller_user_id=ctx["bob"], buyer_is_bot=True, seller_is_bot=True, executed_at=old)
        human_t = Trade(id=uuid.uuid4(), player_id=pid, price=Decimal("10"), quantity=1, buyer_user_id=ctx["alice"], seller_user_id=ctx["bob"], buyer_is_bot=False, seller_is_bot=True, executed_at=old)
        bot_id, human_id = bot_t.id, human_t.id
        db.add_all([bot_t, human_t])
        db.commit()
        out = retention_service.run_retention(db, force=True)
        db.expire_all()
        check("retention ran without error", isinstance(out, dict) and "skipped" not in out, str(out))
        check("old bot-vs-bot trade pruned", db.get(Trade, bot_id) is None)
        check("old trade involving a human kept", db.get(Trade, human_id) is not None)
    finally:
        db.close()

    # Announced-but-untracked events endpoint is public and never errors, even with no Osirion key / network
    r = client.get("/api/v1/tournaments/announced")
    check("announced-events endpoint answers (list)", r.status_code == 200 and isinstance(r.json(), list), r.text[:200])


@guarded
def check_bots() -> None:
    section("Bots")
    import random
    db = SessionLocal()
    try:
        economic_params_service.set_param(db, "bots.population_size", Decimal("12"))
        db.commit()
        bot_trading_service.reset_caches()
        res = bot_trading_service.run_bot_tick(db, random.Random(7))
        db.commit()
        res2 = bot_trading_service.run_bot_tick(db, random.Random(8))  # second tick: cached players / history / bot state
        db.commit()
        check("second bot tick (cached path) ran", res2["population"] >= 12, str(res2))
        from app.models.bot import BotProfile
        n = db.query(BotProfile).count()
        check("bot tick ran and created the bot population", n >= 12, f"bots={n} result={res}")
        names = [u.display_name for u in db.query(User).filter(User.id.in_(db.query(BotProfile.user_id))).all()]
        check("bot usernames look human (no 'Bot #' names, all unique)", not any("Bot #" in x for x in names) and len(set(n.lower() for n in names)) == len(names), str(names[:6]))
        valid = all(account_service.NAME_RE.match(x) for x in names)
        check("bot usernames satisfy the site's username rules", valid, str([x for x in names if not account_service.NAME_RE.match(x)][:5]))
        from app.services import portfolio_service
        portfolio_service.clear_cache()  # net worths are memoised for a few seconds; earlier checks filled the cache
        board = leaderboard_service.compute_leaderboard(db, 100)
        bot_names = set(names)
        check("leaderboard lists real users only (no bots, no House)", all(b["display_name"] not in bot_names for b in board) and all(b["display_name"] != "House Liquidity Account" for b in board))
    finally:
        db.close()


@guarded
def check_investor_profile(ctx: dict) -> None:
    section("Investor profile (public popup)")
    if not ctx:
        check("trading context available", False)
        return
    from app.core import ttl_cache
    from app.models.bot import BotProfile
    from app.services.house_account import get_or_create_house_user

    db = SessionLocal()
    try:
        ttl_cache.clear()
        portfolio_service.clear_cache()
        r = client.get(f"/api/v1/leaderboard/{ctx['alice']}?hours=0")  # no login: the leaderboard is public
        d = r.json() if r.status_code == 200 else {}
        check("a public profile loads without logging in", r.status_code == 200 and d.get("display_name"), r.text[:200])
        check("it shows rank, net worth, cash and shares value", all(k in d for k in ("rank", "investors", "net_worth", "cash", "shares_value")) and d.get("rank", 0) >= 1, str(d)[:200])
        check("net worth = cash + shares + treasury", abs(d.get("net_worth", 0) - (d.get("cash", 0) + d.get("shares_value", 0) + d.get("treasury_value", 0))) < 0.02, str({k: d.get(k) for k in ("net_worth", "cash", "shares_value", "treasury_value")}))
        mine = next((h for h in d.get("holdings", []) if h["shares"] == 10), None)
        check("it lists what they hold, with shares, price and value", mine is not None and mine["gamertag"] and mine["price"] > 0 and mine["value"] > 0, str(d.get("holdings"))[:200])
        st = stats_service.user_stats(db, db.get(User, ctx["alice"]))
        check("dividends and fees match the owner's own stats page", abs(d.get("dividend_earnings", -1) - st["dividend_earnings"]) < 0.01 and abs(d.get("fees_paid", -1) - st["fees_paid"]) < 0.01 and d.get("dividend_earnings", 0) > 0, f"{d.get('dividend_earnings')} vs {st['dividend_earnings']}; {d.get('fees_paid')} vs {st['fees_paid']}")
        pts = d.get("points", [])
        check("the value chart has points and ends at the net worth", len(pts) >= 2 and abs(pts[-1]["net_worth"] - d["net_worth"]) < 0.05, str(pts[-2:]))
        r2 = client.get(f"/api/v1/leaderboard/{ctx['alice']}?hours=24").json()
        check("a shorter range still works and ends at the same net worth", len(r2.get("points", [])) >= 1 and abs(r2["points"][-1]["net_worth"] - d["net_worth"]) < 0.05)
        private = ("email", "orders", "trades", "activity", "password", "average_cost", "held_balance")
        check("nothing private leaks (no email, orders, trades, activity or cost basis)", not any(k in d for k in private) and not any(k in h for h in d.get("holdings", []) for k in private), str(list(d.keys())))
        check("an unknown investor is a 404", client.get(f"/api/v1/leaderboard/{uuid.uuid4()}").status_code == 404)
        house = get_or_create_house_user(db)
        check("the House account can't be looked up", client.get(f"/api/v1/leaderboard/{house.id}").status_code == 404)
        bot = db.query(BotProfile).first()
        if bot is not None:
            check("a bot trader can't be looked up", client.get(f"/api/v1/leaderboard/{bot.user_id}").status_code == 404)
        check("a silly range is refused", client.get(f"/api/v1/leaderboard/{ctx['alice']}?hours=999999").status_code == 422)
        check("something that is not a user id is a 404", client.get("/api/v1/leaderboard/not-an-id").status_code == 404)
        check("the plain leaderboard still works next to it", client.get("/api/v1/leaderboard").status_code == 200)
    finally:
        db.close()


@guarded
def check_tournament_rework(ctx: dict) -> None:
    section("Tournament rework (top-10 Arenas, $150k qualifiers, set-lobby tracking, open rounds, edit order price)")
    from types import SimpleNamespace

    from app.models.notification import Notification
    from app.models.order import Order, OrderStatus
    from app.services import dividend_service, notification_service, open_rounds_service, osirion_service
    from app.services.exceptions import OrderNotCancellableError, OrderNotFoundError, ServiceError

    db = SessionLocal()
    try:
        # ---- payouts
        check("the qualifier pool defaults to $150,000", economic_params_service.get_param(db, "dividend.qualifier_pool") == Decimal("150000"))
        arenas = tournament_service.create_tournament(db, "Arenas Cash Cup - Nov 14, 2026", TournamentType.CASH_CUP, region=None)
        ctx_a = dividend_service.PoolContext(db, arenas)
        db.commit()
        place = lambda p: SimpleNamespace(placement=p, prize_won=None, raw_stats=None)  # noqa: E731
        paid = [ctx_a.pool_for(place(p), 100) for p in range(1, 101)]
        check("the Arenas Cash Cup pays only its top 10 places", ctx_a.paid_places == 10 and all(x > 0 for x in paid[:10]) and all(x == 0 for x in paid[10:]), str([str(x) for x in paid[8:13]]))
        check("...and the top 10 add up to the whole pool", abs(sum(paid) - ctx_a.effective_prize_pool) <= Decimal("1"), f"{sum(paid)} vs {ctx_a.effective_prize_pool}")
        other = tournament_service.create_tournament(db, "Reload Cash Cup - Nov 14, 2026", TournamentType.CASH_CUP, region=None)
        ctx_o = dividend_service.PoolContext(db, other)
        check("other cash cups still pay the whole field", ctx_o.paid_places is None and ctx_o.pool_for(place(40), 100) > 0)
        qual = tournament_service.create_tournament(db, "FNCS Solo Reload Heats", TournamentType.FNCS_QUALIFIER, region=None)
        ctx_q = dividend_service.PoolContext(db, qual)
        check("a qualifier's pool is $150,000", ctx_q.effective_prize_pool == Decimal("150000") * economic_params_service.get_region_multiplier(db, None), str(ctx_q.effective_prize_pool))
        db.commit()

        # ---- notification back-dating (retroactive dividends show as of the day they were earned)
        if ctx:
            when = datetime.now(timezone.utc) - timedelta(days=7)
            notification_service.notify(db, ctx["alice"], "dividend", "back-dated", "x", created_at=when)
            db.commit()
            n = db.query(Notification).filter(Notification.user_id == ctx["alice"], Notification.title == "back-dated").one_or_none()
            nat = n.created_at if n is not None and n.created_at.tzinfo else (n.created_at.replace(tzinfo=timezone.utc) if n is not None else None)
            check("a notification can be dated in the past", nat is not None and abs((nat - when).total_seconds()) < 5, str(nat))

        # ---- tracking policy on synthetic Osirion windows
        base = datetime.now(timezone.utc) + timedelta(days=3)

        def win(name, cash=False, zb=False, regions=("NAC",), event="E1", hours=0, top=0):
            return osirion_service.AvailableWindow(
                event_id=event, event_window_id=f"{event}-w{name}", round=0, leaderboard_event_id=f"lb-{event}", leaderboard_event_window_id=f"lw-{name}",
                is_main=True, begin_time=base + timedelta(hours=hours), end_time=base + timedelta(hours=hours + 3), display_name=name,
                regions=list(regions), has_cash_payout=cash, top_cash_amount=Decimal(top), is_zero_build=zb, event_group="",
            )

        wins = [
            win("FNCS Solo Reload Finals", event="R"), win("FNCS Solo Reload Heats Session 1", event="R", hours=-30),
            win("FNCS Solo Reload Last Chance Qualifier Session 2", event="R", hours=-20), win("FNCS Solo Reload Open Round 1", event="R", hours=-60),
            win("FNCS Solo Reload ZB Heats", zb=True, event="Z"), win("Arenas Cash Cup", cash=True, event="A", hours=200, top=2000),
        ]
        planned, skips = osirion_service.plan_windows(db, wins, check_lobby=lambda w: True)
        got = {p.window.display_name: p.tournament_type for p in planned}
        check("FNCS Solo Reload Finals is tracked as FNCS Finals (even before cash is published)", got.get("FNCS Solo Reload Finals") == TournamentType.FNCS_FINALS, str(got))
        check("Reload Heats and Last Chance are FNCS Qualifiers", got.get("FNCS Solo Reload Heats Session 1") == TournamentType.FNCS_QUALIFIER and got.get("FNCS Solo Reload Last Chance Qualifier Session 2") == TournamentType.FNCS_QUALIFIER, str(got))
        check("the Arenas Cash Cup is no longer tracked", "Arenas Cash Cup" not in got, str(got))
        check("open rounds and Zero Build are never tracked", "FNCS Solo Reload Open Round 1" not in got and "FNCS Solo Reload ZB Heats" not in got and skips.get("open_round") == 1 and skips.get("zero_build") == 1, f"{got} {skips}")
        planned2, skips2 = osirion_service.plan_windows(db, wins, check_lobby=lambda w: False)
        got2 = {p.window.display_name for p in planned2}
        check("a qualifier that is not a set lobby is skipped", "FNCS Solo Reload Heats Session 1" not in got2 and skips2.get("not_set_lobby") == 2 and "FNCS Solo Reload Finals" in got2, f"{got2} {skips2}")

        # ---- open rounds endpoints (no Osirion key here: empty, never an error)
        ttl_cache_clear = __import__("app.core.ttl_cache", fromlist=["clear"]).clear
        ttl_cache_clear()
        r = client.get("/api/v1/tournaments/open-rounds")
        check("open-rounds list answers (a list)", r.status_code == 200 and isinstance(r.json(), list), r.text[:200])
        check("an unknown open round is a 404", client.get("/api/v1/tournaments/open-rounds/entries?leaderboard_event_id=x&leaderboard_event_window_id=y").status_code == 404)
        check("one-letter player search is refused", client.get("/api/v1/tournaments/open-rounds/search?q=a").status_code == 422)
        rs = client.get("/api/v1/tournaments/open-rounds/search?q=zzzz")
        check("player search answers with no matches", rs.status_code == 200 and rs.json()["results"] == [], rs.text[:200])
        check("the open-round indexer runs without error", isinstance(open_rounds_service.index_pass(db), dict))

        # ---- edit a resting order's price in place
        if ctx:
            book_registry.reset_book_cache()
            p = player_service.create_player(db, gamertag="EditPro", total_shares_outstanding=1000, ipo_price=Decimal("10.0000"), power_rating=60)
            db.commit()
            carl = ctx["carl"]
            w0 = db.query(Wallet).filter(Wallet.user_id == carl).one()
            held0 = w0.held_balance
            o = order_service.place_limit_order(db, carl, p.id, OrderSide.BUY, Decimal("10.00"), 5)
            db.commit()
            db.refresh(w0)
            held1 = w0.held_balance
            n = order_service.modify_order_price(db, carl, o.id, Decimal("10.20"))
            db.commit()
            db.refresh(w0)
            old = db.get(Order, o.id)
            check("editing the price replaces the order at the new price for the same quantity", n.id != o.id and n.limit_price == Decimal("10.20") and n.quantity == 5 and n.status == OrderStatus.OPEN and old.status == OrderStatus.CANCELLED, f"{n.limit_price} {n.quantity} {n.status} {old.status}")
            fee = economic_params_service.get_param(db, "fees.transaction_fee_pct")
            check("the cash on hold follows the new price", abs((w0.held_balance - held1) - Decimal("5") * Decimal("0.20") * (1 + fee)) < Decimal("0.02") and held1 > held0, f"{held0} {held1} {w0.held_balance}")
            bids = client.get(f"/api/v1/markets/{p.id}/book").json()["bids"]
            check("the book shows only the new price", len(bids) == 1 and Decimal(str(bids[0]["price"])) == Decimal("10.20"), str(bids))
            quiet = db.query(Notification).filter(Notification.user_id == carl, Notification.ref_key == f"cancel:{o.id}").count()
            check("an edit does not send a 'you cancelled' notification", quiet == 0)
            check("editing to the same price is refused", isinstance(_raises(lambda: order_service.modify_order_price(db, carl, n.id, Decimal("10.20"))), OrderNotCancellableError))
            db.rollback()
            check("editing someone else's order is refused", isinstance(_raises(lambda: order_service.modify_order_price(db, ctx["alice"], n.id, Decimal("10.30"))), OrderNotFoundError))
            db.rollback()
            err = _raises(lambda: order_service.modify_order_price(db, carl, n.id, Decimal("0.10")))  # below the $0.50 minimum
            db.rollback()
            still = db.get(Order, n.id)
            bids2 = client.get(f"/api/v1/markets/{p.id}/book").json()["bids"]
            check("a refused new price leaves the original order untouched", isinstance(err, (ServiceError, ValueError)) and still.status == OrderStatus.OPEN and len(bids2) == 1 and Decimal(str(bids2[0]["price"])) == Decimal("10.20"), f"{err!r} {still.status} {bids2}")
            order_service.cancel_order(db, carl, n.id)
            db.commit()
    finally:
        db.close()


def main() -> int:
    print(f"System check using throwaway database: {_DB_FILE}")
    Base.metadata.create_all(bind=engine)
    check_pure_logic()
    check_auth_flows()
    check_profile_and_sessions()
    ctx = check_trading_and_dividends() or {}
    check_treasury()
    if ctx:
        check_seasons_stats(ctx)
    check_book_price_and_retention(ctx)
    check_analytics_and_delete()
    check_bots()
    check_investor_profile(ctx)
    check_tournament_rework(ctx)

    failed = [(l, d) for l, ok, d in RESULTS if not ok]
    print("\n" + "=" * 70)
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    for label, detail in failed:
        print(f"  FAILED: {label}" + (f"  ({detail})" if detail else ""))
    if not ARGS.keep:
        engine.dispose()
        try:
            os.remove(_DB_FILE)
            os.rmdir(_TMP)
        except OSError:
            pass
    else:
        print(f"Database kept at {_DB_FILE}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
