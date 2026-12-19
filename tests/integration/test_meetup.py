"""Integration tests for meetup scheduling/polling."""

import re
from datetime import datetime, timedelta

import pytest_asyncio
from sqlalchemy import func

from app import clock
from app.models import (
    Book,
    BracketMatchup,
    Meetup,
    MeetupOption,
    MeetupRsvp,
    MeetupVote,
    Season,
    SeasonParticipant,
    SeasonState,
)

from .conftest import make_client


@pytest_asyncio.fixture
async def complete_season_with_meetup(db, test_admin, test_user):
    """A completed season with a meetup poll (2 options, deadline 2 weeks out)."""
    season = Season(name="Done Season", state=SeasonState.complete, page_limit=400)
    db.add(season)
    await db.flush()

    # Need participants for notification email queries
    db.add(SeasonParticipant(season_id=season.id, user_id=test_admin.id))
    db.add(SeasonParticipant(season_id=season.id, user_id=test_user.id))

    # Need books + final matchup so get_winner_book_for_season works
    book1 = Book(
        title="Winning Book",
        author="Author A",
        page_count=300,
        submitter_id=test_admin.id,
        season_id=season.id,
    )
    book2 = Book(
        title="Losing Book",
        author="Author B",
        page_count=250,
        submitter_id=test_user.id,
        season_id=season.id,
    )
    db.add_all([book1, book2])
    await db.flush()
    matchup = BracketMatchup(
        season_id=season.id,
        round=1,
        position=1,
        book_a_id=book1.id,
        book_b_id=book2.id,
        winner_id=book1.id,
    )
    db.add(matchup)
    await db.flush()

    deadline = datetime.utcnow() + timedelta(weeks=2)
    meetup = Meetup(season_id=season.id, deadline=deadline)
    db.add(meetup)
    await db.flush()

    opt1 = MeetupOption(
        meetup_id=meetup.id,
        proposed_by=test_admin.id,
        event_datetime=datetime.utcnow() + timedelta(weeks=3),
        location="Monk",
    )
    opt2 = MeetupOption(
        meetup_id=meetup.id,
        proposed_by=test_admin.id,
        event_datetime=datetime.utcnow() + timedelta(weeks=3),
        location="Mixed session",
    )
    db.add_all([opt1, opt2])
    await db.commit()
    await db.refresh(meetup)
    await db.refresh(opt1)
    await db.refresh(opt2)
    return season, meetup, opt1, opt2


# ---------------------------------------------------------------------------
# Page access
# ---------------------------------------------------------------------------


async def test_meetup_page_shows_options(engine, test_user, complete_season_with_meetup):
    """GET /meetup shows the poll with option cards."""
    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert resp.status_code == 200
    assert "Monk" in resp.text
    assert "Mixed session" in resp.text
    assert "Vote for all times that work" in resp.text


async def test_form_action_urls_match_displayed_options(
    engine, db, test_user, test_admin, complete_season_with_meetup
):
    """Form action URLs must contain the ID of the option card they appear in.

    Regression: in-place sort on InstrumentedList caused form actions to point
    to wrong option IDs.
    """
    _, _, opt1, opt2 = complete_season_with_meetup

    # Give opt1 a vote so sorting reorders them (opt1 first, opt2 second)
    db.add(MeetupVote(option_id=opt1.id, user_id=test_admin.id))
    await db.commit()

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    html = resp.text

    # Find all vote form actions and the location text in each option card
    # Pattern: each option card has location text and a vote form action
    vote_actions = re.findall(r'action="/meetup/vote/(\d+)"', html)
    # Find all location texts rendered in option cards (the <p class="text-forest-600"> tags)
    locations = re.findall(r'<p class="text-forest-600">\s*([^<]+?)\s*</p>', html)

    # We should have at least 2 options rendered
    assert len(vote_actions) >= 2, f"Expected >=2 vote actions, got {vote_actions}"
    assert len(locations) >= 2, f"Expected >=2 locations, got {locations}"
    assert len(vote_actions) == len(
        locations
    ), f"Mismatch: {len(vote_actions)} actions vs {len(locations)} locations"

    # Build expected mapping: option_id -> location
    id_to_location = {str(opt1.id): "Monk", str(opt2.id): "Mixed session"}

    # Verify each form action ID matches the location displayed in the same card
    for action_id, location in zip(vote_actions, locations):
        expected_location = id_to_location.get(action_id)
        assert expected_location == location.strip(), (
            f"Form action for option {action_id} is next to '{location.strip()}' "
            f"but should be next to '{expected_location}'"
        )


