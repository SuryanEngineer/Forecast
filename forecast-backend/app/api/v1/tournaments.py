from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.orm import Session, defer

from app.api.deps import get_optional_user
from app.core.ttl_cache import cached_call, cached_db_call
from app.engine import game_standings
from app.db.session import get_db
from app.models.dividend import DividendLineItem, DividendPayout
from app.models.economic_params import PlatformParameter
from app.models.osirion import OsirionTournamentMapping
from app.models.player import Player
from app.models.tournament import PlacementResult, Tournament, TournamentEntrant, TournamentStatus
from app.models.user import User
from app.schemas.osirion import LiveLeaderboardEntry, LiveLeaderboardResponse, LiveTeamEntry, LiveTeamMember
from app.schemas.tournament import (
    AnnouncedTournamentResponse,
    CalendarTournamentResponse,
    GameResultsResponse,
    GameStatResponse,
    GameTeamRowResponse,
    PaginatedPlacementResultResponse,
    PaginatedTeamResultResponse,
    PlacementResultResponse,
    PlayerTournamentEntryResponse,
    PlayerTournamentHistoryResponse,
    TeamGamesResponse,
    TeamMemberResponse,
    TeamResultResponse,
    TournamentEntrantResponse,
    TournamentGamesResponse,
    TournamentResponse,
    compute_tournament_phase,
)
from app.services import dividend_service, economic_params_service, open_rounds_service, osirion_service, position_service

router = APIRouter(prefix="/tournaments", tags=["tournaments"])


@router.get("", response_model=list[TournamentResponse])
def list_tournaments(db: Session = Depends(get_db)) -> list[TournamentResponse]:
    # Excludes is_historical_archive rows (see that column's docstring on
    # Tournament) -- those are backfilled purely for their players'
    # stock/career-history value and would otherwise flood this list (and
    # the frontend's Finalized tab, which sources from this endpoint) with
    # hundreds of already-decided historical results. A player's own
    # backfilled history is still fully visible via
    # GET /tournaments/players/{id}/history, which queries PlacementResult
    # directly and isn't filtered by this flag.
    return (
        db.query(Tournament)
        .filter(Tournament.is_historical_archive.is_(False))
        .order_by(Tournament.created_at.desc())
        .limit(200)
        .all()
    )


@router.get("/calendar", response_model=list[CalendarTournamentResponse])
def get_tournament_calendar(
    include_completed: bool = Query(False, description="Also include finished (finalized) tournaments -- the full calendar, past and upcoming."),
    completed_limit: int | None = Query(None, ge=1, le=50, description="Also include just the N most recent finished tournaments (a small first paint); ignored when include_completed is set."),
    db: Session = Depends(get_db),
) -> list[CalendarTournamentResponse]:
    """Every tournament that hasn't finished yet (SCHEDULED or
    RESULTS_PENDING), soonest first, with a total-dividend-pool figure for
    each -- meant to be polled every ~45s (see this response's docstring)
    so the frontend calendar updates on its own as tournaments move from
    scheduled -> in progress -> finalized, with no admin action needed.
    Registered ABOVE /{tournament_id} on purpose -- otherwise FastAPI
    would try to parse "calendar" as a tournament_id UUID and 422 first.

    Cached for 10 seconds: every open browser polls this, and the answer is the same for all of them."""
    limit = None if include_completed else completed_limit
    # Refreshed behind the visitor, but never more than 10 minutes old: a live event must not look like an upcoming one.
    return cached_db_call(
        ("calendar", include_completed, limit), 10, db, lambda session: _build_calendar(session, include_completed, limit), max_age=600
    )


