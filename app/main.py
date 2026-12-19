"""FastAPI application — all routes."""

import asyncio
import html as _html
import math
import re
import statistics
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import httpx
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.base import BaseHTTPMiddleware

from app import ads, broadsheet, clock, crud, fog, looks, notify, seed_data, state, voting
from app.auth import (
    MEMBER_VIEW_COOKIE,
    build_authorization_url,
    create_session_token,
    exchange_code_for_user_info,
    get_current_user,
    get_or_create_user,
)
from app.config import settings
from app.database import AsyncSessionLocal, get_db
from app.models import Book, IdeaStatus, Meetup, MeetupRsvp, ReadBook, SeasonState, User


async def _background_checker() -> None:
    """Run deadline checks, 24h reminders, and 1h urgent reminders every 60 seconds."""
    while True:
        await asyncio.sleep(60)
        try:
            async with AsyncSessionLocal() as db:
                season = await crud.get_active_season(db)
                if season and season.state != SeasonState.complete:
                    await state.check_deadline_and_advance(db, season)
                    await state.check_24h_reminders(db, season)
                    await state.check_1h_reminders(db, season)
                meetup = await crud.get_active_meetup(db)
                if meetup and not meetup.finalized_option_id:
                    await state.check_meetup_24h_reminder(db, meetup)
                    await state.check_meetup_1h_reminder(db, meetup)
                    # Close an expired poll here rather than waiting for a page
                    # view to trigger it — nobody is browsing at 11pm.
                    await state.check_meetup_finalization(db, meetup)
                elif meetup:
                    await state.check_meetup_event_reminder(db, meetup)
        except Exception:
            pass  # fail silently — retries next iteration


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_background_checker())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


class NoCacheMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        if not request.url.path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store"
        return response


app = FastAPI(title="Stumbling Book Club", lifespan=lifespan)
app.add_middleware(NoCacheMiddleware)


app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")
templates.env.filters["unescape"] = _html.unescape
templates.env.globals["ALL_ADS"] = ads.ADS
templates.env.globals["LOOKS"] = looks.LOOKS
templates.env.globals["LOOK_FONT_URLS"] = looks.FONT_URLS
templates.env.globals["DEFAULT_LOOK"] = looks.default_look()
# Exposed so the admin panel can describe the real cadence rather than a
# hardcoded claim — the old copy promised "2–3x/week max", which the code has
# never enforced.
templates.env.globals["AD_MIN_GAP_SECONDS"] = ads.MIN_GAP_SECONDS
# Stored datetimes are naive UTC; every one a member reads goes through these.
templates.env.filters["localdt"] = clock.format_local
templates.env.filters["localtz"] = clock.format_local_tz
templates.env.filters["utciso"] = clock.utc_iso


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

_ROUND_LABELS = ["Final", "Semifinals", "Quarterfinals", "Round of 16", "Round of 32"]


def _total_rounds_for_books(n_books: int) -> int:
    """Number of bracket rounds needed for n_books."""
    if n_books < 2:
        return 1
    return math.ceil(math.log2(n_books))


async def is_login_allowed(db: AsyncSession, email: str) -> bool:
    """Return True if this email is permitted to log in.

    Priority order:
    1. ALLOWED_EMAILS env var includes this email → always allow (env var override / bootstrap).
    2. Email exists in the users table (admin pre-registered them) → allow.
    3. The users table is completely empty → allow (first-admin bootstrap).
    4. Otherwise → deny.

    This means the DB is the day-to-day source of truth: an admin adding a
    member via the admin panel is sufficient to grant them login access.
    ALLOWED_EMAILS only needs to contain the first admin's email for the
    initial bootstrap.
    """
    if settings.is_email_allowed(email):
        return True
    user_count = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    if user_count == 0:
        return True  # empty DB — let first admin in to bootstrap
    email_in_db = (
        await db.execute(select(User.id).where(func.lower(User.email) == email.strip().lower()))
    ).scalar_one_or_none()
    return email_in_db is not None


def build_round_names(max_round: int) -> dict[int, str]:
    """Map round numbers to display names based on total rounds in the bracket."""
    return {max_round - i: label for i, label in enumerate(_ROUND_LABELS) if max_round - i >= 1}


def _build_champion_run(matchups: list, winner_id: int) -> list[dict]:
    """The champion's path to victory: each real (non-bye) matchup it won, in order,
    with the opponent it beat and the vote split. Used for the winner reveal."""
    if not matchups:
        return []
    max_round = max(m.round for m in matchups)
    round_names = build_round_names(max_round)
    run = []
    for rnd in range(1, max_round + 1):
        m = next(
            (
                mm
                for mm in matchups
                if mm.round == rnd
                and mm.book_a_id != mm.book_b_id
                and winner_id in (mm.book_a_id, mm.book_b_id)
            ),
            None,
        )
        if not m:
            continue
        opponent = m.book_b if m.book_a_id == winner_id else m.book_a
        run.append(
            {
                "round_name": round_names.get(rnd, f"Round {rnd}"),
                "opponent": opponent,
                "champ_votes": sum(1 for v in m.votes if v.book_id == winner_id),
                "opp_votes": sum(1 for v in m.votes if v.book_id == opponent.id),
            }
        )
    return run


def matchup_tiebreaker(
    matchup: "BracketMatchup",  # noqa: F821
    prior_nominations: dict[int, int],
) -> str | None:
    """Return which tiebreaker decided a resolved matchup, or None if votes were decisive.

    Returns:
        None          — votes were not tied (or no votes cast)
        "veteran"     — tie broken by prior nomination count
        "first_vote"  — tie broken by earliest first-vote timestamp
    """
    if not matchup.votes or matchup.winner_id is None:
        return None
    votes_a = sum(1 for v in matchup.votes if v.book_id == matchup.book_a_id)
    votes_b = sum(1 for v in matchup.votes if v.book_id == matchup.book_b_id)
    if votes_a != votes_b:
        return None
    a_noms = prior_nominations.get(matchup.book_a_id, 0)
    b_noms = prior_nominations.get(matchup.book_b_id, 0)
    if a_noms != b_noms:
        return "veteran"
    return "first_vote"


def seed_tiebreakers(
    seeds: list,  # list[Seed]
    borda_scores: dict[int, int],
    prior_nominations: dict[int, int],
) -> dict[int, str | None]:
    """For each book_id in seeds, return which tiebreaker determined its seed position.

    Returns:
        {book_id: None}               — Borda score was unique (no tiebreaker needed)
        {book_id: "veteran"}          — tie broken by prior nomination count
        {book_id: "submission_order"} — tie broken by submission timestamp
    """
    from collections import defaultdict

    score_groups: dict[int, list] = defaultdict(list)
    for s in seeds:
        score_groups[borda_scores.get(s.book_id, 0)].append(s)

    result: dict[int, str | None] = {}
    for group in score_groups.values():
        if len(group) == 1:
            result[group[0].book_id] = None
            continue
        noms = {s.book_id: prior_nominations.get(s.book_id, 0) for s in group}
        reason = "veteran" if len(set(noms.values())) > 1 else "submission_order"
        # Only the book that WON the tiebreak (lowest seed number) gets the badge.
        winner_seed = min(group, key=lambda s: s.seed)
        for s in group:
            result[s.book_id] = reason if s.book_id == winner_seed.book_id else None
    return result


# ---------------------------------------------------------------------------
# Dependency helpers
# ---------------------------------------------------------------------------


async def get_user_or_none(request: Request, db: AsyncSession = Depends(get_db)) -> User | None:
    return await get_current_user(request, db)


async def require_user(request: Request, db: AsyncSession = Depends(get_db)) -> User:
    user = await get_current_user(request, db)
    if user is None:
        raise HTTPException(status_code=302, headers={"Location": "/auth/login"})
    return user


async def require_admin(request: Request, db: AsyncSession = Depends(get_db)) -> User:
    user = await get_current_user(request, db)
    if user is None:
        raise HTTPException(status_code=302, headers={"Location": "/auth/login"})
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user


async def _near_any_deadline(db: AsyncSession) -> bool:
    """True if the active season's current phase, or an unfinalized meetup,
    closes within the next hour. Used to hold back THE MONK ads — see
    monk-ads-plan.md's "never interrupt" list."""
    now = datetime.utcnow()
    season = await crud.get_active_season(db)
    if season is not None and season.state != SeasonState.complete:
        deadline = await state.get_current_deadline(db, season)
        if deadline and now < deadline < now + ads.NEAR_DEADLINE_BUFFER:
            return True
    meetup = await crud.get_active_meetup_shallow(db)
    if meetup is not None and not meetup.finalized_option_id:
        if now < meetup.deadline < now + ads.NEAR_DEADLINE_BUFFER:
            return True
    return False


async def get_pending_ad(db: AsyncSession, user: User) -> ads.Ad | None:
    """The THE MONK ad to show this member on this page load, if any.

    Only wire this into GET routes that are safe to interrupt — never /ranking
    or /bracket, never a POST/form-submit flow. This is the whole of the
    "never interrupt anything important" rule: an ad can only appear where it
    has been explicitly invited, so a page is safe by default and adding one
    is a deliberate act. That matters more the shorter ads.MIN_GAP_SECONDS
    gets, since the gap governs how often members are interrupted but not
    where.

    Currently invited on: /how-it-works, /submit, /complete, /history,
    /meetup, /settings, /ideas.
    """
    near_deadline = await _near_any_deadline(db)
    return await crud.get_pending_ad(db, user, near_deadline=near_deadline)


# ---------------------------------------------------------------------------
# Root
# ---------------------------------------------------------------------------


@app.get("/", response_class=HTMLResponse)
async def root(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_user_or_none),
):
    if user is None:
        return templates.TemplateResponse("landing.html", {"request": request})

    season = await crud.get_active_season(db)
    if season is not None:
        if season.state == SeasonState.submit:
            return RedirectResponse("/submit", status_code=302)
        elif season.state == SeasonState.ranking:
            return RedirectResponse("/ranking", status_code=302)
        elif season.state == SeasonState.bracket:
            return RedirectResponse("/bracket", status_code=302)
        elif season.state == SeasonState.complete:
            return RedirectResponse("/complete", status_code=302)

    # Truly no history — show the "no season" page (admin sees start button)
    return templates.TemplateResponse("no_season.html", {"request": request, "user": user})


@app.get("/how-it-works", response_class=HTMLResponse)
async def how_it_works(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_user_or_none),
):
    ad = await get_pending_ad(db, user) if user else None
    return templates.TemplateResponse(
        "how_it_works.html", {"request": request, "user": user, "ad": ad}
    )


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


@app.get("/auth/login")
async def auth_login():
    url = build_authorization_url()
    return RedirectResponse(url)


@app.get("/auth/callback")
async def auth_callback(
    request: Request,
    code: str,
    db: AsyncSession = Depends(get_db),
):
    try:
        user_info = await exchange_code_for_user_info(code)
    except Exception:
        raise HTTPException(status_code=400, detail="OAuth failed. Please try again.")

    email = user_info.get("email", "")
    if not await is_login_allowed(db, email):
        return RedirectResponse("/?error=not_invited", status_code=302)

    user = await get_or_create_user(db, user_info)
    if not user.is_active:
        return RedirectResponse("/?error=deactivated", status_code=302)

    token = create_session_token(user.id)

    response = RedirectResponse("/", status_code=302)
    response.set_cookie(
        "session",
        token,
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 30,
    )
    return response


@app.get("/auth/logout")
async def auth_logout():
    response = RedirectResponse("/", status_code=302)
    response.delete_cookie("session")
    return response


# ---------------------------------------------------------------------------
# Submit state
# ---------------------------------------------------------------------------