async def test_meetup_page_no_meetup(engine, test_user):
    """GET /meetup with no meetup shows empty state."""
    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert resp.status_code == 200
    assert "No meetup scheduled" in resp.text


# ---------------------------------------------------------------------------
# Adding options
# ---------------------------------------------------------------------------


async def test_add_option(engine, db, test_user, complete_season_with_meetup):
    """POST /meetup/option creates a new option."""
    future = datetime.utcnow() + timedelta(weeks=4)
    async with make_client(engine, test_user) as client:
        resp = await client.post(
            "/meetup/option",
            data={
                "event_date": future.strftime("%Y-%m-%d"),
                "event_time": "18:30",
                "location": "The Library",
            },
        )
    assert resp.status_code == 302

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert "The Library" in resp.text


async def test_add_option_blocked_after_finalization(
    engine, db, test_admin, complete_season_with_meetup
):
    """Cannot add options after the meetup is finalized."""
    _, meetup, opt1, _ = complete_season_with_meetup
    meetup.finalized_option_id = opt1.id
    await db.commit()

    future = datetime.utcnow() + timedelta(weeks=4)
    async with make_client(engine, test_admin) as client:
        resp = await client.post(
            "/meetup/option",
            data={
                "event_date": future.strftime("%Y-%m-%d"),
                "event_time": "19:00",
                "location": "New Place",
            },
        )
    assert resp.status_code == 302

    async with make_client(engine, test_admin) as client:
        resp = await client.get("/meetup")
    assert "New Place" not in resp.text


# ---------------------------------------------------------------------------
# Voting
# ---------------------------------------------------------------------------


async def test_vote_toggle_on(engine, db, test_user, complete_season_with_meetup):
    """POST /meetup/vote/{id} adds a vote."""
    _, _, opt1, _ = complete_season_with_meetup
    async with make_client(engine, test_user) as client:
        resp = await client.post(f"/meetup/vote/{opt1.id}")
    assert resp.status_code == 302

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert "Voted" in resp.text


async def test_vote_toggle_off(engine, db, test_user, complete_season_with_meetup):
    """Voting twice on the same option removes the vote."""
    _, _, opt1, _ = complete_season_with_meetup
    async with make_client(engine, test_user) as client:
        await client.post(f"/meetup/vote/{opt1.id}")
    async with make_client(engine, test_user) as client:
        await client.post(f"/meetup/vote/{opt1.id}")

    # Check no votes remain for this user on this option
    from sqlalchemy import select

    result = await db.execute(
        select(MeetupVote).where(
            MeetupVote.option_id == opt1.id, MeetupVote.user_id == test_user.id
        )
    )
    assert result.scalar_one_or_none() is None


async def test_multi_vote(engine, db, test_user, complete_season_with_meetup):
    """User can vote for multiple options."""
    _, _, opt1, opt2 = complete_season_with_meetup
    async with make_client(engine, test_user) as client:
        await client.post(f"/meetup/vote/{opt1.id}")
    async with make_client(engine, test_user) as client:
        await client.post(f"/meetup/vote/{opt2.id}")

    from sqlalchemy import select

    result = await db.execute(select(MeetupVote).where(MeetupVote.user_id == test_user.id))
    votes = list(result.scalars().all())
    assert len(votes) == 2