def _build_calendar(db: Session, include_completed: bool, completed_limit: int | None = None) -> list[CalendarTournamentResponse]:
    query = db.query(Tournament).filter(Tournament.is_historical_archive.is_(False))  # hidden rows never show
    if not include_completed:
        query = query.filter(Tournament.status != TournamentStatus.FINALIZED)
    tournaments = query.limit(500).all()
    if completed_limit and not include_completed:
        tournaments += (
            db.query(Tournament)
            .filter(Tournament.is_historical_archive.is_(False), Tournament.status == TournamentStatus.FINALIZED)
            .order_by(Tournament.start_time.desc().nullslast())
            .limit(completed_limit)
            .all()
        )
    # Sorted in Python rather than via SQL nulls-handling -- cheap at this
    # size (capped at 200 rows) and guarantees a stable, dialect-independent
    # chronological order with every null start_time pushed to the end,
    # instead of relying on ORDER BY ... NULLS LAST behavior.
    tournaments.sort(key=lambda t: (t.start_time is None, t.start_time or t.created_at, t.created_at))

    tournament_ids = [t.id for t in tournaments]
    mappings_by_tournament = {
        m.tournament_id: m
        for m in db.query(OsirionTournamentMapping).filter(OsirionTournamentMapping.tournament_id.in_(tournament_ids)).all()
    }
    entrant_counts: dict = {}
    if tournament_ids:
        for tournament_id, count in (
            db.query(TournamentEntrant.tournament_id, func.count(TournamentEntrant.id))
            .filter(TournamentEntrant.tournament_id.in_(tournament_ids))
            .group_by(TournamentEntrant.tournament_id)
            .all()
        ):
            entrant_counts[tournament_id] = count

    # Pools come from a few settings rows. The session only remembers rows somebody still holds, so without this list every
    # tournament re-read its settings from the database one at a time (hundreds of round trips for the full calendar).
    settings_rows = db.query(PlatformParameter).all()  # noqa: F841 -- held on purpose until the loop is done
    multipliers = economic_params_service.get_region_multipliers(db)
    pools: dict[tuple, Decimal | None] = {}

    rows: list[CalendarTournamentResponse] = []
    for tournament in tournaments:
        pool_key = (tournament.tournament_type, tournament.region, (tournament.format_rules or {}).get("pool_param"))
        if pool_key not in pools:
            pools[pool_key] = economic_params_service.get_tournament_pool(
                db, tournament.tournament_type, tournament.region, tournament.format_rules, multipliers
            )
        fixed_pool = pools[pool_key]
        if fixed_pool is not None:
            total_pool: Decimal | None = fixed_pool
        else:
            total_pool = tournament.prize_pool

        mapping = mappings_by_tournament.get(tournament.id)
        rows.append(
            CalendarTournamentResponse(
                id=tournament.id,
                name=tournament.name,
                tournament_type=tournament.tournament_type,
                region=tournament.region,
                start_time=tournament.start_time,
                end_time=tournament.end_time,
                status=tournament.status,
                total_dividend_pool=total_pool,
                is_osirion_tracked=mapping is not None,
                last_synced_at=mapping.last_synced_at if mapping else None,
                entrant_count=entrant_counts.get(tournament.id, 0),
                format_rules=tournament.format_rules,
            )
        )
    db.commit()
    return rows


@router.get("/announced", response_model=list[AnnouncedTournamentResponse])
def get_announced_tournaments(db: Session = Depends(get_db)) -> list[AnnouncedTournamentResponse]:
    """Future events Osirion has announced that qualify but aren't tracked yet, so the calendar is complete even before a
    window's payout table is published. Cached server-side for 15 minutes. Registered above /{tournament_id}."""
    rows = osirion_service.list_announced_events(db, cache_only=True)  # never waits on Osirion; the background sync refreshes it
    return [AnnouncedTournamentResponse(**row) for row in rows]


@router.get("/open-rounds")
def get_open_rounds(db: Session = Depends(get_db)) -> list[dict]:
    """Open qualifier rounds (no payout, never tracked) of the families the platform tracks, newest first. Cached a few
    minutes. Registered above /{tournament_id}."""
    return open_rounds_service.list_open_rounds(db, cache_only=True)  # never waits on Osirion; the background sync refreshes it


@router.get("/open-rounds/entries")
def get_open_round_entries(
    leaderboard_event_id: str = Query(..., max_length=160),
    leaderboard_event_window_id: str = Query(..., max_length=160),
    page: int = Query(0, ge=0, le=5000),
    db: Session = Depends(get_db),
) -> dict:
    """One page of an open round's full standings (cached proxy to Osirion; only rounds from /open-rounds are allowed)."""
    try:
        return open_rounds_service.get_page(db, leaderboard_event_id, leaderboard_event_window_id, page)
    except open_rounds_service.RoundNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except open_rounds_service.Busy as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc))


@router.get("/open-rounds/search")
def search_open_rounds(q: str = Query(..., min_length=2, max_length=60), limit: int = Query(50, ge=1, le=100), db: Session = Depends(get_db)) -> dict:
    """Find a player by name across the indexed (finished) open rounds."""
    return open_rounds_service.search(db, q, limit)


# Typical field size when none is known yet (a finals lobby is about 100 players).
_DEFAULT_FIELD_PLAYERS = 100