@app.get("/submit", response_class=HTMLResponse)
async def submit_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.submit:
        return RedirectResponse("/", status_code=302)

    is_spectator = not await crud.is_participant(db, season.id, user.id)
    my_book = await crud.get_book_submitted_by_user(db, user.id, season.id)
    waiting_on = await crud.users_who_havent_submitted(db, season.id)
    all_submissions = await crud.get_books_for_season(db, season.id)
    past_picks = (
        await crud.get_resubmittable_books(db, user.id, season.id)
        if not my_book and not is_spectator
        else []
    )
    promoted_past_picks = (
        await crud.get_promoted_past_picks(db, user.id, season.id)
        if not my_book and not is_spectator
        else []
    )

    deadline = season.submit_deadline
    ad = await get_pending_ad(db, user)

    return templates.TemplateResponse(
        "submit.html",
        {
            "request": request,
            "user": user,
            "season": season,
            "my_book": my_book,
            "waiting_on": waiting_on,
            "all_submissions": all_submissions,
            "past_picks": past_picks,
            "is_spectator": is_spectator,
            "ad": ad,
            "phase_deadline": deadline,
            "phase_name": "Submissions",
            "stepper_phase": "submit",
            "promoted_past_picks": promoted_past_picks,
        },
    )


@app.post("/submit", response_class=HTMLResponse)
async def submit_book(
    request: Request,
    title: str = Form(...),
    author: str = Form(...),
    page_count: int = Form(...),
    description: str | None = Form(None),
    cover_url: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.submit:
        return RedirectResponse("/", status_code=302)

    if not await crud.is_participant(db, season.id, user.id):
        return RedirectResponse("/submit", status_code=302)

    errors = []

    # Already submitted?
    existing = await crud.get_book_submitted_by_user(db, user.id, season.id)
    if existing:
        errors.append("You've already submitted a book this season.")

    # Page count limit
    if page_count > season.page_limit:
        errors.append(f"Book exceeds the {season.page_limit}-page limit ({page_count} pages).")

    # Description word limit
    if description and len(description.split()) > 120:
        errors.append("Description must be 120 words or fewer.")

    # Blocked?
    if not errors:
        blocked, reason = await crud.is_book_blocked(db, title, author, season.id)
        if blocked:
            errors.append(reason)

    if errors:
        waiting_on = await crud.users_who_havent_submitted(db, season.id)
        all_submissions = await crud.get_books_for_season(db, season.id)
        return templates.TemplateResponse(
            "submit.html",
            {
                "request": request,
                "user": user,
                "season": season,
                "my_book": None,
                "waiting_on": waiting_on,
                "all_submissions": all_submissions,
                "errors": errors,
                "stepper_phase": "submit",
                "form": {
                    "title": title,
                    "author": author,
                    "page_count": page_count,
                    "description": description,
                },
            },
        )

    # A picked suggestion already carries its cover; otherwise look one up.
    cover_url = trusted_cover_url(cover_url) or await fetch_cover_url(title, author)
    await crud.create_book(
        db,
        title,
        author,
        page_count,
        user.id,
        season.id,
        description=description or None,
        cover_url=cover_url,
    )
    await state.maybe_advance_from_submit(db, season)

    return RedirectResponse("/submit?toast=submitted", status_code=302)


@app.post("/submit/opt-out", response_class=HTMLResponse)
async def opt_out_of_season(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.submit:
        return RedirectResponse("/", status_code=302)

    # Can't opt out after submitting a book
    existing = await crud.get_book_submitted_by_user(db, user.id, season.id)
    if existing:
        return RedirectResponse("/submit", status_code=302)

    await crud.remove_participant(db, season.id, user.id)
    await state.maybe_advance_from_submit(db, season)
    return RedirectResponse("/?toast=opted_out", status_code=302)


# ---------------------------------------------------------------------------
# Ranking state
# ---------------------------------------------------------------------------


@app.get("/ranking", response_class=HTMLResponse)
async def ranking_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.ranking:
        return RedirectResponse("/", status_code=302)

    is_spectator = not await crud.is_participant(db, season.id, user.id)
    books = await crud.get_books_for_season(db, season.id)
    my_votes = await crud.get_borda_votes_for_user(db, user.id, season.id)
    waiting_on = await crud.users_who_havent_ranked(db, season.id)

    # If user already voted, show their ranking
    if my_votes:
        vote_map = {v.book_id: v.rank for v in my_votes}
        ranked_books = sorted(books, key=lambda b: vote_map.get(b.id, 999))
    else:
        ranked_books = books

    deadline = season.ranking_deadline

    return templates.TemplateResponse(
        "ranking.html",
        {
            "request": request,
            "user": user,
            "season": season,
            "books": ranked_books,
            "my_votes": my_votes,
            "waiting_on": waiting_on,
            "is_spectator": is_spectator,
            "phase_deadline": deadline,
            "phase_name": "Ranking",
            "stepper_phase": "ranking",
        },
    )


@app.post("/ranking", response_class=HTMLResponse)
async def submit_ranking(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.ranking:
        return RedirectResponse("/", status_code=302)

    if not await crud.is_participant(db, season.id, user.id):
        return RedirectResponse("/ranking", status_code=302)

    # Already ranked?
    existing = await crud.get_borda_votes_for_user(db, user.id, season.id)
    if existing:
        return RedirectResponse("/ranking", status_code=302)

    form_data = await request.form()
    # Expect fields named "rank_{book_id}" with integer values 1..N
    books = await crud.get_books_for_season(db, season.id)
    try:
        ranked: dict[int, int] = {}  # {book_id: rank}
        for book in books:
            rank_val = form_data.get(f"rank_{book.id}")
            if rank_val is None:
                raise ValueError(f"Missing rank for book {book.id}")
            ranked[book.id] = int(rank_val)
    except (ValueError, TypeError):
        return RedirectResponse("/ranking?error=invalid", status_code=302)

    # Validate all ranks 1..N, no duplicates
    ranks = list(ranked.values())
    n = len(books)
    if sorted(ranks) != list(range(1, n + 1)):
        return RedirectResponse("/ranking?error=invalid", status_code=302)

    # Save as ordered list (rank 1 first)
    ordered_ids = [book_id for book_id, _ in sorted(ranked.items(), key=lambda x: x[1])]
    await crud.save_borda_votes(db, user.id, season.id, ordered_ids)
    await state.maybe_advance_from_ranking(db, season)

    return RedirectResponse("/ranking?toast=ranked", status_code=302)


# ---------------------------------------------------------------------------
# Bracket state
# ---------------------------------------------------------------------------


@app.get("/bracket", response_class=HTMLResponse)
async def bracket_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.bracket:
        return RedirectResponse("/", status_code=302)

    # Self-heal: if all matchups are resolved but season isn't complete,
    # rebuild the missing next round.
    await state.maybe_advance_bracket_round(db, season)

    is_spectator = not await crud.is_participant(db, season.id, user.id)
    current_round = await crud.get_current_bracket_round(db, season.id)
    all_matchups = await crud.get_matchups_for_season(db, season.id)
    seeds = await crud.get_seeds_for_season(db, season.id)
    waiting_on = await crud.users_who_havent_voted_round(db, season.id, current_round)

    # Which matchups has this user voted on?
    user_votes: dict[int, int] = {}  # {matchup_id: book_id}
    if not is_spectator:
        for matchup in all_matchups:
            vote = await crud.get_bracket_vote(db, user.id, matchup.id)
            if vote:
                user_votes[matchup.id] = vote.book_id

    # Count books actually in the bracket (excludes relegated books)
    bracket_book_ids = {m.book_a_id for m in all_matchups} | {m.book_b_id for m in all_matchups}
    n_bracket_books = len(bracket_book_ids) if bracket_book_ids else len(seeds)
    total_rounds = _total_rounds_for_books(n_bracket_books)
    round_names = build_round_names(total_rounds)

    # Build seed lookup: book_id -> seed number
    seed_map = {s.book_id: s.seed for s in seeds}

    # Relegated books: seeded but not in any matchup
    relegated_seeds = [s for s in seeds if s.book_id not in bracket_book_ids]

    prior_nominations = await crud.get_prior_nomination_counts(db, season.id)
    matchup_tiebreakers = {m.id: matchup_tiebreaker(m, prior_nominations) for m in all_matchups}

    deadline = await state.get_current_deadline(db, season)

    return templates.TemplateResponse(
        "bracket.html",
        {
            "request": request,
            "user": user,
            "season": season,
            "matchups": all_matchups,
            "current_round": current_round,
            "seeds": seeds,
            "seed_map": seed_map,
            "user_votes": user_votes,
            "waiting_on": waiting_on,
            "round_names": round_names,
            "total_rounds": total_rounds,
            "prior_nominations": prior_nominations,
            "matchup_tiebreakers": matchup_tiebreakers,
            "is_spectator": is_spectator,
            "phase_deadline": deadline,
            "phase_name": "Bracket voting",
            "stepper_phase": "bracket",
            "relegated_seeds": relegated_seeds,
        },
    )


@app.post("/bracket/vote/{matchup_id}", response_class=HTMLResponse)
async def bracket_vote(
    matchup_id: int,
    book_id: int = Form(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.bracket:
        return RedirectResponse("/", status_code=302)

    if not await crud.is_participant(db, season.id, user.id):
        return RedirectResponse("/bracket", status_code=302)

    matchup = await crud.get_matchup_by_id(db, matchup_id)
    if matchup is None or matchup.season_id != season.id:
        raise HTTPException(status_code=404, detail="Matchup not found.")

    # Only allow voting on current round
    current_round = await crud.get_current_bracket_round(db, season.id)
    if matchup.round != current_round:
        return RedirectResponse("/bracket", status_code=302)

    # Prevent double vote
    existing = await crud.get_bracket_vote(db, user.id, matchup_id)
    if existing:
        return RedirectResponse("/bracket", status_code=302)

    # Validate book_id is in this matchup
    if book_id not in (matchup.book_a_id, matchup.book_b_id):
        raise HTTPException(status_code=400, detail="Invalid book choice.")

    await crud.save_bracket_vote(db, user.id, matchup_id, book_id)
    await state.maybe_advance_bracket_round(db, season)

    return RedirectResponse("/bracket", status_code=302)


@app.post("/bracket/vote-all", response_class=HTMLResponse)
async def bracket_vote_all(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    """Submit all bracket votes for the current round at once."""
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.bracket:
        return RedirectResponse("/", status_code=302)

    current_round = await crud.get_current_bracket_round(db, season.id)
    form_data = await request.form()

    # Collect vote_{matchup_id} = book_id fields
    for key, value in form_data.items():
        if not key.startswith("vote_"):
            continue
        try:
            matchup_id = int(key.removeprefix("vote_"))
            book_id = int(value)
        except (ValueError, TypeError):
            continue

        matchup = await crud.get_matchup_by_id(db, matchup_id)
        if matchup is None or matchup.season_id != season.id:
            continue
        if matchup.round != current_round:
            continue
        existing = await crud.get_bracket_vote(db, user.id, matchup_id)
        if existing:
            continue
        if book_id not in (matchup.book_a_id, matchup.book_b_id):
            continue

        await crud.save_bracket_vote(db, user.id, matchup_id, book_id)

    await state.maybe_advance_bracket_round(db, season)
    return RedirectResponse("/bracket?toast=voted", status_code=302)


# ---------------------------------------------------------------------------
# Complete state
# ---------------------------------------------------------------------------


@app.get("/complete", response_class=HTMLResponse)
async def complete_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_most_recent_complete_season(db)
    winner_book = None
    champion_run = []
    meetup_ctx: dict = {"meetup": None}
    progress_ctx: dict = {"reading_progress": [], "my_progress": 0}
    discussion_ctx: dict = {"discussion": [], "my_page": 0, "book_pages": 0, "fogged_count": 0}
    if season:
        winner_book = await crud.get_winner_book_for_season(db, season.id)
        # The meetup poll / RSVP section renders inline on this page so members
        # can vote and RSVP right where the winner is announced.
        meetup_ctx = await _build_meetup_context(db, user)
        progress_ctx = await _build_reading_progress_context(db, season.id, user)
        discussion_ctx = await _build_discussion_context(
            db, season, winner_book, user, progress_ctx["my_progress"]
        )

        if winner_book:
            champion_run = _build_champion_run(
                await crud.get_matchups_for_season(db, season.id), winner_book.id
            )

    ad = await get_pending_ad(db, user)

    return templates.TemplateResponse(
        "complete.html",
        {
            "request": request,
            "user": user,
            "season": season,
            "winner_book": winner_book,
            "champion_run": champion_run,
            "stepper_phase": "complete",
            "ad": ad,
            **meetup_ctx,
            **progress_ctx,
            **discussion_ctx,
        },
    )


async def _build_reading_progress_context(db: AsyncSession, season_id: int, user: User) -> dict:
    """Reading-progress entries for the season, leaderboard-sorted.

    Only people who've actually started (percent > 0) appear — a wall of names
    all sitting at 0% is noise, and it's usually stale non-checkins rather than
    a genuine standing. Everyone still gets their own slider regardless via
    `my_progress`, so a reader at 0% can check in and then show up.
    """
    progress_rows = await crud.get_reading_progress_for_season(db, season_id)
    percent_by_user = {p.user_id: p.percent for p in progress_rows}

    entries = [{"user": p.user, "percent": p.percent} for p in progress_rows if p.percent > 0]
    entries.sort(key=lambda e: (-e["percent"], e["user"].visible_name.lower()))

    return {
        "reading_progress": entries,
        "my_progress": percent_by_user.get(user.id, 0),
    }


@app.post("/reading-progress", response_class=HTMLResponse)
async def update_reading_progress(
    percent: int = Form(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_most_recent_complete_season(db)
    if season:
        await crud.upsert_reading_progress(db, season.id, user.id, max(0, min(100, percent)))
    return RedirectResponse("/complete#progress", status_code=302)


# ---------------------------------------------------------------------------
# Discussion (page-anchored, spoiler-fogged)
# ---------------------------------------------------------------------------


def _reader_page(winner_book: Book | None, percent: int) -> int:
    """Turn a reader's stored percentage into a page number."""
    pages = getattr(winner_book, "page_count", 0) or 0
    return round(pages * max(0, min(100, percent)) / 100)


async def _build_discussion_context(
    db: AsyncSession,
    season,
    winner_book: Book | None,
    user: User,
    my_percent: int,
) -> dict:
    """Thread list with every body already fogged for this particular reader.

    Fogging happens here rather than in the template so the real text of a post
    the reader hasn't reached never reaches the browser at all.
    """
    empty = {
        "discussion": [],
        "my_page": 0,
        "book_pages": 0,
        "fogged_count": 0,
        "read_book": None,
        "wall_quotes": [],
    }
    if season is None or winner_book is None:
        return empty

    my_page = _reader_page(winner_book, my_percent)
    posts = await crud.get_discussion_for_season(db, season.id)

    def prepare(item, item_distance: int) -> dict:
        fogged = fog.fog_text(item.body, item_distance, seed=item.id)
        return {"post": item, "body": fogged, "fogged": fogged.is_fogged}

    entries = []
    fogged_count = 0
    for post in posts:
        # Distance from the anchor, not from the parent — your own post stays
        # readable to you, but a stranger's reply on the same thread does not.
        distance = post.anchor_page - my_page
        own_distance = 0 if post.user_id == user.id else distance

        entry = prepare(post, own_distance)
        if entry["fogged"]:
            fogged_count += 1

        # The passage the post opened from, fogged like the post itself. The
        # quote's own author always reads it clean, whoever wrote the post.
        entry["quote_body"] = (
            fog.fog_text(
                post.quote.text,
                0 if post.quote.user_id == user.id else distance,
                seed=post.quote.id,
            )
            if post.quote
            else None
        )

        entry["replies"] = [
            prepare(reply, 0 if reply.user_id == user.id else distance)
            for reply in sorted(post.replies, key=lambda r: r.created_at)
        ]
        entries.append(entry)

    # Snapshot of the book's quote wall for the landing page: newest few,
    # fogged for this reader, with a link through to the full wall.
    read_book = await crud.get_read_book_for_season(db, season.id)
    wall_quotes = []
    if read_book is not None:
        for q in await crud.get_quotes_for_book(db, read_book.id):
            wall_quotes.append(
                {
                    "quote": q,
                    "body": fog.fog_text(
                        q.text,
                        0 if q.user_id == user.id else q.page - my_page,
                        seed=q.id,
                    ),
                }
            )
        wall_quotes.sort(key=lambda e: e["quote"].created_at, reverse=True)
        wall_quotes = wall_quotes[:3]
        for entry in wall_quotes:
            entry["fogged"] = entry["body"].is_fogged

    return {
        "discussion": entries,
        "my_page": my_page,
        "book_pages": winner_book.page_count or 0,
        "fogged_count": fogged_count,
        "read_book": read_book,
        "wall_quotes": wall_quotes,
    }


@app.post("/discussion", response_class=HTMLResponse)
async def create_discussion_post(
    body: str = Form(...),
    anchor_page: int = Form(...),
    quote_text: str = Form(""),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_most_recent_complete_season(db)
    body = body.strip()
    if season and body:
        winner_book = await crud.get_winner_book_for_season(db, season.id)
        pages = (winner_book.page_count if winner_book else 0) or 0
        page = max(0, min(anchor_page, pages))

        # A post can open from a passage. The quote lands on the book's wall
        # (it outlives the season) and the post points at it, so the two
        # surfaces cross-link.
        quote_id = None
        quote_text = quote_text.strip()[:1000]
        if quote_text:
            read_book = await crud.get_read_book_for_season(db, season.id)
            if read_book is not None:
                quote = await crud.create_book_quote(db, read_book.id, user.id, page, quote_text)
                quote_id = quote.id

        await crud.create_discussion_post(db, season.id, user.id, page, body, quote_id=quote_id)
    return RedirectResponse("/complete#discussion", status_code=302)


@app.post("/discussion/{post_id}/reply", response_class=HTMLResponse)
async def reply_to_discussion_post(
    post_id: int,
    body: str = Form(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_most_recent_complete_season(db)
    body = body.strip()
    if season and body:
        # anchor_page is ignored for replies — crud takes the parent's.
        await crud.create_discussion_post(db, season.id, user.id, 0, body, parent_id=post_id)
    return RedirectResponse("/complete#discussion", status_code=302)


@app.post("/discussion/{post_id}/delete", response_class=HTMLResponse)
async def delete_discussion_post(
    post_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    post = await crud.get_discussion_post(db, post_id)
    if post and (post.user_id == user.id or user.is_admin):
        await crud.delete_discussion_post(db, post_id)
    return RedirectResponse("/complete#discussion", status_code=302)


@app.get("/history", response_class=HTMLResponse)
async def history_page(
    request: Request,
    tab: str = "seasons",
    submitted: int = 0,
    duplicate: int = 0,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    complete_seasons = await crud.get_complete_seasons(db)
    seasons_with_winners = []
    for s in complete_seasons:
        winner = await crud.get_winner_book_for_season(db, s.id)
        seasons_with_winners.append((s, winner))

    read_books = []
    avg_ratings: dict[int, float] = {}
    review_counts: dict[int, int] = {}
    if tab == "books":
        read_books = await crud.get_approved_read_books(db)
        avg_ratings = await crud.get_average_ratings(db)
        review_counts = await crud.get_review_counts(db)

    ad = await get_pending_ad(db, user)

    return templates.TemplateResponse(
        "history.html",
        {
            "request": request,
            "user": user,
            "seasons_with_winners": seasons_with_winners,
            "read_books": read_books,
            "avg_ratings": avg_ratings,
            "review_counts": review_counts,
            "tab": tab,
            "submitted": submitted,
            "duplicate": duplicate,
            "ad": ad,
        },
    )


@app.post("/history/suggest-book", response_class=HTMLResponse)
async def suggest_read_book(
    title: str = Form(...),
    author: str = Form(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    title = title.strip()
    author = author.strip()
    if title and author:
        if await crud.is_read_book_duplicate(db, title, author):
            return RedirectResponse("/history?tab=books&duplicate=1", status_code=302)
        cover_url = await fetch_cover_url(title, author)
        await crud.submit_read_book(db, title, author, user.id, cover_url=cover_url)
    return RedirectResponse("/history?tab=books&submitted=1", status_code=302)


@app.get("/history/{season_id}", response_class=HTMLResponse)
async def history_season_page(
    season_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_season_by_id(db, season_id)
    if season is None or season.state != SeasonState.complete:
        raise HTTPException(status_code=404, detail="Season not found.")

    books = await crud.get_books_for_season(db, season_id)
    seeds = await crud.get_seeds_for_season(db, season_id)
    matchups = await crud.get_matchups_for_season(db, season_id)
    winner_book = await crud.get_winner_book_for_season(db, season_id)
    # Count books actually in the bracket (excludes relegated books)
    bracket_book_ids = {m.book_a_id for m in matchups} | {m.book_b_id for m in matchups}
    n_bracket_books = len(bracket_book_ids) if bracket_book_ids else len(books)
    total_rounds = _total_rounds_for_books(n_bracket_books)
    round_names = build_round_names(total_rounds)

    # Borda scores: (N_books - rank) per vote, summed per book
    all_borda_votes = await crud.get_all_borda_votes_for_season(db, season_id)
    borda_scores: dict[int, int] = {}
    for vote in all_borda_votes:
        borda_scores[vote.book_id] = borda_scores.get(vote.book_id, 0) + (len(books) - vote.rank)

    prior_nominations = await crud.get_prior_nomination_counts(db, season_id)
    matchup_ties = {m.id: matchup_tiebreaker(m, prior_nominations) for m in matchups}
    seed_ties = seed_tiebreakers(seeds, borda_scores, prior_nominations)

    # Playoff performance tier for subtle row coloring in the seeds table.
    # Tiers: "winner" | "final" | "semi" | "early" | "relegated"
    book_playoff: dict[int, str] = {}
    if matchups and winner_book:
        max_round = max(m.round for m in matchups)
        for book in books:
            bid = book.id
            if bid == winner_book.id:
                book_playoff[bid] = "winner"
            elif bid not in bracket_book_ids:
                book_playoff[bid] = "relegated"
            else:
                lost_round = 0
                for m in matchups:
                    if m.book_a_id == m.book_b_id:
                        continue
                    if bid in (m.book_a_id, m.book_b_id) and m.winner_id and m.winner_id != bid:
                        lost_round = max(lost_round, m.round)
                if lost_round == max_round:
                    book_playoff[bid] = "final"
                elif lost_round == max_round - 1:
                    book_playoff[bid] = "semi"
                else:
                    book_playoff[bid] = "early"

    return templates.TemplateResponse(
        "history_season.html",
        {
            "request": request,
            "user": user,
            "season": season,
            "books": books,
            "seeds": seeds,
            "matchups": matchups,
            "winner_book": winner_book,
            "round_names": round_names,
            "borda_scores": borda_scores,
            "prior_nominations": prior_nominations,
            "total_rounds": total_rounds,
            "matchup_tiebreakers": matchup_ties,
            "seed_tiebreakers": seed_ties,
            "book_playoff": book_playoff,
        },
    )


@app.get("/history/book/{read_book_id}", response_class=HTMLResponse)
async def book_detail_page(
    read_book_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    rb = await db.get(ReadBook, read_book_id)
    if rb is None or rb.pending:
        raise HTTPException(status_code=404, detail="Book not found.")

    reviews = await crud.get_reviews_for_book(db, read_book_id)
    my_review = next((r for r in reviews if r.user_id == user.id), None)
    avg_rating = round(sum(r.rating for r in reviews) / len(reviews), 1) if reviews else None

    my_page = await crud.get_reader_position(db, rb, user.id)
    percent = (
        None if rb.season_id is None else await crud.get_reading_progress(db, rb.season_id, user.id)
    )
    # Reviews are a verdict on the whole book, so they're withheld until you've
    # finished rather than compared against a page. Unknown progress counts as
    # finished — most books here were read long ago.
    finished = percent is None or percent >= 100

    quote_rows = await crud.get_quotes_for_book(db, read_book_id)
    # Which quotes opened a discussion thread, so each can link back to it.
    post_by_quote = await crud.get_discussion_post_ids_for_quotes(db, [q.id for q in quote_rows])
    quotes = [
        {
            "quote": q,
            "body": fog.fog_text(
                q.text,
                0 if (my_page is None or q.user_id == user.id) else q.page - my_page,
                seed=q.id,
            ),
            "discussion_post_id": post_by_quote.get(q.id),
        }
        for q in quote_rows
    ]
    for entry in quotes:
        entry["fogged"] = entry["body"].is_fogged

    return templates.TemplateResponse(
        "book_detail.html",
        {
            "request": request,
            "user": user,
            "book": rb,
            "reviews": reviews,
            "my_review": my_review,
            "avg_rating": avg_rating,
            "quotes": quotes,
            "my_page": my_page,
            "finished": finished,
        },
    )


@app.post("/history/book/{read_book_id}/quote", response_class=HTMLResponse)
async def add_book_quote(
    read_book_id: int,
    text: str = Form(...),
    page: int = Form(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    rb = await db.get(ReadBook, read_book_id)
    if rb is None or rb.pending:
        raise HTTPException(status_code=404, detail="Book not found.")
    text = text.strip()[:1000]
    if text:
        await crud.create_book_quote(
            db, read_book_id, user.id, min(page, rb.page_count or page), text
        )
    return RedirectResponse(f"/history/book/{read_book_id}#quotes", status_code=302)


@app.post("/history/book/{read_book_id}/quote/{quote_id}/delete", response_class=HTMLResponse)
async def delete_book_quote(
    read_book_id: int,
    quote_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    quote = await crud.get_book_quote(db, quote_id)
    if quote and (quote.user_id == user.id or user.is_admin):
        await crud.delete_book_quote(db, quote_id)
    return RedirectResponse(f"/history/book/{read_book_id}#quotes", status_code=302)


@app.post("/history/book/{read_book_id}/review", response_class=HTMLResponse)
async def save_book_review(
    read_book_id: int,
    rating: int = Form(...),
    review_text: str = Form(""),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    rb = await db.get(ReadBook, read_book_id)
    if rb is None or rb.pending:
        raise HTTPException(status_code=404, detail="Book not found.")
    if not 1 <= rating <= 5:
        raise HTTPException(status_code=422, detail="Rating must be 1–5.")
    text = review_text.strip()[:2500] or None
    await crud.save_review(db, read_book_id, user.id, rating, text)
    return RedirectResponse(f"/history/book/{read_book_id}", status_code=302)


# ---------------------------------------------------------------------------
# Partials (HTMX polling) and API helpers
# ---------------------------------------------------------------------------


@app.post("/api/suggest-description", response_class=HTMLResponse)
async def suggest_description(
    title: str = Form(...),
    author: str = Form(...),
    _user: User = Depends(require_user),
):
    """Return a pre-filled description textarea via HTMX swap."""
    css = (
        "w-full border border-forest-200 rounded-lg px-3 py-2 text-sm "
        "focus:outline-none focus:ring-2 focus:ring-forest-400 text-forest-900"
    )
    try:
        from google import genai as google_genai

        client = google_genai.Client(api_key=settings.gemini_api_key)
        result = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=(
                f"Write exactly 2 sentences describing the book '{title}' by {author}. "
                "Be concise and informative. Do NOT reveal plot twists, endings, or spoilers. "
                "Focus on premise and themes only. No preamble, no quotes around your answer."
            ),
        )
        text = result.text.strip()
    except Exception:
        text = ""
    text = _html.escape(text)
    attrs = 'id="description" name="description" rows="3" maxlength="700"'
    return HTMLResponse(f'<textarea {attrs} class="{css}">{text}</textarea>')


def _cover_url_from_id(cover_i: int | None) -> str | None:
    """Build an OpenLibrary cover image URL from a cover id."""
    if not cover_i:
        return None
    return f"https://covers.openlibrary.org/b/id/{cover_i}-L.jpg"


# Only covers we built ourselves from an OpenLibrary cover id are trusted when
# a browser sends one back (the submit form keeps the picked suggestion's cover).
_OPENLIBRARY_COVER_RE = re.compile(r"^https://covers\.openlibrary\.org/b/id/\d+-L\.jpg$")


def trusted_cover_url(url: str | None) -> str | None:
    """`url` if it is an OpenLibrary cover URL in the shape we build, else None."""
    url = (url or "").strip()
    return url if _OPENLIBRARY_COVER_RE.match(url) else None


def _name_tokens(name: str) -> list[str]:
    """Lowercase name parts, apostrophes and punctuation dropped: "Flann O'Brien"
    -> ["flann", "obrien"]. Short parts (initials, "de") are skipped."""
    parts = [re.sub(r"[^a-z0-9]", "", p) for p in name.lower().split()]
    return [p for p in parts if len(p) >= 3]


def _pick_cover(docs: list[dict], author: str, *, require_author: bool) -> str | None:
    """First result that has a cover. When the search ignored the author
    (title-only fallback), also require one part of the typed author's name to
    appear in the result's authors, so a same-titled stranger doesn't win."""
    wanted = _name_tokens(author)
    for doc in docs:
        if not doc.get("cover_i"):
            continue
        if require_author and wanted:
            have = re.sub(r"[^a-z0-9]", "", " ".join(doc.get("author_name") or []).lower())
            if not any(token in have for token in wanted):
                continue
        return _cover_url_from_id(doc["cover_i"])
    return None


async def fetch_cover_url(title: str, author: str) -> str | None:
    """Look up a book cover on OpenLibrary. Best-effort: returns None on any
    failure so a missing cover never blocks a submission.

    The search is literal, so a typo or missing apostrophe in the author
    ("Flann OBrien") or a subtitle in the title finds nothing. Try, in order,
    stopping at the first cover: title + author, the title without its
    subtitle + author, then the title alone (checked against the author's name).
    """
    title = " ".join(title.split())
    author = " ".join(author.split())
    if not title:
        return None
    short_title = re.split(r"\s*[:(]", title, maxsplit=1)[0].strip() or title

    attempts = [(title, author)]
    if short_title != title:
        attempts.append((short_title, author))
    if author:
        attempts.append((short_title, ""))

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            for query_title, query_author in attempts:
                params = {
                    "title": query_title,
                    "lang": "eng",
                    "limit": 5,
                    "fields": "cover_i,author_name",
                }
                if query_author:
                    params["author"] = query_author
                resp = await client.get("https://openlibrary.org/search.json", params=params)
                resp.raise_for_status()
                docs = resp.json().get("docs", [])
                url = _pick_cover(docs, author, require_author=not query_author)
                if url:
                    return url
    except Exception:
        return None
    return None


async def backfill_book_covers(db: AsyncSession, *, sleep_seconds: float = 0.0) -> tuple[int, int]:
    """Look up covers for every season book AND read book missing one.
    Returns (updated, total_missing).

    Idempotent: only touches rows where cover_url IS NULL, and a failed lookup
    leaves the row unchanged (it keeps the placeholder)."""
    book_result = await db.execute(select(Book).where(Book.cover_url.is_(None)))
    rb_result = await db.execute(select(ReadBook).where(ReadBook.cover_url.is_(None)))
    rows = list(book_result.scalars().all()) + list(rb_result.scalars().all())
    updated = 0
    for row in rows:
        url = await fetch_cover_url(row.title, row.author)
        if url:
            row.cover_url = url
            updated += 1
        if sleep_seconds:
            await asyncio.sleep(sleep_seconds)
    await db.commit()
    return updated, len(rows)


@app.get("/api/book-search")
async def book_search(
    q: str = "",
    _user: User = Depends(require_user),
):
    """Proxy OpenLibrary search for autocomplete suggestions."""
    q = q.strip()
    if len(q) < 3:
        return []

    async with httpx.AsyncClient(timeout=5.0) as client:
        try:
            resp = await client.get(
                "https://openlibrary.org/search.json",
                params={
                    "title": q,
                    "lang": "eng",
                    "limit": 5,
                    "fields": "title,author_name,number_of_pages_median,cover_i",
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception:
            return []

    results = []
    for doc in data.get("docs", [])[:5]:
        title = doc.get("title", "")
        authors = doc.get("author_name", [])
        pages = doc.get("number_of_pages_median")
        results.append(
            {
                "title": title,
                "author": authors[0] if authors else "",
                "page_count": pages,
                "cover_url": _cover_url_from_id(doc.get("cover_i")),
            }
        )
    return results


@app.get("/partials/waiting-on", response_class=HTMLResponse)
async def waiting_on_partial(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_active_season(db)
    if season is None:
        return HTMLResponse("")

    if season.state == SeasonState.submit:
        waiting = await crud.users_who_havent_submitted(db, season.id)
    elif season.state == SeasonState.ranking:
        waiting = await crud.users_who_havent_ranked(db, season.id)
    elif season.state == SeasonState.bracket:
        current_round = await crud.get_current_bracket_round(db, season.id)
        waiting = await crud.users_who_havent_voted_round(db, season.id, current_round)
    else:
        waiting = []

    return templates.TemplateResponse(
        "partials/waiting_on.html",
        {"request": request, "waiting_on": waiting},
    )


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    read_books = await crud.get_all_read_books(db)
    pending_read_books = await crud.get_pending_read_books(db)
    all_seasons = await crud.get_all_seasons_with_books(db)
    all_users = await crud.get_all_users(db)
    active_season = await crud.get_active_season(db)

    season_participants = []
    season_non_participants = []
    if active_season:
        season_participants = await crud.get_participants_for_season(db, active_season.id)
        participant_ids = {u.id for u in season_participants}
        season_non_participants = [u for u in all_users if u.id not in participant_ids]

    # Users whose emails aren't covered by the ALLOWED_EMAILS env var.
    # These users can still log in (DB membership grants access), but if
    # the admin thinks ALLOWED_EMAILS is the gatekeeper they should know.
    # Only computed when ALLOWED_EMAILS is actually set (empty = allow all).
    allowlist_gaps = (
        [u for u in all_users if not settings.is_email_allowed(u.email)]
        if settings.allowed_emails.strip()
        else []
    )

    # Check if most recent complete season has a meetup
    latest_complete = await crud.get_most_recent_complete_season(db)
    has_meetup = False
    if latest_complete:
        existing = await crud.get_active_meetup(db)
        has_meetup = existing is not None

    # Preview the exact books that would be auto-promoted into a new season.
    # Mirrors the logic in create_season: top N by Borda seed from the most
    # recent completed season, excluding the bracket winner.
    promotable_books = []
    if settings.promotion_count > 0 and latest_complete:
        promotable_books = await crud.get_promotable_books(
            db, latest_complete.id, settings.promotion_count
        )

    # God mode context — state-aware data for admin-on-behalf-of-user actions
    god_mode: dict = {}
    if active_season and active_season.state != SeasonState.complete:
        if active_season.state == SeasonState.submit:
            god_mode["not_submitted"] = await crud.users_who_havent_submitted(db, active_season.id)
        elif active_season.state == SeasonState.ranking:
            god_mode["not_ranked"] = await crud.users_who_havent_ranked(db, active_season.id)
            god_mode["books"] = await crud.get_books_for_season(db, active_season.id)
        elif active_season.state == SeasonState.bracket:
            current_round = await crud.get_current_bracket_round(db, active_season.id)
            god_mode["not_voted"] = await crud.users_who_havent_voted_round(
                db, active_season.id, current_round
            )
            god_mode["matchups"] = await crud.get_matchups_for_round(
                db, active_season.id, current_round
            )
            god_mode["current_round"] = current_round

    # Compute nudge cooldown status
    nudge_cooldown_remaining = None
    if active_season and active_season.last_nudge_at:
        elapsed = datetime.utcnow() - active_season.last_nudge_at
        cooldown = timedelta(minutes=settings.nudge_cooldown_minutes)
        if elapsed < cooldown:
            nudge_cooldown_remaining = int((cooldown - elapsed).total_seconds() / 60) + 1

    # Current phase deadline
    current_deadline = None
    if active_season and active_season.state != SeasonState.complete:
        current_deadline = await state.get_current_deadline(db, active_season)

    # Waiting-on list (for nudge button display)
    waiting_on: list = []
    if active_season and active_season.state == SeasonState.submit:
        waiting_on = god_mode.get("not_submitted", [])
    elif active_season and active_season.state == SeasonState.ranking:
        waiting_on = god_mode.get("not_ranked", [])
    elif active_season and active_season.state == SeasonState.bracket:
        waiting_on = god_mode.get("not_voted", [])

    return templates.TemplateResponse(
        "admin.html",
        {
            "request": request,
            "user": user,
            "read_books": read_books,
            "pending_read_books": pending_read_books,
            "all_seasons": all_seasons,
            "all_users": all_users,
            "active_season": active_season,
            "season_participants": season_participants,
            "season_non_participants": season_non_participants,
            "allowlist_gaps": allowlist_gaps,
            "god_mode": god_mode,
            "latest_complete": latest_complete,
            "has_meetup": has_meetup,
            "promotion_count": settings.promotion_count,
            "promotable_books": promotable_books,
            "dev_tools_enabled": settings.dev_tools_enabled,
            "nudge_cooldown_remaining": nudge_cooldown_remaining,
            "waiting_on": waiting_on,
            "current_deadline": current_deadline,
            "default_submit_days": settings.default_submit_days,
            "default_ranking_days": settings.default_ranking_days,
            "default_bracket_round_hours": settings.default_bracket_round_hours,
            "ads_enabled": (await crud.get_app_settings(db)).ads_enabled,
        },
    )


@app.post("/admin/create-meetup", response_class=HTMLResponse)
async def admin_create_meetup(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    """Manually create a meetup poll for the most recent completed season."""
    season = await crud.get_most_recent_complete_season(db)
    if not season:
        return RedirectResponse("/admin", status_code=302)

    existing = await crud.get_active_meetup(db)
    if existing and existing.season_id == season.id:
        return RedirectResponse("/admin", status_code=302)

    await state.create_meetup_with_defaults(db, season.id, user.id)
    return RedirectResponse("/admin", status_code=302)


# ---------------------------------------------------------------------------
# God Mode — admin acts on behalf of any user
# ---------------------------------------------------------------------------


@app.post("/admin/god-mode/submit", response_class=HTMLResponse)
async def god_mode_submit(
    user_id: int = Form(...),
    title: str = Form(...),
    author: str = Form(...),
    page_count: int = Form(...),
    description: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.submit:
        return RedirectResponse("/admin", status_code=302)

    existing = await crud.get_book_submitted_by_user(db, user_id, season.id)
    if existing:
        return RedirectResponse("/admin", status_code=302)

    if page_count > season.page_limit:
        return RedirectResponse("/admin", status_code=302)

    blocked, _ = await crud.is_book_blocked(db, title, author, season.id)
    if blocked:
        return RedirectResponse("/admin", status_code=302)

    cover_url = await fetch_cover_url(title, author)
    await crud.create_book(
        db,
        title,
        author,
        page_count,
        user_id,
        season.id,
        description=description or None,
        cover_url=cover_url,
    )
    await state.maybe_advance_from_submit(db, season)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/god-mode/rank", response_class=HTMLResponse)
async def god_mode_rank(
    request: Request,
    user_id: int = Form(...),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.ranking:
        return RedirectResponse("/admin", status_code=302)

    existing = await crud.get_borda_votes_for_user(db, user_id, season.id)
    if existing:
        return RedirectResponse("/admin", status_code=302)

    form_data = await request.form()
    books = await crud.get_books_for_season(db, season.id)
    try:
        ranked: dict[int, int] = {}
        for book in books:
            rank_val = form_data.get(f"rank_{book.id}")
            if rank_val is None:
                raise ValueError(f"Missing rank for book {book.id}")
            ranked[book.id] = int(rank_val)
    except (ValueError, TypeError):
        return RedirectResponse("/admin", status_code=302)

    ranks = list(ranked.values())
    n = len(books)
    if sorted(ranks) != list(range(1, n + 1)):
        return RedirectResponse("/admin", status_code=302)

    ordered_ids = [book_id for book_id, _ in sorted(ranked.items(), key=lambda x: x[1])]
    await crud.save_borda_votes(db, user_id, season.id, ordered_ids)
    await state.maybe_advance_from_ranking(db, season)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/god-mode/bracket-vote", response_class=HTMLResponse)
async def god_mode_bracket_vote(
    user_id: int = Form(...),
    matchup_id: int = Form(...),
    book_id: int = Form(...),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.bracket:
        return RedirectResponse("/admin", status_code=302)

    matchup = await crud.get_matchup_by_id(db, matchup_id)
    if matchup is None or matchup.season_id != season.id:
        return RedirectResponse("/admin", status_code=302)

    current_round = await crud.get_current_bracket_round(db, season.id)
    if matchup.round != current_round:
        return RedirectResponse("/admin", status_code=302)

    existing = await crud.get_bracket_vote(db, user_id, matchup_id)
    if existing:
        return RedirectResponse("/admin", status_code=302)

    if book_id not in (matchup.book_a_id, matchup.book_b_id):
        return RedirectResponse("/admin", status_code=302)

    await crud.save_bracket_vote(db, user_id, matchup_id, book_id)
    await state.maybe_advance_bracket_round(db, season)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/god-mode/auto-vote", response_class=HTMLResponse)
async def god_mode_auto_vote(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Randomly vote for every user who hasn't voted yet in the current bracket round."""
    import random

    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.bracket:
        return RedirectResponse("/admin", status_code=302)

    current_round = await crud.get_current_bracket_round(db, season.id)
    not_voted = await crud.users_who_havent_voted_round(db, season.id, current_round)
    matchups = await crud.get_matchups_for_round(db, season.id, current_round)

    for user in not_voted:
        for m in matchups:
            if m.book_a_id == m.book_b_id:
                continue  # bye
            existing = await crud.get_bracket_vote(db, user.id, m.id)
            if existing:
                continue
            pick = random.choice([m.book_a_id, m.book_b_id])
            await crud.save_bracket_vote(db, user.id, m.id, pick)

    await state.maybe_advance_bracket_round(db, season)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/god-mode/auto-submit", response_class=HTMLResponse)
async def god_mode_auto_submit(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Dev tool: submit a random sample book for every enrolled user who hasn't yet."""
    if not settings.dev_tools_enabled:
        return RedirectResponse("/admin", status_code=302)

    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.submit:
        return RedirectResponse("/admin", status_code=302)

    participants = await crud.get_participants_for_season(db, season.id)
    existing_books = await crud.get_books_for_season(db, season.id)
    taken_titles = {b.title for b in existing_books}

    # Draw from books that fit the page limit (the whole shuffled pool), so a
    # user is never silently skipped just because one random pick was too long.
    pool = seed_data.pick_books(
        len(seed_data.SAMPLE_BOOKS), exclude_titles=taken_titles, max_pages=season.page_limit
    )
    pool_iter = iter(pool)

    for user in participants:
        if await crud.get_book_submitted_by_user(db, user.id, season.id):
            continue
        # Advance through the pool until we find a non-blocked title for this user.
        for title, author, page_count in pool_iter:
            if title in taken_titles:
                continue
            blocked, _ = await crud.is_book_blocked(db, title, author, season.id)
            if blocked:
                taken_titles.add(title)
                continue
            cover_url = await fetch_cover_url(title, author)
            await crud.create_book(
                db, title, author, page_count, user.id, season.id, cover_url=cover_url
            )
            taken_titles.add(title)
            break
        else:
            break  # pool exhausted — no fitting books left for remaining users

    await state.maybe_advance_from_submit(db, season)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/god-mode/auto-rank", response_class=HTMLResponse)
async def god_mode_auto_rank(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Dev tool: submit a random ranking for every enrolled user who hasn't yet."""
    if not settings.dev_tools_enabled:
        return RedirectResponse("/admin", status_code=302)

    import random

    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.ranking:
        return RedirectResponse("/admin", status_code=302)

    participants = await crud.get_participants_for_season(db, season.id)
    books = await crud.get_books_for_season(db, season.id)
    book_ids = [b.id for b in books]

    for user in participants:
        if await crud.get_borda_votes_for_user(db, user.id, season.id):
            continue
        shuffled = book_ids[:]
        random.shuffle(shuffled)
        await crud.save_borda_votes(db, user.id, season.id, shuffled)

    await state.maybe_advance_from_ranking(db, season)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/god-mode/copy-submissions", response_class=HTMLResponse)
async def god_mode_copy_submissions(
    source_season_id: int = Form(...),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Copy book submissions from a previous season into the active season."""
    season = await crud.get_active_season(db)
    if season is None or season.state != SeasonState.submit:
        return RedirectResponse("/admin", status_code=302)

    source_books = await crud.get_books_for_season(db, source_season_id)
    participants = await crud.get_participants_for_season(db, season.id)
    participant_ids = {u.id for u in participants}

    for book in source_books:
        if book.submitter_id not in participant_ids:
            continue
        existing = await crud.get_book_submitted_by_user(db, book.submitter_id, season.id)
        if existing:
            continue
        if book.page_count > season.page_limit:
            continue
        await crud.create_book(
            db,
            title=book.title,
            author=book.author,
            page_count=book.page_count,
            submitter_id=book.submitter_id,
            season_id=season.id,
            description=book.description,
            cover_url=book.cover_url,
        )

    await state.maybe_advance_from_submit(db, season)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/season", response_class=HTMLResponse)
async def create_season(
    name: str = Form(...),
    page_limit: int = Form(400),
    submit_days: int = Form(0),
    ranking_days: int = Form(0),
    bracket_round_hours: int = Form(0),
    participant_ids: list[int] = Form(default=[]),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    season = await crud.create_season(db, name, page_limit)

    # Set deadlines if provided
    now = datetime.utcnow()
    if submit_days > 0:
        season.submit_deadline = now + timedelta(days=submit_days)
    if ranking_days > 0:
        season.ranking_days = ranking_days
    if bracket_round_hours > 0:
        season.bracket_round_hours = bracket_round_hours
    await db.commit()

    # Enroll the selected members. If the form sent no selection (e.g. an older
    # client without the picker), fall back to enrolling everyone.
    all_users = await crud.get_all_users(db)
    if participant_ids:
        selected_ids = set(participant_ids)
        participants = [u for u in all_users if u.id in selected_ids]
    else:
        participants = all_users
    for u in participants:
        await crud.add_participant(db, season.id, u.id)

    # Auto-promote top books from the most recent completed season
    if settings.promotion_count > 0:
        prior = await crud.get_most_recent_complete_season(db)
        if prior:
            await crud.promote_books_to_season(db, prior.id, season.id, settings.promotion_count)

    # Notify participants that the new season is open
    participant_emails = [u.email for u in participants if u.email and u.email_notifications]
    deadline_note = ""
    deadline_html = ""
    if season.submit_deadline:
        dl = season.submit_deadline.strftime("%a %b %d at %H:%M UTC")
        deadline_note = (
            f" Submit by {dl} — if everyone submits early we'll move on straight away, "
            f"otherwise the season advances automatically at the deadline."
        )
        deadline_html = (
            f"<p><strong>Deadline to submit:</strong> {dl}. "
            f"If everyone submits before then we'll kick off ranking early — "
            f"otherwise it starts automatically at the deadline.</p>"
        )
    await notify.notify_all(
        emails=participant_emails,
        discord_msg=(
            f"📖 **{season.name}** is open for submissions! "
            f"Head to the site and nominate your book.{deadline_note}"
        ),
        email_subject=f"{season.name} — Submit your book!",
        email_body=(
            f"<h2>{season.name} is open!</h2>"
            f"<p>A new season has started — nominate the book you want the club to read.</p>"
            f"<h3 style='margin-top:1.5em'>How a season works</h3>"
            f"<ol style='padding-left:1.2em;line-height:1.8'>"
            f"<li><strong>📚 Submit</strong> — Everyone nominates one book. "
            f"Popular picks from last season are promoted automatically.</li>"
            f"<li><strong>🗳️ Rank</strong> — Once all books are in, rank them "
            f"from favourite to least. Points are tallied to seed the bracket.</li>"
            f"<li><strong>🏟️ Bracket</strong> — Bottom seeds are cut, the rest "
            f"face off in single-elimination. Rounds advance once everyone has voted.</li>"
            f"<li><strong>🎉 Winner + Meetup</strong> — The finalist is our next read! "
            f"A scheduling poll opens to pick when and where we meet.</li>"
            f"</ol>"
            f"{deadline_html}"
            f'<p><a href="{settings.site_url}/submit">Nominate your book →</a></p>'
            f'<p style="font-size:0.85em;color:#888">'
            f'<a href="{settings.site_url}/how-it-works">Full details on how it works</a>'
            f"</p>"
        ),
    )

    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/read-books", response_class=HTMLResponse)
async def add_read_book(
    title: str = Form(...),
    author: str = Form(...),
    won: bool = Form(False),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    cover_url = await fetch_cover_url(title, author)
    await crud.add_read_book(db, title, author, won, user.id, cover_url=cover_url)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/read-books/{read_book_id}/delete", response_class=HTMLResponse)
async def delete_read_book(
    read_book_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    await crud.delete_read_book(db, read_book_id)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/read-books/{read_book_id}/approve", response_class=HTMLResponse)
async def approve_read_book(
    read_book_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    await crud.approve_read_book(db, read_book_id)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/read-books/{read_book_id}/reject", response_class=HTMLResponse)
async def reject_read_book(
    read_book_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    await crud.delete_read_book(db, read_book_id)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/users/{user_id}/toggle-admin", response_class=HTMLResponse)
async def toggle_admin(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    target = await crud.get_user_by_id(db, user_id)
    if target and target.id != current_user.id:
        target.is_admin = not target.is_admin
        await db.commit()
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/users/add", response_class=HTMLResponse)
async def add_user(
    name: str = Form(...),
    email: str = Form(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    await crud.create_user(db, name, email)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/users/{user_id}/delete", response_class=HTMLResponse)
async def delete_user(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if user_id != current_user.id:
        await crud.delete_user(db, user_id, reassign_read_books_to=current_user.id)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/season/{season_id}/delete", response_class=HTMLResponse)
async def delete_season(
    season_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    await crud.delete_season(db, season_id)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/season/{season_id}/advance", response_class=HTMLResponse)
async def force_advance_season(
    season_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    season = await crud.get_season_by_id(db, season_id)
    if season is None:
        return RedirectResponse("/admin", status_code=302)

    if season.state == SeasonState.submit:
        await crud.set_season_state(db, season, SeasonState.ranking)
    elif season.state == SeasonState.ranking:
        books = await crud.get_books_for_season(db, season.id)
        if len(books) >= 2:
            votes = await crud.get_all_borda_votes_for_season(db, season.id)
            prior_nominations = await crud.get_prior_nomination_counts(db, season.id)
            seed_map = voting.compute_borda_seeds(books, votes, prior_nominations)
            await crud.save_seeds(db, season.id, seed_map)
            first_round = voting.build_first_round_matchups(season.id, seed_map)
            await crud.create_matchups(db, first_round)
            await crud.set_season_state(db, season, SeasonState.bracket)
    elif season.state == SeasonState.bracket:
        await crud.set_season_state(db, season, SeasonState.complete)

    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/backfill-covers", response_class=HTMLResponse)
async def admin_backfill_covers(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Fill in covers for any books missing one (pre-existing or promoted books)."""
    await backfill_book_covers(db)
    return RedirectResponse("/admin?toast=covers_filled", status_code=302)


# ---------------------------------------------------------------------------
# THE MONK ads
# ---------------------------------------------------------------------------


@app.post("/admin/monk/toggle", response_class=HTMLResponse)
async def admin_toggle_ads(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    app_settings = await crud.get_app_settings(db)
    await crud.set_ads_enabled(db, not app_settings.ads_enabled)
    return RedirectResponse("/admin", status_code=302)


@app.get("/admin/monk-preview", response_class=HTMLResponse)
async def admin_ads_preview(
    request: Request,
    user: User = Depends(require_admin),
):
    """Every ad in rotation order, ignoring eligibility — for visual QA only."""
    return templates.TemplateResponse(
        "admin_ads_preview.html",
        {"request": request, "user": user, "ads": ads.ADS},
    )


@app.post("/monk/{slug}/dismiss", response_class=HTMLResponse)
async def dismiss_ad(
    slug: str,
    return_to: str = Form("/"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    """Record the impression and send the member back where they were.

    Only records if `slug` is actually this member's next unseen ad — a
    tampered form can't jump the sequence or double-count someone else's ad.
    """
    seen = await crud.get_seen_ad_slugs(db, user.id)
    expected = ads.next_ad_for(seen)
    if expected is not None and expected.slug == slug:
        await crud.record_ad_impression(db, user.id, slug)
    safe_return = return_to if return_to.startswith("/") and not return_to.startswith("//") else "/"
    return RedirectResponse(safe_return, status_code=302)


@app.post("/admin/season/{season_id}/nudge", response_class=HTMLResponse)
async def nudge_stragglers(
    season_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    season = await crud.get_season_by_id(db, season_id)
    if season is None or season.state == SeasonState.complete:
        return RedirectResponse("/admin", status_code=302)

    # Cooldown check
    cooldown = timedelta(minutes=settings.nudge_cooldown_minutes)
    if season.last_nudge_at and datetime.utcnow() - season.last_nudge_at < cooldown:
        return RedirectResponse("/admin?nudge=cooldown", status_code=302)

    # Get stragglers based on current phase
    stragglers: list[User] = []
    phase = ""
    if season.state == SeasonState.submit:
        stragglers = await crud.users_who_havent_submitted(db, season.id)
        phase = "submit your book"
    elif season.state == SeasonState.ranking:
        stragglers = await crud.users_who_havent_ranked(db, season.id)
        phase = "submit your ranking"
    elif season.state == SeasonState.bracket:
        current_round = await crud.get_current_bracket_round(db, season.id)
        stragglers = await crud.users_who_havent_voted_round(db, season.id, current_round)
        phase = "vote in the bracket"

    if stragglers:
        straggler_names = [u.visible_name for u in stragglers]
        straggler_emails = [u.email for u in stragglers if u.email and u.email_notifications]
        await notify.send_nudge(
            straggler_names, straggler_emails, season.name, phase, settings.site_url
        )

    season.last_nudge_at = datetime.utcnow()
    await db.commit()
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/season/{season_id}/participants/add", response_class=HTMLResponse)
async def admin_add_participant(
    season_id: int,
    user_id: int = Form(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    await crud.add_participant(db, season_id, user_id)
    return RedirectResponse("/admin", status_code=302)


@app.post(
    "/admin/season/{season_id}/participants/remove/{user_id}",
    response_class=HTMLResponse,
)
async def admin_remove_participant(
    season_id: int,
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    await crud.remove_participant(db, season_id, user_id)
    season = await crud.get_season_by_id(db, season_id)
    if season:
        await state.maybe_advance_from_submit(db, season)
        await state.maybe_advance_from_ranking(db, season)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/books/{book_id}/edit", response_class=HTMLResponse)
async def edit_book(
    book_id: int,
    title: str = Form(...),
    author: str = Form(...),
    page_count: int = Form(...),
    description: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    await crud.update_book(db, book_id, title, author, page_count, description=description or None)
    return RedirectResponse("/admin", status_code=302)


@app.post("/admin/books/{book_id}/delete", response_class=HTMLResponse)
async def delete_book(
    book_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    await crud.delete_book(db, book_id)
    return RedirectResponse("/admin", status_code=302)


# ---------------------------------------------------------------------------
# User settings
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Meetup scheduling
# ---------------------------------------------------------------------------


# The meetup UI (partials/_meetup_section.html) renders on both /meetup and
# /complete; forms carry a return_to field so posts bounce back to whichever
# page hosted them. Only these two paths are accepted — anything else falls
# back to /meetup so the field can't become an open redirect.
_MEETUP_RETURN_PATHS = {"/meetup", "/complete"}


def _meetup_redirect(return_to: str, err: str = "") -> RedirectResponse:
    """Bounce back to whichever page the form was posted from.

    `err` is a short code the shared partial turns into a visible message —
    these handlers used to swallow every rejection into a silent redirect, so a
    bad date just made the form appear to do nothing.
    """
    path = return_to if return_to in _MEETUP_RETURN_PATHS else "/meetup"
    query = f"?meetup_err={err}" if err else ""
    anchor = "#meetup" if path == "/complete" else ""
    return RedirectResponse(f"{path}{query}{anchor}", status_code=302)


async def _build_meetup_context(db: AsyncSession, user: User) -> dict:
    """Load everything the shared meetup UI needs, auto-finalizing an expired poll.

    Used by both /meetup and /complete so the two pages always agree on state.
    """
    meetup = await crud.get_active_meetup(db)
    if meetup and not meetup.finalized_option_id and datetime.utcnow() > meetup.deadline:
        # The background checker normally gets here first; this covers a poll
        # that expired while the process was down.
        if await state.check_meetup_finalization(db, meetup):
            # Reload to get updated finalized_option
            meetup = await crud.get_active_meetup(db)

    voted_ids: set[int] = set()
    rsvps: list[MeetupRsvp] = []
    my_rsvp: MeetupRsvp | None = None
    if meetup:
        voted_ids = {
            v.option_id for opt in meetup.options for v in opt.votes if v.user_id == user.id
        }
        if meetup.finalized_option_id:
            rsvps = await crud.get_rsvps_for_meetup(db, meetup.id)
            my_rsvp = next((r for r in rsvps if r.user_id == user.id), None)

    # Stable order by creation time so cards don't jump around after voting.
    # Vote counts are shown on each card — no need to reorder by popularity.
    sorted_options = sorted(meetup.options, key=lambda o: o.created_at) if meetup else []

    return {
        "meetup": meetup,
        "sorted_options": sorted_options,
        "voted_ids": voted_ids,
        "rsvps": rsvps,
        "my_rsvp": my_rsvp,
    }


@app.get("/meetup", response_class=HTMLResponse)
async def meetup_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    meetup_ctx = await _build_meetup_context(db, user)
    winner_book = None
    if meetup_ctx["meetup"]:
        winner_book = await crud.get_winner_book_for_season(db, meetup_ctx["meetup"].season_id)
    ad = await get_pending_ad(db, user)

    return templates.TemplateResponse(
        "meetup.html",
        {
            "request": request,
            "user": user,
            "winner_book": winner_book,
            "ad": ad,
            **meetup_ctx,
        },
    )


@app.post("/meetup/rsvp", response_class=HTMLResponse)
async def submit_meetup_rsvp(
    status: str = Form(...),
    venue: str | None = Form(None),
    discord_ok: bool = Form(False),
    return_to: str = Form("/meetup"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    meetup = await crud.get_active_meetup_shallow(db)
    if not meetup or not meetup.finalized_option_id:
        return _meetup_redirect(return_to)
    if status not in ("attending", "maybe", "not_attending"):
        return _meetup_redirect(return_to)
    resolved_venue = (
        venue if status in ("attending", "maybe") and venue in ("in_person", "remote") else None
    )
    resolved_discord = discord_ok if resolved_venue == "remote" else None
    await crud.upsert_rsvp(db, meetup.id, user.id, status, resolved_venue, resolved_discord)
    return _meetup_redirect(return_to)


@app.post("/meetup/option", response_class=HTMLResponse)
async def add_meetup_option(
    event_date: str = Form(...),
    event_time: str = Form("19:00"),
    location: str = Form(...),
    return_to: str = Form("/meetup"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    """Propose a date+location. Date and time are club-local, stored as UTC.

    The form used to be a month dropdown and a day number, with the year
    guessed from whether it was currently November. A real date field removes
    both the guess and the impossible dates it happily accepted.
    """
    meetup = await crud.get_active_meetup_shallow(db)
    if not meetup or meetup.finalized_option_id or datetime.utcnow() > meetup.deadline:
        return _meetup_redirect(return_to, "closed")
    try:
        hour, minute = (int(x) for x in event_time.split(":"))
        year, month, day = (int(x) for x in event_date.split("-"))
        event_dt = clock.to_utc(datetime(year, month, day, hour, minute))
    except (ValueError, TypeError):
        return _meetup_redirect(return_to, "baddate")
    # A date on or before the poll deadline can win the vote and then be in the
    # past by the time the poll actually closes.
    if event_dt <= meetup.deadline:
        return _meetup_redirect(return_to, "tooearly")
    if not location.strip():
        return _meetup_redirect(return_to, "noloc")
    await crud.create_meetup_option(db, meetup.id, user.id, event_dt, location.strip())
    return _meetup_redirect(return_to)


@app.post("/meetup/vote/{option_id}", response_class=HTMLResponse)
async def toggle_meetup_vote(
    option_id: int,
    return_to: str = Form("/meetup"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    # Pure scalar check — no ORM objects loaded into the session at all,
    # so no cascade/relationship interference can occur during commit.
    if not await crud.is_meetup_option_votable(db, option_id):
        return _meetup_redirect(return_to)
    await crud.toggle_meetup_vote(db, option_id, user.id)
    return _meetup_redirect(return_to)


@app.post("/meetup/option/{option_id}/delete", response_class=HTMLResponse)
async def delete_meetup_option(
    option_id: int,
    return_to: str = Form("/meetup"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    meetup = await crud.get_active_meetup_shallow(db)
    if not meetup or meetup.finalized_option_id or datetime.utcnow() > meetup.deadline:
        return _meetup_redirect(return_to)
    await crud.delete_meetup_option(db, option_id, user.id)
    return _meetup_redirect(return_to)


@app.post("/meetup/finalize", response_class=HTMLResponse)
async def finalize_meetup(
    option_id: int = Form(...),
    return_to: str = Form("/meetup"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    meetup = await crud.get_active_meetup_shallow(db)
    if not meetup or meetup.finalized_option_id:
        return _meetup_redirect(return_to)
    if not await crud.option_belongs_to_meetup(db, option_id, meetup.id):
        return _meetup_redirect(return_to, "badoption")
    await crud.admin_finalize_meetup(db, meetup, option_id)
    # Reload to get the finalized option details
    meetup = await crud.get_active_meetup(db)
    if meetup and meetup.finalized_option:
        await state.announce_meetup(db, meetup, meetup.finalized_option)
    return _meetup_redirect(return_to)


@app.post("/meetup/deadline", response_class=HTMLResponse)
async def update_meetup_deadline(
    deadline_date: str = Form(...),
    deadline_time: str = Form("23:59"),
    return_to: str = Form("/meetup"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    meetup = await crud.get_active_meetup_shallow(db)
    if not meetup or meetup.finalized_option_id:
        return _meetup_redirect(return_to)
    try:
        hour, minute = (int(x) for x in deadline_time.split(":"))
        year, month, day = (int(x) for x in deadline_date.split("-"))
        new_deadline = clock.to_utc(datetime(year, month, day, hour, minute))
    except (ValueError, TypeError):
        return _meetup_redirect(return_to, "baddate")
    await crud.update_meetup_deadline(db, meetup, new_deadline)
    return _meetup_redirect(return_to)


@app.post("/admin/meetup/option/{option_id}", response_class=HTMLResponse)
async def admin_update_option(
    option_id: int,
    location: str = Form(...),
    is_hybrid: bool = Form(False),
    event_date: str = Form(""),
    event_time: str = Form(""),
    return_to: str = Form("/meetup"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    meetup = await crud.get_active_meetup_shallow(db)
    if not meetup or meetup.finalized_option_id != option_id:
        return _meetup_redirect(return_to)
    event_datetime = None
    if event_date and event_time:
        try:
            event_datetime = clock.to_utc(
                datetime.strptime(f"{event_date} {event_time}", "%Y-%m-%d %H:%M")
            )
        except ValueError:
            return _meetup_redirect(return_to, "baddate")
    await crud.update_option_details(db, option_id, location.strip(), is_hybrid, event_datetime)
    return _meetup_redirect(return_to)


@app.get("/meetup/calendar.ics")
async def meetup_ics(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    """The finalized meetup as a calendar file.

    Times go out as UTC (the trailing Z), which every calendar client renders
    in the viewer's own zone — the one case where not localising is correct.
    """
    meetup = await crud.get_active_meetup(db)
    if not meetup or not meetup.finalized_option:
        return RedirectResponse("/meetup", status_code=302)

    opt = meetup.finalized_option
    book = await crud.get_winner_book_for_season(db, meetup.season_id)
    title = f"Book club — {book.title}" if book else "Book club"

    def stamp(dt: datetime) -> str:
        return dt.strftime("%Y%m%dT%H%M%SZ")

    def escape(text: str) -> str:
        # RFC 5545 escaping; commas and semicolons are field separators.
        return text.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Stumbling Book Club//Meetup//EN",
        "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:meetup-{meetup.id}-option-{opt.id}@stumblingbookclub.com",
        f"DTSTAMP:{stamp(datetime.utcnow())}",
        f"DTSTART:{stamp(opt.event_datetime)}",
        f"DTEND:{stamp(opt.event_datetime + timedelta(hours=2))}",
        f"SUMMARY:{escape(title)}",
        f"LOCATION:{escape(opt.location)}",
        f"DESCRIPTION:{escape(f'Details and RSVP: {settings.site_url}/meetup')}",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return Response(
        content="\r\n".join(lines) + "\r\n",
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="book-club.ics"'},
    )


@app.post("/toggle-member-view", response_class=HTMLResponse)
async def toggle_member_view(
    request: Request,
    return_to: str = Form("/"),
    user: User = Depends(require_user),
):
    """Flip an admin's UI between full admin view and plain member view.

    Purely cosmetic — templates gate admin widgets on User.admin_view, while
    every admin route keeps enforcing the real is_admin flag.
    """
    path = return_to if return_to.startswith("/") and not return_to.startswith("//") else "/"
    response = RedirectResponse(path, status_code=302)
    if user.is_admin:
        if request.cookies.get(MEMBER_VIEW_COOKIE) == "1":
            response.delete_cookie(MEMBER_VIEW_COOKIE, path="/")
        else:
            response.set_cookie(
                MEMBER_VIEW_COOKIE, "1", path="/", httponly=True, max_age=60 * 60 * 24 * 30
            )
    return response


@app.post("/admin/look", response_class=HTMLResponse)
async def set_look(
    look: str = Form(""),
    return_to: str = Form("/"),
    user: User = Depends(require_admin),
):
    """Switch this admin's own view between the make-over looks.

    Styling only, and only for the admin who sets it. "classic" picks the
    original site; an unknown or empty value goes back to the site default.
    """
    path = return_to if return_to.startswith("/") and not return_to.startswith("//") else "/"
    response = RedirectResponse(path, status_code=302)
    chosen = looks.resolve(look)
    value = looks.CLASSIC if look == looks.CLASSIC else (chosen.key if chosen else None)
    if value is None:
        response.delete_cookie(looks.LOOK_COOKIE, path="/")
    else:
        response.set_cookie(
            looks.LOOK_COOKIE,
            value,
            path="/",
            httponly=True,
            samesite="lax",
            max_age=60 * 60 * 24 * 90,
        )
    return response


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    saved = request.query_params.get("saved") == "1"
    ad = await get_pending_ad(db, user)
    return templates.TemplateResponse(
        "settings.html",
        {"request": request, "user": user, "saved": saved, "ad": ad},
    )


@app.post("/settings", response_class=HTMLResponse)
async def save_settings(
    display_name: str = Form(""),
    email_notifications: str = Form("off"),
    show_ads: str = Form("off"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    db_user = await db.get(User, user.id)
    db_user.display_name = display_name.strip() or None
    was_opted_out = db_user.ads_opted_out
    db_user.ads_opted_out = show_ads != "on"
    db_user.email_notifications = email_notifications == "on"
    await db.commit()
    if was_opted_out and not db_user.ads_opted_out:
        # Re-enabling restarts the guided tour from ad #1, not wherever they left off.
        await crud.reset_ad_progress(db, user.id)
    return RedirectResponse("/settings?saved=1", status_code=302)


@app.post("/settings/delete-account")
async def delete_account(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    db_user = await db.get(User, user.id)
    db_user.is_active = False
    db_user.email_notifications = False
    await db.commit()
    response = RedirectResponse("/?account_deleted=1", status_code=302)
    response.delete_cookie("session")
    return response


# ---------------------------------------------------------------------------
# Feature ideas
# ---------------------------------------------------------------------------


@app.get("/ideas", response_class=HTMLResponse)
async def ideas_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    ideas = await crud.get_all_ideas(db)
    upvoted_ids = await crud.get_user_upvoted_idea_ids(db, user.id)
    idea_count = await crud.get_active_idea_count_for_user(db, user.id)
    ad = await get_pending_ad(db, user)
    return templates.TemplateResponse(
        "ideas.html",
        {
            "request": request,
            "user": user,
            "ideas": ideas,
            "upvoted_ids": upvoted_ids,
            "idea_count": idea_count,
            "max_ideas": 3,
            "ad": ad,
        },
    )


@app.post("/ideas", response_class=HTMLResponse)
async def submit_idea(
    title: str = Form(...),
    description: str = Form(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    title = title.strip()
    description = description.strip()

    if not title or not description:
        return RedirectResponse("/ideas", status_code=302)

    count = await crud.get_active_idea_count_for_user(db, user.id)
    if count >= 3:
        return RedirectResponse("/ideas", status_code=302)

    if await crud.has_duplicate_idea(db, user.id, title):
        return RedirectResponse("/ideas", status_code=302)

    complexity = None
    try:
        from google import genai as google_genai

        client = google_genai.Client(api_key=settings.gemini_api_key)
        result = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=(
                "A small book club web app (FastAPI, SQLAlchemy, Jinja2, HTMX, Tailwind). "
                "Models: User, Season, Book, ReadBook, BordaVote, Seed, BracketMatchup, "
                "BracketVote, SeasonParticipant, FeatureIdea, IdeaUpvote. "
                f"A member suggested this feature: '{title}: {description}'. "
                "Write a short assessment in this exact format (no extra text):\n"
                "[RATING] — [explanation in 20 words or less mentioning specific "
                "tables, routes, or templates involved]\n"
                "RATING must be one of: Quick Win, Moderate, Large, Ambitious."
            ),
        )
        raw = result.text.strip()
        for rating in ("Quick Win", "Moderate", "Large", "Ambitious"):
            if raw.startswith(rating):
                complexity = raw
                break
    except Exception:
        pass

    await crud.create_idea(db, user.id, title, description, complexity)
    return RedirectResponse("/ideas", status_code=302)


@app.post("/ideas/{idea_id}/upvote", response_class=HTMLResponse)
async def upvote_idea(
    idea_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    await crud.toggle_upvote(db, idea_id, user.id)
    return RedirectResponse("/ideas", status_code=302)


@app.post("/ideas/{idea_id}/delete", response_class=HTMLResponse)
async def delete_idea(
    idea_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    await crud.delete_idea(db, idea_id)
    return RedirectResponse("/ideas", status_code=302)


@app.post("/ideas/{idea_id}/status", response_class=HTMLResponse)
async def update_idea_status(
    idea_id: int,
    status: str = Form(...),
    admin_note: str = Form(""),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    try:
        idea_status = IdeaStatus(status)
    except ValueError:
        return RedirectResponse("/ideas", status_code=302)
    await crud.update_idea_status(db, idea_id, idea_status, admin_note.strip())
    return RedirectResponse("/ideas", status_code=302)


# ---------------------------------------------------------------------------
# Member stats (admin-only)
# ---------------------------------------------------------------------------


@app.get("/admin/members/{user_id}", response_class=HTMLResponse)
async def admin_member_stats(
    user_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    target = await crud.get_user_by_id(db, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found.")

    season_count = await crud.get_season_count_for_user(db, user_id)
    books = await crud.get_books_by_user(db, user_id)
    winning_ids = await crud.get_winning_book_ids(db)
    correct, total = await crud.get_bracket_vote_accuracy(db, user_id)

    win_count = sum(1 for b in books if b.id in winning_ids)
    win_rate = (win_count / season_count * 100) if season_count > 0 else 0
    batting_avg = (correct / total * 100) if total > 0 else None

    books_with_status = [(b, b.id in winning_ids) for b in books]

    return templates.TemplateResponse(
        "admin_member_stats.html",
        {
            "request": request,
            "user": current_user,
            "target": target,
            "season_count": season_count,
            "book_count": len(books),
            "win_count": win_count,
            "win_rate": win_rate,
            "batting_avg": batting_avg,
            "correct_votes": correct,
            "total_votes": total,
            "books_with_status": books_with_status,
        },
    )


# ---------------------------------------------------------------------------
# Season Activity (admin)
# ---------------------------------------------------------------------------


@app.get("/admin/season/{season_id}/activity", response_class=HTMLResponse)
async def season_activity_page(
    season_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_admin),
):
    season = await crud.get_season_by_id(db, season_id)
    if season is None:
        raise HTTPException(status_code=404, detail="Season not found.")

    participants = await crud.get_participants_for_season(db, season_id)
    books = await crud.get_books_for_season(db, season_id)
    all_borda_votes = await crud.get_all_borda_votes_for_season(db, season_id)
    seeds = await crud.get_seeds_for_season(db, season_id)
    matchups = await crud.get_matchups_for_season(db, season_id)

    # Submission phase data
    book_map = {b.id: b for b in books}
    participant_map = {p.id: p for p in participants}
    seed_map = {s.book_id: s.seed for s in seeds}

    # Who has submitted (submitter_id -> book)
    submitted_by: dict = {b.submitter_id: b for b in books}
    not_submitted = [p for p in participants if p.id not in submitted_by]

    # Rankings matrix: {user_id: {book_id: rank}}
    rankings_by_user: dict[int, dict[int, int]] = {}
    for v in all_borda_votes:
        rankings_by_user.setdefault(v.user_id, {})[v.book_id] = v.rank
    rankers = sorted(
        [p for p in participants if p.id in rankings_by_user],
        key=lambda p: p.name or p.email,
    )
    not_ranked = [p for p in participants if p.id not in rankings_by_user]
    # Books sorted by seed (then by title if no seeds yet)
    ranked_books = sorted(books, key=lambda b: (seed_map.get(b.id, 999), b.title))

    # Bracket: group matchups by round, attach per-user votes
    real_matchups = [m for m in matchups if m.book_a_id != m.book_b_id]
    rounds: dict[int, list] = {}
    for m in sorted(real_matchups, key=lambda m: (m.round, m.position)):
        rounds.setdefault(m.round, []).append(m)
    # Per-matchup: {user_id: book_id voted for}
    votes_by_matchup: dict[int, dict[int, int]] = {}
    for m in real_matchups:
        votes_by_matchup[m.id] = {v.user_id: v.book_id for v in m.votes}

    # Meetup RSVP (if exists for this season)
    meetup_rsvps: list = []
    meetup = None
    result = await db.execute(select(Meetup).where(Meetup.season_id == season_id))
    meetup = result.scalar_one_or_none()
    if meetup:
        meetup_rsvps = await crud.get_rsvps_for_meetup(db, meetup.id)

    return templates.TemplateResponse(
        "admin_season_activity.html",
        {
            "request": request,
            "user": user,
            "season": season,
            "participants": participants,
            "participant_map": participant_map,
            "books": books,
            "book_map": book_map,
            "seed_map": seed_map,
            "submitted_by": submitted_by,
            "not_submitted": not_submitted,
            "rankings_by_user": rankings_by_user,
            "rankers": rankers,
            "not_ranked": not_ranked,
            "ranked_books": ranked_books,
            "rounds": rounds,
            "votes_by_matchup": votes_by_matchup,
            "meetup": meetup,
            "meetup_rsvps": meetup_rsvps,
        },
    )


# ---------------------------------------------------------------------------
# Season Recap
# ---------------------------------------------------------------------------


@app.get("/season/{season_id}/recap", response_class=HTMLResponse)
async def season_recap_page(
    season_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_user),
):
    season = await crud.get_season_by_id(db, season_id)
    if season is None or season.state != SeasonState.complete:
        raise HTTPException(status_code=404, detail="Season not found.")

    books = await crud.get_books_for_season(db, season_id)
    seeds = await crud.get_seeds_for_season(db, season_id)
    matchups = await crud.get_matchups_for_season(db, season_id)
    winner_book = await crud.get_winner_book_for_season(db, season_id)
    all_borda_votes = await crud.get_all_borda_votes_for_season(db, season_id)
    participants = await crud.get_participants_for_season(db, season_id)

    book_map = {b.id: b for b in books}
    seed_map = {s.book_id: s.seed for s in seeds}

    stats: list[dict] = []

    # --- Closest matchup ---
    real_matchups = [m for m in matchups if m.book_a_id != m.book_b_id and m.winner_id]
    if real_matchups:
        closest = None
        closest_margin = float("inf")
        for m in real_matchups:
            votes_a = sum(1 for v in m.votes if v.book_id == m.book_a_id)
            votes_b = sum(1 for v in m.votes if v.book_id == m.book_b_id)
            margin = abs(votes_a - votes_b)
            if margin < closest_margin:
                closest_margin = margin
                closest = m
        if closest:
            va = sum(1 for v in closest.votes if v.book_id == closest.book_a_id)
            vb = sum(1 for v in closest.votes if v.book_id == closest.book_b_id)
            winner_title = (
                book_map[closest.winner_id].title if closest.winner_id in book_map else "?"
            )
            loser_id = (
                closest.book_b_id if closest.winner_id == closest.book_a_id else closest.book_a_id
            )
            loser_title = book_map[loser_id].title if loser_id in book_map else "?"
            stats.append(
                {
                    "emoji": "🔥",
                    "label": "Closest Matchup",
                    "value": f"{winner_title} vs {loser_title}",
                    "detail": f"{va}–{vb}" + (" (decided by tiebreaker!)" if va == vb else ""),
                }
            )

    # --- Biggest upset ---
    if real_matchups and seed_map:
        biggest_upset = None
        biggest_gap = 0
        for m in real_matchups:
            if m.winner_id and m.winner_id in seed_map:
                loser_id = m.book_b_id if m.winner_id == m.book_a_id else m.book_a_id
                if loser_id in seed_map:
                    winner_seed = seed_map[m.winner_id]
                    loser_seed = seed_map[loser_id]
                    if winner_seed > loser_seed:  # higher seed number = worse seed = upset
                        gap = winner_seed - loser_seed
                        if gap > biggest_gap:
                            biggest_gap = gap
                            biggest_upset = m
        if biggest_upset and biggest_upset.winner_id:
            u_loser_id = (
                biggest_upset.book_b_id
                if biggest_upset.winner_id == biggest_upset.book_a_id
                else biggest_upset.book_a_id
            )
            stats.append(
                {
                    "emoji": "😱",
                    "label": "Biggest Upset",
                    "value": (
                        f"#{seed_map[biggest_upset.winner_id]} "
                        f"{book_map[biggest_upset.winner_id].title} beat "
                        f"#{seed_map[u_loser_id]} {book_map[u_loser_id].title}"
                    ),
                    "detail": f"Seed gap: {biggest_gap}",
                }
            )

    # --- Most controversial book (highest Borda rank variance) ---
    if all_borda_votes:
        book_ranks: dict[int, list[int]] = {}
        for v in all_borda_votes:
            book_ranks.setdefault(v.book_id, []).append(v.rank)
        most_controversial = None
        highest_var = 0
        for bid, ranks in book_ranks.items():
            if len(ranks) >= 2:
                var = statistics.variance(ranks)
                if var > highest_var:
                    highest_var = var
                    most_controversial = bid
        if most_controversial and most_controversial in book_map:
            ranks = book_ranks[most_controversial]
            stats.append(
                {
                    "emoji": "🤔",
                    "label": "Most Controversial",
                    "value": book_map[most_controversial].title,
                    "detail": f"Ranked #{min(ranks)} to #{max(ranks)} across voters",
                }
            )

    # --- Cinderella story (advanced furthest relative to seed) ---
    if real_matchups and seed_map:
        # For each book, find the highest round they reached
        book_max_round: dict[int, int] = {}
        for m in matchups:
            if m.book_a_id != m.book_b_id:
                book_max_round[m.book_a_id] = max(book_max_round.get(m.book_a_id, 0), m.round)
                book_max_round[m.book_b_id] = max(book_max_round.get(m.book_b_id, 0), m.round)
        # Score = rounds advanced - expected rounds (lower seed = expected to advance more)
        # Expected rounds for seed S out of N: roughly log2(N) - log2(S)
        n_bracket = len(set(seed_map.keys()) & set(book_max_round.keys()))
        best_overperformer = None
        best_score = 0
        if n_bracket >= 2:
            for bid, max_rd in book_max_round.items():
                if bid in seed_map and bid != (winner_book.id if winner_book else None):
                    seed = seed_map[bid]
                    # Higher seed number + more rounds advanced = better story
                    score = max_rd * seed  # simple heuristic
                    if score > best_score:
                        best_score = score
                        best_overperformer = bid
        if best_overperformer and best_overperformer in book_map:
            stats.append(
                {
                    "emoji": "🩰",
                    "label": "Cinderella Story",
                    "value": (
                        f"#{seed_map[best_overperformer]} " f"{book_map[best_overperformer].title}"
                    ),
                    "detail": (
                        f"Seed #{seed_map[best_overperformer]} made it "
                        f"to round {book_max_round[best_overperformer]}"
                    ),
                }
            )

    # --- Participation stats ---
    if participants and real_matchups:
        total_p = len(participants)
        rounds = sorted({m.round for m in real_matchups})
        round_rates = []
        for rd in rounds:
            rd_matchups = [m for m in real_matchups if m.round == rd]
            voters = {v.user_id for m in rd_matchups for v in m.votes}
            rate = len(voters) / total_p * 100 if total_p else 0
            round_rates.append(rate)
        avg_rate = sum(round_rates) / len(round_rates) if round_rates else 0
        stats.append(
            {
                "emoji": "📊",
                "label": "Participation",
                "value": f"{avg_rate:.0f}% average bracket turnout",
                "detail": (
                    f"{total_p} participants across {len(rounds)} "
                    f"round{'s' if len(rounds) != 1 else ''}"
                ),
            }
        )

    # --- Season timeline ---
    if season.created_at:
        stats.append(
            {
                "emoji": "📅",
                "label": "Season Timeline",
                "value": (
                    f"{season.created_at.strftime('%b %d')} — "
                    f"{datetime.utcnow().strftime('%b %d, %Y')}"
                ),
                "detail": (
                    f"{(datetime.utcnow() - season.created_at).days} " f"days from start to finish"
                ),
            }
        )

    ad = await get_pending_ad(db, user)

    return templates.TemplateResponse(
        "recap.html",
        {
            "request": request,
            "user": user,
            "season": season,
            "winner_book": winner_book,
            "stats": stats,
            "ad": ad,
        },
    )


# ---------------------------------------------------------------------------
# Broadsheet editions (app/broadsheet.py). Unlinked; members only; 404 when
# the feature is off.
# ---------------------------------------------------------------------------


@app.put("/b/upload/{name}")
async def broadsheet_upload(name: str, request: Request, db: AsyncSession = Depends(get_db)):
    if not broadsheet.upload_allowed(request.headers.get("authorization")):
        raise HTTPException(status_code=404)
    if not broadsheet.NAME_RE.match(name):
        raise HTTPException(status_code=400, detail="bad file name")
    data = await request.body()
    if not data or len(data) > broadsheet.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="empty or too large")
    await broadsheet.save_file(db, name, data)
    return Response(status_code=204)


@app.get("/b/")
async def broadsheet_index(
    user: User | None = Depends(get_user_or_none), db: AsyncSession = Depends(get_db)
):
    if user is None and broadsheet.enabled():
        return RedirectResponse("/auth/login", status_code=302)
    if not broadsheet.is_reader(user):
        raise HTTPException(status_code=404)
    names = await broadsheet.edition_names(db)
    return HTMLResponse(broadsheet.index_html(names), headers=broadsheet.NO_INDEX)


@app.get("/b/{name}")
async def broadsheet_file(
    name: str, user: User | None = Depends(get_user_or_none), db: AsyncSession = Depends(get_db)
):
    if user is None and broadsheet.enabled():
        return RedirectResponse("/auth/login", status_code=302)
    if not broadsheet.is_reader(user) or not broadsheet.NAME_RE.match(name):
        raise HTTPException(status_code=404)
    row = await broadsheet.load_file(db, name)
    if row is None:
        raise HTTPException(status_code=404)
    return Response(row.data, media_type=row.content_type, headers=broadsheet.NO_INDEX)