async def test_unvote_one_preserves_other(engine, db, test_user, complete_season_with_meetup):
    """Vote for both options, unvote one — the other must survive."""
    _, _, opt1, opt2 = complete_season_with_meetup
    # Vote for both
    async with make_client(engine, test_user) as client:
        await client.post(f"/meetup/vote/{opt1.id}")
    async with make_client(engine, test_user) as client:
        await client.post(f"/meetup/vote/{opt2.id}")

    # Unvote opt1
    async with make_client(engine, test_user) as client:
        await client.post(f"/meetup/vote/{opt1.id}")

    from sqlalchemy import select

    # opt1 vote should be gone
    r1 = await db.execute(
        select(MeetupVote).where(
            MeetupVote.option_id == opt1.id, MeetupVote.user_id == test_user.id
        )
    )
    assert r1.scalar_one_or_none() is None

    # opt2 vote must still exist
    r2 = await db.execute(
        select(MeetupVote).where(
            MeetupVote.option_id == opt2.id, MeetupVote.user_id == test_user.id
        )
    )
    assert r2.scalar_one_or_none() is not None


async def test_repeated_vote_toggle_cycle(engine, db, test_user, complete_season_with_meetup):
    """Rapidly toggling votes across options must never corrupt other votes.

    Reproduces: vote both → unvote A → revote A → unvote B → check A survives.
    """
    _, _, opt1, opt2 = complete_season_with_meetup

    from sqlalchemy import select

    async def vote_counts():
        """Return (opt1_votes, opt2_votes) from the DB via raw connection."""
        # Use raw SQL to bypass ORM identity map / caching
        raw = await db.execute(
            select(MeetupVote.option_id, func.count())
            .where(
                MeetupVote.user_id == test_user.id,
                MeetupVote.option_id.in_([opt1.id, opt2.id]),
            )
            .group_by(MeetupVote.option_id)
        )
        counts = dict(raw.all())
        return counts.get(opt1.id, 0), counts.get(opt2.id, 0)

    async def click(option_id):
        async with make_client(engine, test_user) as client:
            await client.post(f"/meetup/vote/{option_id}")

    # Round 1: vote both
    await click(opt1.id)
    await click(opt2.id)
    assert await vote_counts() == (1, 1), "both should have 1 vote"

    # Round 2: unvote opt1
    await click(opt1.id)
    assert await vote_counts() == (0, 1), "opt1 removed, opt2 untouched"

    # Round 3: revote opt1
    await click(opt1.id)
    assert await vote_counts() == (1, 1), "both should have 1 vote again"

    # Round 4: unvote opt2
    await click(opt2.id)
    assert await vote_counts() == (1, 0), "opt2 removed, opt1 untouched"

    # Round 5: unvote opt1
    await click(opt1.id)
    assert await vote_counts() == (0, 0), "both removed"

    # Round 6: vote both again from scratch
    await click(opt1.id)
    await click(opt2.id)
    assert await vote_counts() == (1, 1), "both should have 1 vote from scratch"


async def test_vote_blocked_after_finalization(engine, db, test_user, complete_season_with_meetup):
    """Cannot vote after meetup is finalized."""
    _, meetup, opt1, opt2 = complete_season_with_meetup
    meetup.finalized_option_id = opt1.id
    await db.commit()

    async with make_client(engine, test_user) as client:
        await client.post(f"/meetup/vote/{opt2.id}")

    from sqlalchemy import select

    result = await db.execute(select(MeetupVote).where(MeetupVote.user_id == test_user.id))
    assert result.scalar_one_or_none() is None


# ---------------------------------------------------------------------------
# Delete option
# ---------------------------------------------------------------------------


async def test_delete_own_option(engine, db, test_user, complete_season_with_meetup):
    """User can delete their own option if no others voted on it."""
    _, meetup, _, _ = complete_season_with_meetup
    # Create an option by the test user
    opt = MeetupOption(
        meetup_id=meetup.id,
        proposed_by=test_user.id,
        event_datetime=datetime.utcnow() + timedelta(weeks=4),
        location="My Place",
    )
    db.add(opt)
    await db.commit()
    await db.refresh(opt)

    async with make_client(engine, test_user) as client:
        resp = await client.post(f"/meetup/option/{opt.id}/delete")
    assert resp.status_code == 302

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert "My Place" not in resp.text