@router.get("/{tournament_id}/payout-preview")
def get_payout_preview(
    tournament_id: uuid.UUID,
    field_players: int | None = Query(None, ge=2, le=500, description="Override the assumed number of players in the field."),
    db: Session = Depends(get_db),
) -> dict:
    """What an event will pay, BEFORE it is played: the dividend pool and how it is split.

    Normal events: the dividend pool each PLAYER of a placement earns for their shareholders, for every placement in the
    explicit payout curve and a ladder of milestones down the tail (the tail decays smoothly to the last place, which
    depends on the field size -- the number of entrants when known, else about 100). Performance Evaluation cups: what
    one, two, three or four game wins are worth per player. Shareholders then split a player's pool in proportion to the
    shares they held when the event started."""
    from app.engine import dividend_calculator, performance_eval
    from app.models.tournament import TournamentType

    tournament = db.get(Tournament, tournament_id)
    if tournament is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found")
    ctx = dividend_service.PoolContext(db, tournament)
    db.commit()  # parameter defaults may have been seeded

    if ctx.is_performance_eval:
        pool, share = ctx.eval_pool, ctx.eval_win_share
        size = performance_eval.DEFAULT_TEAM_SIZE
        per_win = performance_eval.per_player_win_value(pool, share, size)
        return {
            "mode": "per_win",
            "pool": float(pool),
            "win_share": float(share),
            "team_size": size,
            "per_win": float(per_win),
            "rows": [{"wins": w, "pool_each": float(per_win * w)} for w in range(1, 5)],
        }

    pool = ctx.effective_prize_pool
    if pool is None:
        return {"mode": "placement", "pool": None, "field_players": None, "rows": []}

    known = db.query(func.count(TournamentEntrant.id)).filter(TournamentEntrant.tournament_id == tournament_id).scalar() or 0
    field = field_players or (int(known) if known >= 2 else _DEFAULT_FIELD_PLAYERS)
    curve = ctx.placement_curve
    explicit = sorted(curve)
    milestones = [p for p in (15, 20, 25, 30, 40, 50, 60, 75, 100) if p > (explicit[-1] if explicit else 0) and p < field]
    placements = [p for p in explicit if p <= field] + milestones + ([field] if field > (explicit[-1] if explicit else 0) else [])
    if ctx.paid_places:  # a top-N event (e.g. the Arenas Cash Cup) pays nothing below its last paid place
        placements = [p for p in placements if p <= ctx.paid_places]
    rows = []
    for place in dict.fromkeys(placements):
        fraction = dividend_calculator.placement_payout_fraction(place, field, curve)
        rows.append({
            "placement": place,
            "fraction": float(fraction),
            "pool_each": float((pool * fraction).quantize(Decimal("0.01"))),
        })
    return {"mode": "placement", "pool": float(pool), "field_players": field, "field_known": known >= 2, "rows": rows}


@router.get("/{tournament_id}/entrants", response_model=list[TournamentEntrantResponse])
def get_tournament_entrants(tournament_id: uuid.UUID, db: Session = Depends(get_db)) -> list[TournamentEntrantResponse]:
    """Players known to have qualified for this tournament, pulled from a
    sibling heat/qualifier round's leaderboard once that heat concluded
    (see osirion_service.auto_track_new_tournaments /
    _seed_entrants_from_heat_windows) -- meaningful only BEFORE real
    placement results exist. Once GET /tournaments/{id}/results has real
    rows, prefer those; this is just for showing a field of competitors
    ahead of Finals day instead of a blank leaderboard."""
    rows = (
        db.query(TournamentEntrant, Player)
        .join(Player, Player.id == TournamentEntrant.player_id)
        .filter(TournamentEntrant.tournament_id == tournament_id)
        .order_by(Player.gamertag.asc())
        .all()
    )
    return [TournamentEntrantResponse(player_id=player.id, gamertag=player.gamertag, is_verified=player.is_verified) for _, player in rows]


@router.get("/{tournament_id}", response_model=TournamentResponse)
def get_tournament(tournament_id: uuid.UUID, db: Session = Depends(get_db)) -> TournamentResponse:
    tournament = db.get(Tournament, tournament_id)
    if tournament is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found")
    return tournament


