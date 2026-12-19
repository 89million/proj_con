import enum
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.looks import Look
from app.looks import resolve as resolve_look


class SeasonState(str, enum.Enum):
    submit = "submit"
    ranking = "ranking"
    bracket = "bracket"
    complete = "complete"


class IdeaStatus(str, enum.Enum):
    proposed = "proposed"
    in_progress = "in_progress"
    done = "done"
    wont_do = "wont_do"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    display_name: Mapped[str | None] = mapped_column(String, nullable=True)
    google_id: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String, nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    email_notifications: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    ads_opted_out: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    @property
    def visible_name(self) -> str:
        return self.display_name or self.name

    @property
    def admin_view(self) -> bool:
        """True when admin-only UI should render for this user.

        `member_view` is a transient per-request flag (set from a cookie in
        get_current_user, never persisted) that lets admins preview the site
        as a regular member. Server-side authorization always checks is_admin.
        """
        return self.is_admin and not getattr(self, "member_view", False)

    @property
    def look(self) -> Look | None:
        """The make-over look this admin is previewing, or None for classic.

        `look_choice` is a transient per-request value (set from a cookie in
        get_current_user, never persisted). Non-admins always get None, so a
        stray cookie can never restyle the site for a member.
        """
        if not self.is_admin:
            return None
        return resolve_look(getattr(self, "look_choice", None))

    books: Mapped[list["Book"]] = relationship("Book", back_populates="submitter")
    borda_votes: Mapped[list["BordaVote"]] = relationship("BordaVote", back_populates="user")
    bracket_votes: Mapped[list["BracketVote"]] = relationship("BracketVote", back_populates="user")
    read_books_added: Mapped[list["ReadBook"]] = relationship(
        "ReadBook", back_populates="added_by_user"
    )
    season_participations: Mapped[list["SeasonParticipant"]] = relationship(
        "SeasonParticipant", back_populates="user"
    )


class Season(Base):
    __tablename__ = "seasons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[SeasonState] = mapped_column(Enum(SeasonState), default=SeasonState.submit)
    page_limit: Mapped[int] = mapped_column(Integer, default=400)
    submit_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ranking_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ranking_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    bracket_round_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_nudge_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    submit_reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    ranking_reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    bracket_reminder_round: Mapped[int | None] = mapped_column(Integer, nullable=True)
    submit_1h_reminder_sent: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0"
    )
    ranking_1h_reminder_sent: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0"
    )
    bracket_1h_reminder_round: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    books: Mapped[list["Book"]] = relationship("Book", back_populates="season")
    seeds: Mapped[list["Seed"]] = relationship("Seed", back_populates="season")
    matchups: Mapped[list["BracketMatchup"]] = relationship(
        "BracketMatchup", back_populates="season"
    )
    participants: Mapped[list["SeasonParticipant"]] = relationship(
        "SeasonParticipant", back_populates="season"
    )