async def test_delete_blocked_with_other_votes(
    engine, db, test_user, extra_user, complete_season_with_meetup
):
    """Cannot delete option if another user voted on it."""
    _, meetup, _, _ = complete_season_with_meetup
    opt = MeetupOption(
        meetup_id=meetup.id,
        proposed_by=test_user.id,
        event_datetime=datetime.utcnow() + timedelta(weeks=4),
        location="My Place",
    )
    db.add(opt)
    await db.flush()
    db.add(MeetupVote(option_id=opt.id, user_id=extra_user.id))
    await db.commit()
    await db.refresh(opt)

    async with make_client(engine, test_user) as client:
        await client.post(f"/meetup/option/{opt.id}/delete")

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert "My Place" in resp.text


# ---------------------------------------------------------------------------
# Admin controls
# ---------------------------------------------------------------------------


async def test_admin_finalize(engine, db, test_admin, complete_season_with_meetup):
    """Admin can manually finalize the meetup."""
    _, _, opt1, _ = complete_season_with_meetup
    async with make_client(engine, test_admin) as client:
        resp = await client.post("/meetup/finalize", data={"option_id": str(opt1.id)})
    assert resp.status_code == 302

    async with make_client(engine, test_admin) as client:
        resp = await client.get("/meetup")
    assert "Meetup Scheduled!" in resp.text
    assert "Monk" in resp.text


async def test_admin_update_deadline(engine, db, test_admin, complete_season_with_meetup):
    """Admin can update the voting deadline."""
    future = datetime.utcnow() + timedelta(weeks=4)
    async with make_client(engine, test_admin) as client:
        resp = await client.post(
            "/meetup/deadline",
            data={
                "deadline_date": future.strftime("%Y-%m-%d"),
                "deadline_time": "23:59",
            },
        )
    assert resp.status_code == 302


# ---------------------------------------------------------------------------
# Reactive finalization
# ---------------------------------------------------------------------------


async def test_reactive_finalization_on_page_load(
    engine, db, test_user, test_admin, complete_season_with_meetup
):
    """When deadline has passed, loading the page auto-finalizes with top-voted option."""
    _, meetup, opt1, opt2 = complete_season_with_meetup

    # Vote: opt1 gets 2 votes, opt2 gets 1
    db.add(MeetupVote(option_id=opt1.id, user_id=test_user.id))
    db.add(MeetupVote(option_id=opt1.id, user_id=test_admin.id))
    db.add(MeetupVote(option_id=opt2.id, user_id=test_user.id))
    meetup.deadline = datetime.utcnow() - timedelta(hours=1)
    await db.commit()

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert "Meetup Scheduled!" in resp.text
    assert "Monk" in resp.text  # opt1 (Monk) had more votes


async def test_zero_vote_poll_falls_back_instead_of_deadlocking(
    engine, db, test_user, complete_season_with_meetup
):
    """A poll nobody voted in used to stick forever — voting closes at the
    deadline, so there was no way back. Now it takes the earliest date left."""
    _, meetup, opt1, opt2 = complete_season_with_meetup
    # opt2 is sooner; neither has a single vote.
    opt1.event_datetime = datetime.utcnow() + timedelta(weeks=5)
    opt2.event_datetime = datetime.utcnow() + timedelta(weeks=3)
    meetup.deadline = datetime.utcnow() - timedelta(hours=1)
    await db.commit()

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert "Meetup Scheduled!" in resp.text
    assert "Mixed session" in resp.text  # opt2, the earliest still upcoming

    await db.refresh(meetup)
    assert meetup.finalized_option_id == opt2.id


async def test_zero_vote_poll_with_only_past_dates_warns_once(
    engine, db, test_user, complete_season_with_meetup
):
    """Nothing left to schedule: warn the club, and only once."""
    _, meetup, opt1, opt2 = complete_season_with_meetup
    opt1.event_datetime = datetime.utcnow() - timedelta(days=2)
    opt2.event_datetime = datetime.utcnow() - timedelta(days=1)
    meetup.deadline = datetime.utcnow() - timedelta(hours=1)
    await db.commit()

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert "Meetup Scheduled!" not in resp.text

    await db.refresh(meetup)
    assert meetup.finalized_option_id is None
    assert meetup.stalled_notice_sent is True

    # A second page load must not re-send the warning.
    meetup.stalled_notice_sent = False
    await db.commit()
    async with make_client(engine, test_user) as client:
        await client.get("/meetup")
    await db.refresh(meetup)
    assert meetup.stalled_notice_sent is True