@router.get("/{tournament_id}/results", response_model=PaginatedPlacementResultResponse)
def get_tournament_results(
    tournament_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=200),
    db: Session = Depends(get_db),
) -> PaginatedPlacementResultResponse:
    """Paginated -- a real tournament can pay (and therefore record)
    placements thousands deep (a big-field Cash Cup, not just a small
    curated lobby), and shipping every row in one response was making the
    tournaments page unusably long. Default page size 100, matching the
    frontend's "more than 100 players -> paginate" rule."""
    base_query = (
        db.query(PlacementResult, Player)
        .join(Player, Player.id == PlacementResult.player_id)
        .filter(PlacementResult.tournament_id == tournament_id)
    )
    total = base_query.count()
    rows = base_query.order_by(PlacementResult.placement.asc()).offset((page - 1) * page_size).limit(page_size).all()
    items = []
    for result, player in rows:
        item = PlacementResultResponse.model_validate(result)
        item.gamertag = player.gamertag
        item.is_verified = player.is_verified
        items.append(item)
    return PaginatedPlacementResultResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=max(1, -(-total // page_size)),
    )


def _group_teams(rows: list[tuple[PlacementResult, Player]]) -> list[list[tuple[PlacementResult, Player]]]:
    """Same-team rows (same placement + team_id) -> one group; no team_id -> each row stands alone."""
    groups: list[list[tuple[PlacementResult, Player]]] = []
    index: dict[str, int] = {}
    for result, player in rows:
        key = f"{result.placement}:{result.team_id}" if result.team_id else str(result.id)
        if key in index:
            groups[index[key]].append((result, player))
        else:
            index[key] = len(groups)
            groups.append([(result, player)])
    return groups


@router.get("/{tournament_id}/teams", response_model=PaginatedTeamResultResponse)
def get_tournament_teams(
    tournament_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=200),
    focus_player_id: uuid.UUID | None = Query(None, description="Return the page containing this player's team (overrides `page`)."),
    db: Session = Depends(get_db),
    user: User | None = Depends(get_optional_user),
) -> PaginatedTeamResultResponse:
    """The tournament leaderboard grouped by TEAM: stats once per team, each member's dividend pool, and --
    when the caller is logged in -- their own payout and the shares they held when the tournament STARTED
    (that snapshot, not what they hold now, is what dividends are paid on). With `focus_player_id` the response
    is the page that contains that player's team, so a profile link can open the leaderboard right at their finish."""
    tournament = db.get(Tournament, tournament_id)
    if tournament is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found")

    rows = (
        db.query(PlacementResult, Player)
        .options(defer(PlacementResult.raw_stats))  # the heavy per-game JSON isn't needed for the list
        .join(Player, Player.id == PlacementResult.player_id)
        .filter(PlacementResult.tournament_id == tournament_id)
        .order_by(PlacementResult.placement.asc(), PlacementResult.team_id.asc())
        .all()
    )
    teams = _group_teams(rows)
    total = len(teams)
    if focus_player_id is not None:
        for idx, team in enumerate(teams):
            if any(p.id == focus_player_id for _, p in team):
                page = idx // page_size + 1
                break
    max_placement = len(rows)  # same "field size" finalization used when it priced each placement
    pool_ctx = dividend_service.PoolContext(db, tournament)
    dividends_paid = (
        db.query(DividendPayout.id).filter(DividendPayout.tournament_id == tournament_id).first() is not None
    )
    page_teams = teams[(page - 1) * page_size: page * page_size]
    player_ids = [player.id for team in page_teams for _, player in team]

    payouts = {}
    if player_ids:
        payouts = {
            p.player_id: p
            for p in db.query(DividendPayout).filter(
                DividendPayout.tournament_id == tournament_id, DividendPayout.player_id.in_(player_ids)
            ).all()
        }
    my_paid: dict = {}
    my_shares: dict = {}
    if user is not None and player_ids:
        payout_ids = [p.id for p in payouts.values()]
        paid_by_payout = {}
        if payout_ids:
            paid_by_payout = {
                li.payout_id: li
                for li in db.query(DividendLineItem).filter(
                    DividendLineItem.user_id == user.id, DividendLineItem.payout_id.in_(payout_ids)
                ).all()
            }
        for pid, payout in payouts.items():
            li = paid_by_payout.get(payout.id)
            if li is not None:
                my_paid[pid] = li.amount_paid
                my_shares[pid] = li.quantity_held_snapshot
        # Not paid yet (live / finalizing): still show the stake that WILL be paid, from the ledger.
        missing = [pid for pid in player_ids if pid not in my_shares]
        if missing and tournament.start_time is not None and tournament.start_time <= datetime.now(timezone.utc):
            my_shares.update(position_service.user_holdings_at(db, user.id, missing, tournament.start_time))

    out_items: list[TeamResultResponse] = []
    my_total = Decimal("0")
    for team in page_teams:
        members = []
        team_pool = Decimal("0")
        have_pool = False
        team_paid = Decimal("0")
        have_paid = False
        team_shares = 0
        for result, player in team:
            payout = payouts.get(player.id)
            if payout is not None:
                pool = payout.total_pool_amount
                per_share = payout.per_share_amount
                estimate = False
            else:
                # No payout row (event finalized without dividends, or not finalized yet): price the
                # placement with the same formula finalization uses, flagged as an estimate.
                pool = pool_ctx.pool_for(result, max_placement)
                per_share = pool_ctx.per_share_for(pool, player.total_shares_outstanding)
                estimate = True
            if pool is not None:
                team_pool += pool
                have_pool = True
            paid = my_paid.get(player.id)
            if paid is not None:
                team_paid += paid
                have_paid = True
            shares = my_shares.get(player.id)
            team_shares += shares or 0
            members.append(
                TeamMemberResponse(
                    player_id=player.id,
                    gamertag=player.gamertag,
                    is_verified=player.is_verified,
                    pool_amount=pool,
                    per_share_amount=per_share,
                    is_estimate=estimate,
                    my_shares_at_start=shares,
                    my_payout=paid,
                )
            )
        first = team[0][0]
        my_total += team_paid
        out_items.append(
            TeamResultResponse(
                placement=first.placement,
                team_id=first.team_id,
                points=first.points,
                eliminations=first.eliminations,
                team_pool_amount=team_pool if have_pool else None,
                my_payout=team_paid if have_paid else None,
                my_shares_at_start=team_shares or None,
                members=members,
            )
        )

    return PaginatedTeamResultResponse(
        items=out_items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=max(1, -(-total // page_size)),
        record_date=tournament.start_time,
        my_total_payout=my_total if user is not None else None,
        dividends_paid=dividends_paid,
    )


# Osirion's per-game stat keys aren't documented/stable across seasons -- try each candidate and fall back to None.
_PLACEMENT_KEYS = ("PLACEMENT_STAT_INDEX", "PLACEMENT", "placement", "Placement")
_ELIM_KEYS = ("TEAM_ELIMS_STAT_INDEX", "PLAYER_ELIMS_STAT_INDEX", "Eliminations", "eliminations")


# The only raw per-game stats passed through to the UI (placement/elims are lifted out separately).
_KEPT_GAME_STATS = {"TIME_ALIVE_STAT", "DamageDealt", "DamageReceived"}


def _first_int(stats: dict, keys: tuple) -> int | None:
    for key in keys:
        if key in stats:
            try:
                return int(stats[key])
            except (TypeError, ValueError):
                return None
    return None


def _first_present(d: dict, keys: tuple):
    for key in keys:
        if d.get(key) is not None:
            return d[key]
    return None



def _team_key(result: PlacementResult) -> str:
    """Same grouping key as _group_teams: teammates share it."""
    return f"{result.placement}:{result.team_id}" if result.team_id else str(result.id)


def _collect_sessions(teams: list, raw_by_id: dict) -> list:
    """The tournament's games in order: [(session_key, {"ended": earliest end time, "rows": [(team, session), ...]})].
    Games are identified by Osirion's sessionId and numbered by end time."""
    sessions: dict = {}
    for team in teams:
        raw = raw_by_id.get(team[0][0].id) or {}
        for i, session in enumerate(raw.get("sessionHistory") or []):
            key = str(session.get("sessionId") or f"idx{i}")
            entry = sessions.setdefault(key, {"ended": None, "rows": []})
            ended = session.get("endTime")
            if ended and (entry["ended"] is None or str(ended) < entry["ended"]):
                entry["ended"] = str(ended)
            entry["rows"].append((team, session))
    return sorted(sessions.items(), key=lambda kv: (kv[1]["ended"] is None, kv[1]["ended"] or "", kv[0]))


# Only finals-sized lobbies get per-game points / positions (open rounds have thousands of teams).
_PROGRESS_MAX_TEAMS = 300
_NATIVE_POINT_KEYS = ("pointsEarned", "score", "points")


def _native_points(session: dict):
    for key in _NATIVE_POINT_KEYS:
        if session.get(key) is not None:
            try:
                return float(session[key])
            except (TypeError, ValueError):
                return None
    return None


def _game_progress(db: Session, tournament: Tournament) -> dict:
    """Per-game points and leaderboard positions for a finals-sized tournament (see engine/game_standings.py), cached briefly.
    {"available": False} when it can't be worked out reliably; otherwise {"available": True, "game_no": {sessionKey: n},
    "teams": {team_key: {n: (points_in_game, running_total, position)}}}."""
    return cached_call(("game-progress", tournament.id), 20, lambda: _build_game_progress(db, tournament))


def _build_game_progress(db: Session, tournament: Tournament) -> dict:
    off = {"available": False}
    cfg = tournament.format_rules or {}
    if cfg.get("lobby") == "open":
        return off
    rows = (
        db.query(PlacementResult)
        .options(defer(PlacementResult.raw_stats))
        .filter(PlacementResult.tournament_id == tournament.id)
        .order_by(PlacementResult.placement.asc(), PlacementResult.team_id.asc())
        .all()
    )
    groups: dict = {}
    for r in rows:
        groups.setdefault(_team_key(r), []).append(r)
    if not groups or len(groups) > _PROGRESS_MAX_TEAMS:
        return off
    first_ids = [g[0].id for g in groups.values()]
    raw_by_id = {rid: raw for rid, raw in db.query(PlacementResult.id, PlacementResult.raw_stats).filter(PlacementResult.id.in_(first_ids)).all()}
    teams = [[(r, None) for r in g] for g in groups.values()]
    ordered = _collect_sessions(teams, raw_by_id)
    if not ordered:
        return off
    game_no = {key: n for n, (key, _e) in enumerate(ordered, start=1)}

    # Each team's games by number: (in-game placement, eliminations, points the session itself reported).
    team_games: dict = {}
    complete: dict = {}
    for tkey, group in groups.items():
        raw = raw_by_id.get(group[0].id) or {}
        mine: dict = {}
        for i, session in enumerate(raw.get("sessionHistory") or []):
            n = game_no.get(str(session.get("sessionId") or f"idx{i}"))
            if n is None:
                continue
            stats = session.get("trackedStats") or {}
            place = _first_int(stats, _PLACEMENT_KEYS)
            mine[n] = (place, _first_int(stats, _ELIM_KEYS), _native_points(session))
            if place == 1:
                complete[n] = True
        team_games[tkey] = mine

    totals = {tkey: (float(g[0].points) if g[0].points is not None else None) for tkey, g in groups.items()}
    judged = [{"total": totals[k], "games": {n: (p, e) for n, (p, e, _np) in v.items()}} for k, v in team_games.items()]

    per_game: dict = {}
    native_all = all(np is not None for v in team_games.values() for (_p, _e, np) in v.values()) and any(team_games.values())
    if native_all:
        for k, v in team_games.items():
            per_game[k] = {n: np for n, (_p, _e, np) in v.items()}
        sums_ok = sum(1 for k in per_game if totals[k] is not None and abs(sum(per_game[k].values()) - totals[k]) <= 0.01)
        if sums_ok < 0.9 * max(1, sum(1 for t in totals.values() if t is not None)):
            per_game = {}
    if not per_game:
        rules = cfg.get("score_rules") or []
        mode = game_standings.choose_mode(rules, judged)
        if mode is None:
            return off
        for k, v in team_games.items():
            per_game[k] = {n: game_standings.game_points(rules, p, e, mode) for n, (p, e, _np) in v.items()}
    finals = {tkey: g[0].placement for tkey, g in groups.items()}
    return {"available": True, "game_no": game_no, "teams": game_standings.build_progress(per_game, finals, complete, len(ordered))}


@router.get("/{tournament_id}/games", response_model=TournamentGamesResponse)
def get_tournament_games(tournament_id: uuid.UUID, db: Session = Depends(get_db)) -> TournamentGamesResponse:
    """Every game (match) of the tournament, each with ALL teams ranked by their placement in that game plus
    their eliminations / time alive / damage -- built from the per-game `sessionHistory` stored on each team's
    PlacementResult.raw_stats. Games are identified by Osirion's sessionId and numbered by end time."""
    tournament = db.get(Tournament, tournament_id)
    if tournament is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found")
    # Over = nothing more is coming for the games it has (finalized, or the completion rule released it).
    tournament_over = tournament.status == TournamentStatus.FINALIZED or bool(((tournament.format_rules or {}).get("progress") or {}).get("over"))

    rows = (
        db.query(PlacementResult, Player)
        .options(defer(PlacementResult.raw_stats))
        .join(Player, Player.id == PlacementResult.player_id)
        .filter(PlacementResult.tournament_id == tournament_id)
        .order_by(PlacementResult.placement.asc(), PlacementResult.team_id.asc())
        .all()
    )
    teams = _group_teams(rows)
    # Every teammate carries the same team entry in raw_stats -- load the heavy JSON once per TEAM.
    first_ids = [team[0][0].id for team in teams]
    raw_by_id = {}
    if first_ids:
        raw_by_id = {rid: raw for rid, raw in db.query(PlacementResult.id, PlacementResult.raw_stats).filter(PlacementResult.id.in_(first_ids)).all()}

    ordered = _collect_sessions(teams, raw_by_id)
    progress = _game_progress(db, tournament)
    games: list[GameResultsResponse] = []
    for number, (key, entry) in enumerate(ordered, start=1):
        team_rows: list[GameTeamRowResponse] = []
        for team, session in entry["rows"]:
            stats = session.get("trackedStats") or {}
            step = (progress.get("teams", {}).get(_team_key(team[0][0]), {}).get(number)) if progress.get("available") else None
            team_rows.append(
                GameTeamRowResponse(
                    game_points=step[0] if step else None,
                    points_after=step[1] if step else None,
                    position_after=step[2] if step else None,
                    game_placement=_first_int(stats, _PLACEMENT_KEYS),
                    eliminations=_first_int(stats, _ELIM_KEYS),
                    time_alive=_first_int(stats, ("TIME_ALIVE_STAT",)),
                    damage_dealt=_first_int(stats, ("DamageDealt",)),
                    damage_received=_first_int(stats, ("DamageReceived",)),
                    final_placement=team[0][0].placement,
                    members=[
                        TeamMemberResponse(player_id=p.id, gamertag=p.gamertag, is_verified=p.is_verified)
                        for _, p in team
                    ],
                )
            )
        # In-game placement ascending (None last); more kills breaks a tie; then overall placement.
        team_rows.sort(key=lambda r: (r.game_placement is None, r.game_placement or 0, -(r.eliminations or 0), r.final_placement))
        games.append(
            GameResultsResponse(
                game=number,
                session_id=None if key.startswith("idx") else key,
                ended_at=entry["ended"],
                complete=any(r.game_placement == 1 for r in team_rows),
                teams=team_rows,
            )
        )
    # A game with no winner is only "in progress" while it can still get one. Once the tournament is over, or a LATER game has
    # a winner, it is a game that was never properly reported: say so and withhold its partial results.
    last_complete = max((g.game for g in games if g.complete), default=0)
    for g in games:
        if not g.complete and (tournament_over or g.game < last_complete):
            g.reported = False
            g.teams = []
    return TournamentGamesResponse(tournament_id=tournament_id, games=games, progress_available=bool(progress.get("available")))


@router.get("/{tournament_id}/players/{player_id}/games", response_model=TeamGamesResponse)
def get_team_games(
    tournament_id: uuid.UUID,
    player_id: uuid.UUID,
    db: Session = Depends(get_db),
) -> TeamGamesResponse:
    """Game-by-game breakdown for the team this player played on in this tournament, from the per-game
    `sessionHistory` Osirion reports (stored verbatim in PlacementResult.raw_stats). Every raw stat is passed
    through in `stats`; the common ones (placement, eliminations, points) are also lifted out."""
    result = (
        db.query(PlacementResult)
        .filter(PlacementResult.tournament_id == tournament_id, PlacementResult.player_id == player_id)
        .one_or_none()
    )
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No result for that player in this tournament")

    mates = [(result, db.get(Player, player_id))]
    if result.team_id:
        for other, p in (
            db.query(PlacementResult, Player)
            .options(defer(PlacementResult.raw_stats))
            .join(Player, Player.id == PlacementResult.player_id)
            .filter(
                PlacementResult.tournament_id == tournament_id,
                PlacementResult.team_id == result.team_id,
                PlacementResult.placement == result.placement,
                PlacementResult.player_id != player_id,
            )
            .all()
        ):
            mates.append((other, p))

    tournament = db.get(Tournament, tournament_id)
    progress = _game_progress(db, tournament) if tournament is not None else {"available": False}
    steps = progress.get("teams", {}).get(_team_key(result), {}) if progress.get("available") else {}
    game_numbers = progress.get("game_no", {}) if progress.get("available") else {}

    raw = result.raw_stats or {}
    games: list[GameStatResponse] = []
    for i, session in enumerate(raw.get("sessionHistory") or [], start=1):
        stats = session.get("trackedStats") or {}
        # Number games the way the whole tournament does (by game, not by this team's own list), so a team that sat a game out
        # still lines up with the Game Results tab.
        number = game_numbers.get(str(session.get("sessionId") or f"idx{i - 1}"), i)
        step = steps.get(number)
        pts = session.get("pointsEarned")
        if pts is None:
            pts = session.get("score")
        try:
            pts_dec = Decimal(str(pts)) if pts is not None else None
        except Exception:  # noqa: BLE001
            pts_dec = None
        ended = _first_present(session, ("endTime", "endedAt", "sessionEndTime", "endDate", "date"))
        games.append(
            GameStatResponse(
                game=number,
                game_points=step[0] if step else None,
                points_after=step[1] if step else None,
                position_after=step[2] if step else None,
                session_id=str(_first_present(session, ("sessionId", "matchId", "id")) or "") or None,
                ended_at=str(ended) if ended is not None else None,
                placement=_first_int(stats, _PLACEMENT_KEYS),
                eliminations=_first_int(stats, _ELIM_KEYS),
                points=pts_dec,
                stats={k: v for k, v in stats.items() if k in _KEPT_GAME_STATS},
            )
        )

    games.sort(key=lambda g: g.game)
    placements = [g.placement for g in games if g.placement is not None]
    elims = [g.eliminations for g in games if g.eliminations is not None]
    pts_list = [g.points for g in games if g.points is not None]
    return TeamGamesResponse(
        tournament_id=tournament_id,
        placement=result.placement,
        members=[
            TeamMemberResponse(player_id=p.id, gamertag=p.gamertag, is_verified=p.is_verified)
            for _, p in mates
            if p is not None
        ],
        games=games,
        games_played=len(games),
        wins=sum(1 for x in placements if x == 1),
        avg_placement=(Decimal(sum(placements)) / Decimal(len(placements))).quantize(Decimal("0.01")) if placements else None,
        total_eliminations=sum(elims) if elims else None,
        total_points=sum(pts_list, Decimal("0")) if pts_list else None,
        best_placement=min(placements) if placements else None,
        progress_available=bool(progress.get("available")),
    )


@router.get("/{tournament_id}/live-leaderboard", response_model=LiveLeaderboardResponse)
def get_live_leaderboard(
    tournament_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=200),
    db: Session = Depends(get_db),
) -> LiveLeaderboardResponse:
    """Current standings for one tournament, meant to be polled by the
    frontend while a tournament is in progress (see
    app/services/osirion_service.py -- results here reflect whatever the
    last background sync pulled, not true push/real-time; `last_synced_at`
    is what lets the UI show an honest "updated Xs ago" instead of
    claiming to be live). Works the same whether the tournament's results
    come from Osirion or manual admin entry -- `is_osirion_tracked` and
    `last_synced_at` are just null for the latter.

    Paginated -- some real tournaments place (and get PlacementResult rows
    for) thousands of competitors, not just a small curated lobby, and
    shipping every one of them on every 8s poll was both making the page
    unusably long and putting real load on the backend. Default page size
    100, matching the frontend's "more than 100 players -> paginate" rule.
    """
    tournament = db.get(Tournament, tournament_id)
    if tournament is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tournament not found")

    mapping = (
        db.query(OsirionTournamentMapping).filter(OsirionTournamentMapping.tournament_id == tournament_id).one_or_none()
    )

    # Group players into TEAMS first (a duo/squad is one row), then page over teams. raw_stats is the heavy per-game
    # JSON and isn't needed here.
    all_rows = (
        db.query(PlacementResult, Player)
        .options(defer(PlacementResult.raw_stats))
        .join(Player, Player.id == PlacementResult.player_id)
        .filter(PlacementResult.tournament_id == tournament_id)
        .order_by(PlacementResult.placement.asc(), PlacementResult.team_id.asc())
        .all()
    )
    all_teams = _group_teams(all_rows)
    total_entries = len(all_teams)
    page_teams = all_teams[(page - 1) * page_size: page * page_size]
    rows = [pair for team in page_teams for pair in team]

    return LiveLeaderboardResponse(
        tournament_id=tournament.id,
        tournament_name=tournament.name,
        tournament_status=tournament.status.value,
        phase=compute_tournament_phase(tournament.status, tournament.start_time, tournament.end_time, tournament.format_rules),
        is_osirion_tracked=mapping is not None,
        window_begin_time=mapping.window_begin_time if mapping else None,
        window_end_time=mapping.window_end_time if mapping else None,
        last_synced_at=mapping.last_synced_at if mapping else None,
        total_entries=total_entries,
        page=page,
        page_size=page_size,
        total_pages=max(1, -(-total_entries // page_size)),
        entries=[
            LiveLeaderboardEntry(
                player_id=player.id,
                gamertag=player.gamertag,
                is_verified=player.is_verified,
                placement=result.placement,
                points=result.points,
                eliminations=result.eliminations,
            )
            for result, player in rows
        ],
        teams=[
            LiveTeamEntry(
                placement=team[0][0].placement,
                team_id=team[0][0].team_id or None,
                points=team[0][0].points,
                eliminations=team[0][0].eliminations,
                members=[
                    LiveTeamMember(player_id=p.id, gamertag=p.gamertag, is_verified=p.is_verified) for _, p in team
                ],
            )
            for team in page_teams
        ],
    )


@router.get("/players/{player_id}/tournaments", response_model=PlayerTournamentHistoryResponse)
def get_player_tournaments(
    player_id: uuid.UUID,
    year: int = Query(2026, ge=2000, le=2100),
    db: Session = Depends(get_db),
) -> PlayerTournamentHistoryResponse:
    """Every tournament this player has a placement in (newest first) for the player profile, plus the dividend
    pool their `year` results generated. A paid event uses its real DividendPayout; an event without payout rows
    (backfilled history) is priced with the current economy settings and flagged as an estimate. Only FINALIZED
    events count toward the yearly totals."""
    player = db.get(Player, player_id)
    if player is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Player not found")

    rows = (
        db.query(PlacementResult, Tournament)
        .options(defer(PlacementResult.raw_stats))
        .join(Tournament, Tournament.id == PlacementResult.tournament_id)
        .filter(PlacementResult.player_id == player_id)
        .all()
    )

    def _when(t: Tournament) -> datetime:
        ts = t.start_time or t.created_at
        return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)

    rows.sort(key=lambda r: _when(r[1]), reverse=True)

    tournament_ids = [t.id for _, t in rows]
    field_players: dict = {}
    field_teams: dict = {}
    payouts: dict = {}
    if tournament_ids:
        for tid, n_rows, n_places in (
            db.query(
                PlacementResult.tournament_id,
                func.count(PlacementResult.id),
                func.count(func.distinct(PlacementResult.placement)),
            )
            .filter(PlacementResult.tournament_id.in_(tournament_ids))
            .group_by(PlacementResult.tournament_id)
            .all()
        ):
            field_players[tid] = n_rows
            field_teams[tid] = n_places
        payouts = {
            p.tournament_id: p
            for p in db.query(DividendPayout).filter(
                DividendPayout.player_id == player_id, DividendPayout.tournament_id.in_(tournament_ids)
            ).all()
        }

    entries: list[PlayerTournamentEntryResponse] = []
    year_pool = Decimal("0")
    year_per_share = Decimal("0")
    year_events = 0
    year_estimates = False
    for result, tournament in rows:
        payout = payouts.get(tournament.id)
        if payout is not None:
            pool, per_share, estimate = payout.total_pool_amount, payout.per_share_amount, False
        else:
            ctx = dividend_service.PoolContext(db, tournament)
            pool = ctx.pool_for(result, field_players.get(tournament.id, 1))
            per_share = ctx.per_share_for(pool, player.total_shares_outstanding)
            estimate = True
        entries.append(
            PlayerTournamentEntryResponse(
                tournament=TournamentResponse.model_validate(tournament),
                placement=result.placement,
                total_teams=field_teams.get(tournament.id, 1),
                points=result.points,
                eliminations=result.eliminations,
                pool_amount=pool,
                per_share_amount=per_share,
                is_estimate=estimate,
            )
        )
        if tournament.status == TournamentStatus.FINALIZED and _when(tournament).year == year:
            year_events += 1
            year_pool += pool or Decimal("0")
            year_per_share += per_share or Decimal("0")
            year_estimates = year_estimates or estimate

    return PlayerTournamentHistoryResponse(
        player_id=player_id,
        year=year,
        entries=entries,
        year_total_pool=year_pool,
        year_per_share=year_per_share,
        year_events=year_events,
        year_includes_estimates=year_estimates,
    )


@router.get("/players/{player_id}/history", response_model=list[PlacementResultResponse])
def get_player_tournament_history(player_id: uuid.UUID, db: Session = Depends(get_db)) -> list[PlacementResultResponse]:
    return (
        db.query(PlacementResult)
        .filter(PlacementResult.player_id == player_id)
        .order_by(PlacementResult.created_at.desc())
        .all()
    )