class Book(Base):
    __tablename__ = "books"
    __table_args__ = (
        UniqueConstraint("title", "author", "season_id", name="uq_no_duplicate_titles_per_season"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    author: Mapped[str] = mapped_column(String, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_url: Mapped[str | None] = mapped_column(String, nullable=True)
    submitter_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    season_id: Mapped[int] = mapped_column(ForeignKey("seasons.id"), nullable=False)
    promoted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    submitted_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    submitter: Mapped["User"] = relationship("User", back_populates="books")
    season: Mapped["Season"] = relationship("Season", back_populates="books")
    borda_votes: Mapped[list["BordaVote"]] = relationship("BordaVote", back_populates="book")
    seed: Mapped["Seed | None"] = relationship("Seed", back_populates="book", uselist=False)


class ReadBook(Base):
    """Books the club has already read (admin-managed). Won books can never be re-submitted."""

    __tablename__ = "read_books"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    author: Mapped[str] = mapped_column(String, nullable=False)
    cover_url: Mapped[str | None] = mapped_column(String, nullable=True)
    won: Mapped[bool] = mapped_column(Boolean, default=False)
    pending: Mapped[bool] = mapped_column(Boolean, default=False)
    # Both nullable: books backfilled from before the app existed have no
    # season, and page counts aren't always recoverable. Null page_count just
    # means quotes on this book can't be page-anchored.
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    season_id: Mapped[int | None] = mapped_column(ForeignKey("seasons.id"), nullable=True)
    added_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    added_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    added_by_user: Mapped["User"] = relationship("User", back_populates="read_books_added")
    reviews: Mapped[list["BookReview"]] = relationship(
        "BookReview", back_populates="read_book", cascade="all, delete-orphan"
    )
    quotes: Mapped[list["BookQuote"]] = relationship(
        "BookQuote", back_populates="read_book", cascade="all, delete-orphan"
    )


class BordaVote(Base):
    """A single book's rank within a user's full ranking submission."""

    __tablename__ = "borda_votes"
    __table_args__ = (
        UniqueConstraint("user_id", "season_id", "book_id", name="uq_one_rank_per_book_per_voter"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    season_id: Mapped[int] = mapped_column(ForeignKey("seasons.id"), nullable=False)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"), nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)  # 1 = top choice
    submitted_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    user: Mapped["User"] = relationship("User", back_populates="borda_votes")
    book: Mapped["Book"] = relationship("Book", back_populates="borda_votes")


class Seed(Base):
    """Tournament seed computed from Borda count after all rankings are in."""

    __tablename__ = "seeds"
    __table_args__ = (
        UniqueConstraint("season_id", "book_id", name="uq_one_seed_per_book"),
        UniqueConstraint("season_id", "seed", name="uq_one_book_per_seed"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    season_id: Mapped[int] = mapped_column(ForeignKey("seasons.id"), nullable=False)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"), nullable=False)
    seed: Mapped[int] = mapped_column(Integer, nullable=False)  # 1 = best

    season: Mapped["Season"] = relationship("Season", back_populates="seeds")
    book: Mapped["Book"] = relationship("Book", back_populates="seed")


class BracketMatchup(Base):
    """A single matchup in the bracket. round 1 = earliest round, highest round = Final."""

    __tablename__ = "bracket_matchups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    season_id: Mapped[int] = mapped_column(ForeignKey("seasons.id"), nullable=False)
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)  # slot within round
    book_a_id: Mapped[int] = mapped_column(ForeignKey("books.id"), nullable=False)
    book_b_id: Mapped[int] = mapped_column(ForeignKey("books.id"), nullable=False)
    winner_id: Mapped[int | None] = mapped_column(ForeignKey("books.id"), nullable=True)

    season: Mapped["Season"] = relationship("Season", back_populates="matchups")
    book_a: Mapped["Book"] = relationship("Book", foreign_keys=[book_a_id])
    book_b: Mapped["Book"] = relationship("Book", foreign_keys=[book_b_id])
    winner: Mapped["Book | None"] = relationship("Book", foreign_keys=[winner_id])
    votes: Mapped[list["BracketVote"]] = relationship("BracketVote", back_populates="matchup")


class BracketVote(Base):
    """A user's vote for one book in a specific bracket matchup."""

    __tablename__ = "bracket_votes"
    __table_args__ = (
        UniqueConstraint("user_id", "matchup_id", name="uq_one_vote_per_matchup_per_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    matchup_id: Mapped[int] = mapped_column(ForeignKey("bracket_matchups.id"), nullable=False)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id"), nullable=False)
    voted_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    user: Mapped["User"] = relationship("User", back_populates="bracket_votes")
    matchup: Mapped["BracketMatchup"] = relationship("BracketMatchup", back_populates="votes")
    book: Mapped["Book"] = relationship("Book")


class SeasonParticipant(Base):
    """Explicit per-season participation record. Created when a season is started;
    users can opt out before submitting, and admins can add/remove at any time."""

    __tablename__ = "season_participants"
    __table_args__ = (
        UniqueConstraint("season_id", "user_id", name="uq_one_participant_per_season"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    season_id: Mapped[int] = mapped_column(ForeignKey("seasons.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    season: Mapped["Season"] = relationship("Season", back_populates="participants")
    user: Mapped["User"] = relationship("User", back_populates="season_participations")


class FeatureIdea(Base):
    """A user-submitted feature idea for the app."""

    __tablename__ = "feature_ideas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    complexity: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[IdeaStatus] = mapped_column(
        Enum(IdeaStatus), default=IdeaStatus.proposed, server_default="proposed"
    )
    admin_note: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    author: Mapped["User"] = relationship("User")
    upvotes: Mapped[list["IdeaUpvote"]] = relationship(
        "IdeaUpvote", back_populates="idea", cascade="all, delete-orphan"
    )


class IdeaUpvote(Base):
    """Anonymous upvote on a feature idea (one per user per idea)."""

    __tablename__ = "idea_upvotes"
    __table_args__ = (
        UniqueConstraint("idea_id", "user_id", name="uq_one_upvote_per_user_per_idea"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    idea_id: Mapped[int] = mapped_column(ForeignKey("feature_ideas.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)

    idea: Mapped["FeatureIdea"] = relationship("FeatureIdea", back_populates="upvotes")


class BookReview(Base):
    """A user's star rating and optional text review for a read book."""

    __tablename__ = "book_reviews"
    __table_args__ = (
        UniqueConstraint("read_book_id", "user_id", name="uq_one_review_per_user_per_book"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    read_book_id: Mapped[int] = mapped_column(ForeignKey("read_books.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    rating: Mapped[int] = mapped_column(Integer, nullable=False)  # 1–5 stars
    review_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    read_book: Mapped["ReadBook"] = relationship("ReadBook", back_populates="reviews")
    user: Mapped["User"] = relationship("User")


class Meetup(Base):
    """A scheduling poll for when/where to meet after a season completes."""

    __tablename__ = "meetups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    season_id: Mapped[int] = mapped_column(ForeignKey("seasons.id"), unique=True, nullable=False)
    deadline: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finalized_option_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The two below are about the *poll* closing; event_reminder_sent is about
    # the meetup itself, 24h out.
    reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    reminder_1h_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    event_reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Set once the club has been told the poll expired with nothing to finalize,
    # so the warning goes out exactly once rather than on every check.
    stalled_notice_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    season: Mapped["Season"] = relationship("Season")
    options: Mapped[list["MeetupOption"]] = relationship(
        "MeetupOption",
        back_populates="meetup",
        foreign_keys="MeetupOption.meetup_id",
        cascade="save-update, merge, delete",
    )


class MeetupOption(Base):
    """A proposed date+location for a meetup."""

    __tablename__ = "meetup_options"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meetup_id: Mapped[int] = mapped_column(ForeignKey("meetups.id"), nullable=False)
    proposed_by: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    event_datetime: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    location: Mapped[str] = mapped_column(String, nullable=False)
    is_hybrid: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    meetup: Mapped["Meetup"] = relationship(
        "Meetup", back_populates="options", foreign_keys=[meetup_id]
    )
    proposer: Mapped["User"] = relationship("User")
    votes: Mapped[list["MeetupVote"]] = relationship(
        "MeetupVote", back_populates="option", cascade="save-update, merge, delete"
    )


class MeetupVote(Base):
    """A user's vote indicating a meetup option works for them (multi-vote)."""

    __tablename__ = "meetup_votes"
    __table_args__ = (
        UniqueConstraint("option_id", "user_id", name="uq_one_vote_per_user_per_option"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    option_id: Mapped[int] = mapped_column(ForeignKey("meetup_options.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)

    option: Mapped["MeetupOption"] = relationship("MeetupOption", back_populates="votes")
    user: Mapped["User"] = relationship("User")


class MeetupRsvp(Base):
    """A member's RSVP for a finalized meetup. Always editable."""

    __tablename__ = "meetup_rsvps"
    __table_args__ = (UniqueConstraint("meetup_id", "user_id", name="uq_one_rsvp_per_meetup_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meetup_id: Mapped[int] = mapped_column(ForeignKey("meetups.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    # "attending" | "maybe" | "not_attending"
    status: Mapped[str] = mapped_column(String, nullable=False)
    # "in_person" | "remote" — null when not_attending
    venue: Mapped[str | None] = mapped_column(String, nullable=True)
    # null unless venue == "remote"
    discord_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    meetup: Mapped["Meetup"] = relationship("Meetup")
    user: Mapped["User"] = relationship("User")


class ReadingProgress(Base):
    """A member's self-reported progress through the season's winning book (0–100%)."""

    __tablename__ = "reading_progress"
    __table_args__ = (
        UniqueConstraint("season_id", "user_id", name="uq_one_progress_per_season_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    season_id: Mapped[int] = mapped_column(ForeignKey("seasons.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    percent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    season: Mapped["Season"] = relationship("Season")
    user: Mapped["User"] = relationship("User")


class BookQuote(Base):
    """A passage a member saved from a book, anchored to the page it's on.

    Attached to the book rather than the season, so a wall accretes across
    every season and re-read. Readers who haven't got to the page receive
    scrambled text (see app/fog.py), the same as discussion posts.
    """

    __tablename__ = "book_quotes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    read_book_id: Mapped[int] = mapped_column(ForeignKey("read_books.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    page: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    read_book: Mapped["ReadBook"] = relationship("ReadBook", back_populates="quotes")
    user: Mapped["User"] = relationship("User")


class DiscussionPost(Base):
    """A page-anchored comment on the season's winning book.

    `anchor_page` is the page the comment is about. Readers who haven't got
    that far never receive the real words — the server fogs them first (see
    app/fog.py). Replies inherit their parent's anchor, so a reply can never
    surface before the post it answers.
    """

    __tablename__ = "discussion_posts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    season_id: Mapped[int] = mapped_column(ForeignKey("seasons.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("discussion_posts.id"), nullable=True)
    # A post can open from a passage: the quote lives on the book's wall (it
    # outlasts the season) and the post carries a pointer to it. SET NULL so
    # deleting a quote from the wall degrades the post rather than breaking it.
    quote_id: Mapped[int | None] = mapped_column(
        ForeignKey("book_quotes.id", ondelete="SET NULL"), nullable=True
    )
    anchor_page: Mapped[int] = mapped_column(Integer, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    season: Mapped["Season"] = relationship("Season")
    user: Mapped["User"] = relationship("User")
    quote: Mapped["BookQuote | None"] = relationship("BookQuote")
    parent: Mapped["DiscussionPost | None"] = relationship(
        "DiscussionPost", back_populates="replies", remote_side=[id]
    )
    replies: Mapped[list["DiscussionPost"]] = relationship(
        "DiscussionPost", back_populates="parent", cascade="all, delete-orphan"
    )


class AdImpression(Base):
    """One showing of a THE MONK ad to a member. The absence of a row for an
    ad slug is what lets a member's next ad and 7-day/30h eligibility be
    computed directly, instead of tracked with a counter column."""

    __tablename__ = "ad_impressions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    ad_slug: Mapped[str] = mapped_column(String, nullable=False)
    shown_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    user: Mapped["User"] = relationship("User")


class AppSetting(Base):
    """Single-row global config, editable at runtime (unlike app/config.py env vars).
    Currently just the admin kill switch for THE MONK ads."""

    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ads_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")


class BroadsheetFile(Base):
    """One file of the owner's private Broadsheet news edition (see app/broadsheet.py):
    an edition page (YYYY-MM-DD.html) or its map image, uploaded from the owner's Mac."""

    __tablename__ = "broadsheet_files"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    content_type: Mapped[str] = mapped_column(String, nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