async def test_vote_tie_breaks_toward_the_earlier_meeting_date(
    engine, db, test_user, test_admin, complete_season_with_meetup
):
    """Ties used to go to whichever option was seeded first, which was always
    an auto-generated one. Now the sooner date wins."""
    _, meetup, opt1, opt2 = complete_season_with_meetup
    opt1.event_datetime = datetime.utcnow() + timedelta(weeks=5)
    opt2.event_datetime = datetime.utcnow() + timedelta(weeks=3)
    db.add(MeetupVote(option_id=opt1.id, user_id=test_user.id))
    db.add(MeetupVote(option_id=opt2.id, user_id=test_admin.id))
    meetup.deadline = datetime.utcnow() - timedelta(hours=1)
    await db.commit()

    async with make_client(engine, test_user) as client:
        await client.get("/meetup")

    await db.refresh(meetup)
    assert meetup.finalized_option_id == opt2.id


async def test_option_dated_before_the_deadline_is_rejected(
    engine, db, test_user, complete_season_with_meetup
):
    """A date inside the voting window could win and then already be past."""
    _, meetup, _, _ = complete_season_with_meetup
    # The form takes a club-local date: take the day before the deadline in club
    # time. The UTC date failed every evening Pacific, when UTC is already a day
    # ahead and 19:00 "that day" lands after the deadline.
    too_soon = clock.to_local(meetup.deadline) - timedelta(days=1)
    async with make_client(engine, test_user) as client:
        resp = await client.post(
            "/meetup/option",
            data={
                "event_date": too_soon.strftime("%Y-%m-%d"),
                "event_time": "19:00",
                "location": "Too Soon Cafe",
            },
        )
    assert resp.status_code == 302
    assert "meetup_err=tooearly" in resp.headers["location"]

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert "Too Soon Cafe" not in resp.text


async def test_impossible_date_reports_an_error(engine, test_user, complete_season_with_meetup):
    """Feb 31 used to redirect silently, so the form looked like it did nothing."""
    async with make_client(engine, test_user) as client:
        resp = await client.post(
            "/meetup/option",
            data={"event_date": "2027-02-31", "event_time": "19:00", "location": "Nowhere"},
        )
    assert resp.status_code == 302
    assert "meetup_err=baddate" in resp.headers["location"]

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup?meetup_err=baddate")
    assert "doesn&#39;t exist" in resp.text or "doesn't exist" in resp.text


async def test_countdown_deadline_is_utc_marked(engine, test_user, complete_season_with_meetup):
    """Without the Z the browser reads the timestamp as local and the countdown
    is wrong by the viewer's offset."""
    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    match = re.search(r'data-deadline="([^"]+)"', resp.text)
    assert match, "countdown element missing"
    assert match.group(1).endswith("Z")


async def test_ics_download_for_finalized_meetup(engine, test_user, finalized_meetup):
    """The calendar file carries UTC stamps so clients localise them correctly."""
    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup/calendar.ics")
    assert resp.status_code == 200
    assert "text/calendar" in resp.headers["content-type"]
    assert "BEGIN:VEVENT" in resp.text
    assert re.search(r"DTSTART:\d{8}T\d{6}Z", resp.text)
    assert "END:VCALENDAR" in resp.text


async def test_ics_unavailable_before_finalization(engine, test_user, complete_season_with_meetup):
    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup/calendar.ics", follow_redirects=False)
    assert resp.status_code == 302


async def test_finalized_meetup_hides_option_tallies(
    engine, db, test_user, complete_season_with_meetup
):
    """Finalized view shows only the chosen option — no leftover poll results."""
    _, meetup, opt1, _ = complete_season_with_meetup
    meetup.finalized_option_id = opt1.id
    await db.commit()

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert "Meetup Scheduled!" in resp.text
    assert "Monk" in resp.text
    assert "All Options" not in resp.text
    assert "Mixed session" not in resp.text


# ---------------------------------------------------------------------------
# Complete page — meetup section rendered inline
# ---------------------------------------------------------------------------


