"""
Central settings object, populated from environment variables / a .env
file (see .env.example for every variable this app reads, with comments
on where to get each value for free).

Which .env file gets read is controlled by the FORECAST_ENV_FILE
environment variable (defaults to ".env", the real Postgres/Redis-backed
setup). Demo mode (see DEMO_MODE below and DEMO_MODE.md) runs with
FORECAST_ENV_FILE=.env.demo set before startup, so the two configs never
collide and nothing about the real .env changes.
"""
import os

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=os.environ.get("FORECAST_ENV_FILE", ".env"), env_file_encoding="utf-8", extra="ignore"
    )

    # --- Database (Postgres in production; SQLite in demo mode) ---
    DATABASE_URL: str = "postgresql+psycopg2://forecast:forecast@localhost:5432/forecast"

    # --- Redis (order book pub/sub, WebSocket fanout, RQ job queue) ---
    REDIS_URL: str = "redis://localhost:6379/0"

    # Independent of DEMO_MODE (see below). When false, the app never
    # touches Redis at all: app/services/price_feed.py and app/api/v1/ws.py
    # fan out live prices via the in-process pub/sub substitute
    # (app/services/local_pubsub.py) instead of Redis pub/sub, and
    # app/jobs/tasks.py runs "background" jobs (dividend payouts, treasury
    # accrual, bot-quote refresh) synchronously in-process instead of
    # enqueuing them on an RQ queue that would otherwise need a separate
    # `rq worker` process to ever drain.
    #
    # This matters for a real (non-demo) single-instance deploy on a free
    # hosting tier: there's no second process available to run an RQ
    # worker, so REDIS_ENABLED=false is the correct production setting
    # there too, not just for DEMO_MODE. It's a pure infrastructure
    # switch -- it has no bearing on economics, tournament data, or
    # anything else "real" about the deploy. Flip it to true (and set a
    # real REDIS_URL) only once you're running multiple instances of this
    # app and actually need Redis to fan work out across them, at which
    # point you'd also run a separate `rq worker` process/service.
    REDIS_ENABLED: bool = False  # default off: no worker process is needed (see note above)

    # --- Demo mode ---
    # When true: DATABASE_URL is expected to be a local SQLite file,
    # schema is created directly from the ORM models (no Alembic), and a
    # background loop auto-generates randomized tournament results so a
    # visitor sees the market move without an admin doing anything (see
    # app/services/demo_tournament_service.py). This is ONLY about fake
    # data/schema convenience for a zero-setup sandbox -- it has nothing
    # to do with Redis any more (see REDIS_ENABLED above). Never enable
    # this for the real production deploy: it bypasses Alembic migrations
    # and fabricates tournament results. See DEMO_MODE.md for the full
    # picture.
    DEMO_MODE: bool = False

    # How often (seconds) demo mode runs a randomized tournament on its
    # own, so a visitor watching the market sees prices move and
    # dividends pay out without needing an admin to do anything. Unused
    # outside demo mode. See app/services/demo_tournament_service.py.
    DEMO_TOURNAMENT_INTERVAL_SECONDS: int = 180

    # --- Auth ---
    JWT_SECRET_KEY: str = "CHANGE_ME_INSECURE_DEFAULT"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 24 hours

    # --- Forgot-password email ---
    # See app/services/email_service.py. "console" (the default) just logs
    # the reset link server-side -- nothing is emailed. That's a real gap
    # for real users, but it needs zero setup, so it's the default until
    # you pick a provider. Switch EMAIL_PROVIDER to "resend" (recommended
    # -- resend.com, free tier, sign up and get an API key) once you're
    # ready; everything else in this app is already wired for it.
    EMAIL_PROVIDER: str = "console"  # "console" | "smtp" | "resend"
    RESEND_API_KEY: str | None = None
    # Sender shown in the inbox. Use a no-reply address on YOUR domain (e.g. "Forecast <no-reply@yourdomain.com>")
    # and authenticate the domain (SPF + DKIM + DMARC) with your provider -- see EMAIL_SETUP.md.
    EMAIL_FROM_ADDRESS: str = "Forecast <onboarding@resend.dev>"
    # Where replies go (a real, monitored inbox). Shown in every email footer too.
    EMAIL_REPLY_TO: str | None = None
    SUPPORT_EMAIL: str | None = "forecastesm@gmail.com"
    # SMTP (EMAIL_PROVIDER=smtp): works with Zoho, Google Workspace, Brevo, Mailgun, SES, etc.
    SMTP_HOST: str | None = None
    SMTP_PORT: int = 587
    SMTP_USERNAME: str | None = None
    SMTP_PASSWORD: str | None = None
    # "webhook" (EMAIL_PROVIDER=webhook): a Google Apps Script that sends through the Gmail account over HTTPS --
    # works on Render's free plan, where SMTP ports are blocked. See gmail_relay.gs and EMAIL_SETUP.md.
    EMAIL_WEBHOOK_URL: str | None = None
    EMAIL_WEBHOOK_SECRET: str | None = None
    SMTP_USE_SSL: bool = False  # true = implicit TLS (port 465); false = STARTTLS (port 587)
    # The public URL of the deployed FRONTEND (not the API), e.g. "https://forecast-app.onrender.com".
    FRONTEND_BASE_URL: str = "http://localhost:5173"
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = 30  # legacy link flow (kept for old tokens)
    # One-time emailed codes (password reset, email verification, email change)
    EMAIL_CODE_EXPIRE_MINUTES: int = 15
    EMAIL_CODE_MAX_ATTEMPTS: int = 5
    EMAIL_CODE_MIN_RESEND_SECONDS: int = 45
    EMAIL_CODE_MAX_PER_HOUR: int = 6
    # Backstop across ALL accounts: "send me a reset code" requests allowed per client IP per 10 minutes (0 = off).
    PASSWORD_RESET_MAX_PER_IP_10MIN: int = 10
    # New accounts allowed per client IP per hour (0 = off). Generous enough for a household / school / event Wi-Fi.
    REGISTER_MAX_PER_IP_HOUR: int = 12
    # Login protection
    LOGIN_MAX_FAILED_ATTEMPTS: int = 8
    LOGIN_LOCKOUT_MINUTES: int = 15

    # --- Platform economics: one-time seed values only ---
    # DEFAULT_TREASURY_ANNUAL_RATE seeds the very first TreasuryInstrument
    # row the first time /treasury/instrument is requested; after that,
    # the database (TreasuryInstrument table) is the source of truth --
    # change the rate going forward via POST /admin/treasury/rate, not by
    # editing this value. Every OTHER economic knob (quick buy/sell
    # slippage, dividend platform fee, bot liquidity ladder shape) lives
    # entirely in the `platform_parameters` table from the start -- see
    # app/services/economic_params_service.py -- and has no .env
    # equivalent at all, specifically so it's changeable from the admin
    # API without a deploy.
    DEFAULT_TREASURY_ANNUAL_RATE: float = 0.01  # 1% APY starting rate -- matches the validated
    # economy simulation's ~1%/year cash treasury yield (0.02% per tournament x ~50 tournaments/chapter).

    # --- Misc ---
    ENV: str = "development"
    CORS_ORIGINS: str = "*"

    # --- Osirion live tournament data (app/services/osirion_service.py,
    # app/integrations/osirion_client.py) ---
    # Public beta API, no key currently required/available -- see
    # https://fnapi.osirion.gg/docs. Only matters once an admin has
    # actually tracked at least one tournament (POST
    # /admin/osirion/track-tournament); with nothing tracked yet the sync
    # loop just wakes up, finds nothing to do, and goes back to sleep.
    OSIRION_API_BASE_URL: str = "https://fnapi.osirion.gg"
    OSIRION_SYNC_ENABLED: bool = True
    # Osirion's own docs cap the leaderboard endpoint at 60 req/min; each
    # tracked tournament can take more than one request per sync (one per
    # leaderboard page). Keep this well above 1 request/sec if you end up
    # tracking many tournaments at once.
    OSIRION_SYNC_INTERVAL_SECONDS: int = 45
    # Enforced client-side (see app/integrations/osirion_client.py's rate
    # limiter) by pacing every outbound request to Osirion, not just hoped
    # for -- this app used to fire every leaderboard page back-to-back
    # with zero pacing, which was fine for a couple of small tournaments
    # but started tripping Osirion's rate limit once a single big-field
    # Cash Cup (thousands of entrants -> dozens of leaderboard pages) or
    # several tournaments syncing in the same pass pushed well past
    # 60/min. Kept safely below the documented cap since Osirion is a
    # public beta API with no key -- the limit may be shared across every
    # user of the API, not metered per-app.
    OSIRION_MAX_REQUESTS_PER_MINUTE: int = 45
    # A single sync pass fetches at most this many leaderboard pages for
    # any ONE tournament that's still in progress, so one huge field can't
    # monopolize the whole pass (and the shared rate-limit budget above)
    # and starve every other tracked tournament of updates -- it just
    # makes steady incremental progress across several passes instead.
    # Not applied once a tournament's window has actually ended: that
    # final settling pass always walks every page no matter how long it
    # takes, so finalization is never based on an incomplete field. See
    # osirion_service.sync_tournament.
    OSIRION_MAX_PAGES_PER_TOURNAMENT_PER_SYNC: int = 25
    # When true (default), every sync pass also calls
    # osirion_service.auto_track_new_tournaments FIRST: classifies every
    # currently-open Osirion window (via the admin-editable
    # TournamentClassificationRule table -- see
    # app/services/tournament_classification_service.py) and starts
    # tracking anything that matches a wanted tier, with no admin action
    # needed. Set to false to go back to the old fully-manual flow (POST
    # /admin/osirion/track-tournament for every tournament).
    OSIRION_AUTO_TRACK_ENABLED: bool = True
    # When true (default), a LIVE sync of a LAN/global-tier tournament (EWC, Global Championship,
    # Majors) never auto-creates a Player for an unrecognised account and refuses to FINALIZE (pay
    # dividends) while any such account is unlinked -- LAN accounts are separate Epic accounts, so an
    # unlinked one would become a duplicate stock that steals the pro's dividend. Link them with
    # scripts/link_lan_accounts.py (or prepare the event beforehand with scripts/merge_from_linker.py).
    LAN_HOLD_UNLINKED_ACCOUNTS: bool = True

    # --- Qualifier / earlier-round results (app/services/qualifier_service.py) ---
    # The bots weigh how players did in the rounds BEFORE a cash-paying Finals. Only players already on the roster are
    # stored (never creates Players). Walking is rate-budgeted so it can't starve the Finals sync.
    QUALIFIER_SYNC_ENABLED: bool = True
    QUALIFIER_PAGES_PER_PASS: int = 8          # leaderboard pages fetched per 45s sync pass (shares Osirion's rate limit)
    QUALIFIER_MAX_PAGES_PER_WINDOW: int = 250  # stop reading a round's leaderboard after this many pages
    QUALIFIER_TOURNAMENT_TYPES: str = "cash_cup,fncs_finals"  # comma list of tournament types whose rounds are read
    QUALIFIER_HISTORY_EVENTS: int = 15         # also read rounds for this many most-recent finalized events (model training)

    # --- Bot trading loop (app/services/bot_trading_service.py) ---
    # This is operational config (is the loop running at all, how often),
    # not economic policy -- the actual trading behavior (sizing,
    # strategy weights, etc.) lives in the database via
    # economic_params_service.py's "bots.*" keys so it's admin-tunable
    # without a restart. These two are here instead because changing them
    # DOES require restarting the process (they control the background
    # asyncio task started in main.py's lifespan).
    DB_POOL_SIZE: int = 8  # connections this process keeps open (Supabase session pooler allows ~15 in total)
    DB_MAX_OVERFLOW: int = 3  # extra connections it may open briefly under load
    BOT_TRADING_ENABLED: bool = True
    # Only the web-server process holding the 'market' lease matches orders / runs bots / pays dividends (see
    # app/services/lease_service.py). Turn off only for single-process local debugging.
    MARKET_LEASE_ENABLED: bool = True
    # Pace (Supabase Pro: 250 GB/month egress; the old pace used ~1.5 GB/day). This is about 3x the old orders per minute:
    # a tick every 10 s (was 20) placing up to 3 orders (was 2) and re-quoting up to 6 market-maker players (was 2).
    BOT_TICK_INTERVAL_SECONDS: int = 10
    BOT_ACTIONS_PER_TICK: int = 3  # cap on orders the whole bot population places per tick (each costs DB egress)
    # Small "flow" trades per tick (1-4 shares each, spread over the whole market, weighted toward the pricier stocks): the
    # steady background trading of a real market. Each one nudges the price by a fraction of a percent, so charts show
    # frequent little bumps instead of long flat stretches without adding volatility. More = livelier charts and more database
    # traffic (egress); 0 turns it off.
    BOT_FLOW_TRADES_PER_TICK: int = 3  # per 10 s tick = the same 6 trades per 20 s as before
    BOT_MM_PLAYERS_PER_TICK: int = 6  # cap on market-maker player re-quotes per tick
    BOT_STATE_REFRESH_SECONDS: int = 900  # how often bots' cash/holdings/open orders are re-read from the DB (cached between)
    # Disk guard (Supabase free plan = 500 MB): bot-only history older than this is pruned -- see retention_service.py
    RETENTION_ENABLED: bool = True
    RETENTION_BOT_TRADE_DAYS: int = 3
    RETENTION_SHARE_LEDGER_DAYS: int = 30
    RETENTION_SNAPSHOT_DAYS: int = 14
    BOT_SLOW_CACHE_SECONDS: int = 300  # reuse career/dividend/qualifier reads this long (cuts DB egress); 0 = always re-read


settings = Settings()