async def test_complete_page_shows_meetup_poll_inline(
    engine, test_user, complete_season_with_meetup
):
    """The /complete page embeds the meetup poll so members can vote in place."""
    async with make_client(engine, test_user) as client:
        resp = await client.get("/complete")
    assert resp.status_code == 200
    assert "Vote for all times that work" in resp.text
    assert "Monk" in resp.text
    assert 'action="/meetup/vote/' in resp.text


async def test_complete_page_shows_rsvp_inline_when_finalized(engine, test_user, finalized_meetup):
    """The /complete page embeds the RSVP form once the meetup is finalized."""
    async with make_client(engine, test_user) as client:
        resp = await client.get("/complete")
    assert resp.status_code == 200
    assert "Are you coming?" in resp.text
    assert 'action="/meetup/rsvp"' in resp.text
    assert "Vote for all times that work" not in resp.text


async def test_complete_page_forms_return_to_complete(
    engine, test_user, complete_season_with_meetup
):
    """Forms embedded on /complete carry return_to=/complete so posts bounce back."""
    async with make_client(engine, test_user) as client:
        resp = await client.get("/complete")
    assert 'name="return_to" value="/complete"' in resp.text


async def test_meetup_page_forms_return_to_meetup(engine, test_user, complete_season_with_meetup):
    """Forms on the standalone /meetup page keep redirecting back to /meetup."""
    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert 'name="return_to" value="/meetup"' in resp.text


async def test_vote_redirects_back_to_complete(engine, test_user, complete_season_with_meetup):
    """Voting from the embedded section returns to /complete anchored at the section."""
    _, _, opt1, _ = complete_season_with_meetup
    async with make_client(engine, test_user) as client:
        resp = await client.post(f"/meetup/vote/{opt1.id}", data={"return_to": "/complete"})
    assert resp.status_code == 302
    assert resp.headers["location"] == "/complete#meetup"


async def test_rsvp_redirects_back_to_complete(engine, test_user, finalized_meetup):
    """RSVPing from the embedded section returns to /complete anchored at the section."""
    async with make_client(engine, test_user) as client:
        resp = await client.post(
            "/meetup/rsvp",
            data={"status": "attending", "venue": "in_person", "return_to": "/complete"},
        )
    assert resp.status_code == 302
    assert resp.headers["location"] == "/complete#meetup"


async def test_tampered_return_to_falls_back_to_meetup(
    engine, test_user, complete_season_with_meetup
):
    """A return_to outside the allowlist must not become an open redirect."""
    _, _, opt1, _ = complete_season_with_meetup
    async with make_client(engine, test_user) as client:
        resp = await client.post(
            f"/meetup/vote/{opt1.id}", data={"return_to": "https://evil.example/"}
        )
    assert resp.status_code == 302
    assert resp.headers["location"] == "/meetup"


# ---------------------------------------------------------------------------
# RSVP
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def finalized_meetup(db, complete_season_with_meetup):
    """Returns a meetup finalized on opt1."""
    _, meetup, opt1, _ = complete_season_with_meetup
    meetup.finalized_option_id = opt1.id
    await db.commit()
    return meetup, opt1


async def test_rsvp_submit_attending(engine, db, test_user, finalized_meetup):
    """POST /meetup/rsvp saves an attending RSVP with in_person venue."""
    meetup, _ = finalized_meetup
    async with make_client(engine, test_user) as client:
        resp = await client.post(
            "/meetup/rsvp",
            data={"status": "attending", "venue": "in_person"},
        )
    assert resp.status_code == 302

    from sqlalchemy import select as sa_select

    result = await db.execute(
        sa_select(MeetupRsvp).where(
            MeetupRsvp.meetup_id == meetup.id,
            MeetupRsvp.user_id == test_user.id,
        )
    )
    rsvp = result.scalar_one()
    assert rsvp.status == "attending"
    assert rsvp.venue == "in_person"
    assert rsvp.discord_ok is None


async def test_rsvp_remote_with_discord(engine, db, test_user, finalized_meetup):
    """Remote RSVP with discord_ok=True is stored correctly."""
    meetup, _ = finalized_meetup
    async with make_client(engine, test_user) as client:
        await client.post(
            "/meetup/rsvp",
            data={"status": "attending", "venue": "remote", "discord_ok": "true"},
        )

    from sqlalchemy import select as sa_select

    result = await db.execute(sa_select(MeetupRsvp).where(MeetupRsvp.meetup_id == meetup.id))
    rsvp = result.scalar_one()
    assert rsvp.venue == "remote"
    assert rsvp.discord_ok is True


async def test_rsvp_not_attending_clears_venue(engine, db, test_user, finalized_meetup):
    """not_attending status stores no venue even if one is passed."""
    meetup, _ = finalized_meetup
    async with make_client(engine, test_user) as client:
        await client.post(
            "/meetup/rsvp",
            data={"status": "not_attending", "venue": "in_person"},
        )

    from sqlalchemy import select as sa_select

    result = await db.execute(sa_select(MeetupRsvp).where(MeetupRsvp.meetup_id == meetup.id))
    rsvp = result.scalar_one()
    assert rsvp.status == "not_attending"
    assert rsvp.venue is None
    assert rsvp.discord_ok is None


async def test_rsvp_update_overwrites_previous(engine, db, test_user, finalized_meetup):
    """Submitting RSVP twice updates the existing row (upsert)."""
    meetup, _ = finalized_meetup
    async with make_client(engine, test_user) as client:
        await client.post("/meetup/rsvp", data={"status": "attending", "venue": "in_person"})
        await client.post("/meetup/rsvp", data={"status": "not_attending"})

    from sqlalchemy import func as sa_func
    from sqlalchemy import select as sa_select

    count = await db.scalar(sa_select(sa_func.count()).where(MeetupRsvp.meetup_id == meetup.id))
    assert count == 1

    result = await db.execute(sa_select(MeetupRsvp).where(MeetupRsvp.meetup_id == meetup.id))
    rsvp = result.scalar_one()
    assert rsvp.status == "not_attending"


async def test_rsvp_rejected_on_unfinalized_meetup(engine, test_user, complete_season_with_meetup):
    """POST /meetup/rsvp on an unfinalized meetup redirects without saving."""
    async with make_client(engine, test_user) as client:
        resp = await client.post("/meetup/rsvp", data={"status": "attending", "venue": "in_person"})
    assert resp.status_code == 302


async def test_rsvp_prompt_is_loud_before_answering(engine, test_user, finalized_meetup):
    """Before RSVPing, the page shows the attention-grabbing call-to-action."""
    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert resp.status_code == 200
    assert "You haven't RSVP'd yet" in resp.text
    assert "Submit RSVP" in resp.text
    assert "Update RSVP" not in resp.text


async def test_rsvp_prompt_is_discreet_after_answering(engine, db, test_user, finalized_meetup):
    """After RSVPing, the loud prompt collapses to a one-line summary."""
    meetup, _ = finalized_meetup
    db.add(
        MeetupRsvp(meetup_id=meetup.id, user_id=test_user.id, status="attending", venue="in_person")
    )
    await db.commit()

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert resp.status_code == 200
    assert "You haven't RSVP'd yet" not in resp.text
    assert "You're in" in resp.text
    assert "Update RSVP" in resp.text


async def test_rsvp_summary_shown_on_meetup_page(
    engine, db, test_user, test_admin, finalized_meetup
):
    """Finalized meetup page shows RSVP summary with attendee names."""
    meetup, _ = finalized_meetup
    db.add(
        MeetupRsvp(meetup_id=meetup.id, user_id=test_user.id, status="attending", venue="in_person")
    )
    db.add(MeetupRsvp(meetup_id=meetup.id, user_id=test_admin.id, status="not_attending"))
    await db.commit()

    async with make_client(engine, test_user) as client:
        resp = await client.get("/meetup")
    assert resp.status_code == 200
    assert "Coming" in resp.text
    assert "Can't make it" in resp.text
    assert "in person" in resp.text


async def test_rsvp_maybe_with_remote_discord(engine, db, test_user, finalized_meetup):
    """maybe status with remote venue and discord is stored and displayed."""
    meetup, _ = finalized_meetup
    async with make_client(engine, test_user) as client:
        await client.post(
            "/meetup/rsvp",
            data={"status": "maybe", "venue": "remote", "discord_ok": "true"},
        )

    from sqlalchemy import select as sa_select

    result = await db.execute(sa_select(MeetupRsvp).where(MeetupRsvp.meetup_id == meetup.id))
    rsvp = result.scalar_one()
    assert rsvp.status == "maybe"
    assert rsvp.venue == "remote"
    assert rsvp.discord_ok is True


async def test_rsvp_invalid_status_ignored(engine, db, test_user, finalized_meetup):
    """An invalid status value redirects without creating a row."""
    meetup, _ = finalized_meetup
    async with make_client(engine, test_user) as client:
        resp = await client.post("/meetup/rsvp", data={"status": "yes_definitely"})
    assert resp.status_code == 302

    from sqlalchemy import func as sa_func
    from sqlalchemy import select as sa_select

    count = await db.scalar(sa_select(sa_func.count()).where(MeetupRsvp.meetup_id == meetup.id))
    assert count == 0


# ---------------------------------------------------------------------------
# Admin option update (location + is_hybrid)
# ---------------------------------------------------------------------------


async def test_admin_can_update_location(engine, db, test_admin, finalized_meetup):
    """Admin can update the finalized option's location."""
    meetup, opt1 = finalized_meetup
    async with make_client(engine, test_admin) as client:
        resp = await client.post(
            f"/admin/meetup/option/{opt1.id}",
            data={"location": "Chris's place — 42 Elm St", "is_hybrid": ""},
        )
    assert resp.status_code == 302

    await db.refresh(opt1)
    assert opt1.location == "Chris's place — 42 Elm St"
    assert opt1.is_hybrid is False


async def test_admin_can_set_hybrid(engine, db, test_admin, finalized_meetup):
    """Admin can mark the finalized option as hybrid."""
    meetup, opt1 = finalized_meetup
    async with make_client(engine, test_admin) as client:
        await client.post(
            f"/admin/meetup/option/{opt1.id}",
            data={"location": "Hybrid — Library + Discord", "is_hybrid": "true"},
        )

    await db.refresh(opt1)
    assert opt1.is_hybrid is True


async def test_only_finalized_option_url_accepted(engine, db, test_admin, finalized_meetup):
    """Update is rejected (redirect) when URL option_id is not the finalized option."""
    meetup, opt1 = finalized_meetup
    wrong_id = opt1.id + 999
    async with make_client(engine, test_admin) as client:
        resp = await client.post(
            f"/admin/meetup/option/{wrong_id}",
            data={"location": "Sneaky change", "is_hybrid": ""},
        )
    assert resp.status_code == 302
    await db.refresh(opt1)
    assert opt1.location == "Monk"


async def test_admin_cannot_update_non_finalized_option(
    engine, db, test_admin, complete_season_with_meetup
):
    """Admin update is rejected if the option isn't the finalized one."""
    _, meetup, opt1, opt2 = complete_season_with_meetup
    meetup.finalized_option_id = opt1.id
    await db.commit()

    async with make_client(engine, test_admin) as client:
        resp = await client.post(
            f"/admin/meetup/option/{opt2.id}",
            data={"location": "Wrong option", "is_hybrid": ""},
        )
    assert resp.status_code == 302

    from sqlalchemy import select as sa_select

    result = await db.execute(sa_select(MeetupOption).where(MeetupOption.id == opt2.id))
    opt = result.scalar_one()
    assert opt.location == "Mixed session"


async def test_hybrid_flag_controls_venue_section_in_page(engine, db, test_admin, finalized_meetup):
    """IS_HYBRID JS var is true only when is_hybrid is set on the finalized option."""
    meetup, opt1 = finalized_meetup

    async with make_client(engine, test_admin) as client:
        resp = await client.get("/meetup")
    assert "IS_HYBRID = false" in resp.text

    opt1.is_hybrid = True
    await db.commit()

    async with make_client(engine, test_admin) as client:
        resp = await client.get("/meetup")
    assert "IS_HYBRID = true" in resp.text
