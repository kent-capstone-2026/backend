import uuid
from datetime import date, datetime, timezone
from enum import Enum

from sqlalchemy import JSON, CheckConstraint, Column, DateTime, Integer, LargeBinary, UniqueConstraint, event, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def tz_datetime(nullable: bool = False) -> Column:
    """A timezone-aware timestamp (timestamptz on Postgres). SQLite returns these naive;
    `auth.tokens.as_utc` puts the zone back before comparing."""
    return Column(DateTime(timezone=True), nullable=nullable)


class ReadingProgress(str, Enum):
    NOT_STARTED = "not_started"
    JUST_STARTED = "just_started"
    HALFWAY = "halfway"
    ALMOST_FINISHED = "almost_finished"
    DONE = "done"


class ScanStatus(str, Enum):
    """Lifecycle of a bookshelf scan. The scans table doubles as the work queue:
    workers claim the oldest `queued` row and move it through `processing`."""

    QUEUED = "queued"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # Ready but never confirmed within the review window; photos and books are gone.
    EXPIRED = "expired"


class MatchState(str, Enum):
    MATCHED = "matched"
    NEEDS_REVIEW = "needs_review"
    NOT_FOUND = "not_found"


class User(SQLModel, table=True):
    """A person. How they sign in lives in UserIdentity, so one person can use
    Google today and Apple tomorrow and still be one account."""

    # A UUIDv7 made by Postgres 18's uuidv7() when the row is inserted: it can't be guessed
    # or counted like 1, 2, 3, and because it starts with the time, new rows still go at
    # the end of the index. Like the old serial id, it is None until the row is flushed.
    id: uuid.UUID | None = Field(default=None, primary_key=True, sa_column_kwargs={"server_default": text("uuidv7()")})
    email: str = Field(unique=True, index=True)
    # True once a provider has asserted the address belongs to this person.
    email_verified: bool = False
    first_name: str | None = None
    last_name: str | None = None
    avatar_url: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class UserIdentity(SQLModel, table=True):
    """One way of signing in ("google", "apple"). Keyed on the provider's stable
    subject id, never on email: emails change and get recycled."""

    __table_args__ = (UniqueConstraint("provider", "provider_user_id"),)

    id: int | None = Field(default=None, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", index=True)
    provider: str
    provider_user_id: str
    # The address the provider reported at link time, for support and auditing.
    provider_email: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class RefreshToken(SQLModel, table=True):
    """One row per refresh token we have issued, stored as a hash. Tokens rotate on
    every use; revoked rows are kept so a replayed token can be detected."""

    id: int | None = Field(default=None, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", index=True)
    token_hash: str = Field(unique=True, index=True)
    expires_at: datetime = Field(sa_column=tz_datetime())
    created_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())
    revoked_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))
    # e.g. "iPhone 15" or "web", so a user can see and end their sessions later.
    device_label: str | None = None


class UserCredential(SQLModel, table=True):
    """A password for signing in with email. Argon2id hash only; the password is never stored."""

    user_id: uuid.UUID = Field(foreign_key="user.id", primary_key=True)
    password_hash: str
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class EmailCode(SQLModel, table=True):
    """A one-time sign-in code emailed to a user: the second factor for email sign-in.
    The row is the "challenge"; its id is the handle the app holds while the user reads
    their email. The code itself is only stored hashed."""

    id: str = Field(primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", index=True)
    purpose: str = "sign_in"
    code_hash: str
    expires_at: datetime = Field(sa_column=tz_datetime())
    created_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())
    last_sent_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())
    # Set when the code is used or the challenge is abandoned (too many wrong guesses).
    consumed_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))
    attempts: int = 0
    resends: int = 0


class UserRole(SQLModel, table=True):
    """Extra roles beyond a normal user, such as "admin" or "author"."""

    user_id: uuid.UUID = Field(foreign_key="user.id", primary_key=True)
    role: str = Field(primary_key=True)


class Author(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    first_name: str
    last_name: str | None = None
    picture_url: str | None = None
    # Lets us skip authors we've already imported.
    open_library_key: str | None = Field(default=None, unique=True)


class Book(SQLModel, table=True):
    """A book imported from a public source such as Open Library."""

    id: int | None = Field(default=None, primary_key=True)
    book_name: str
    # Open Library only gives a year, not a full date.
    first_publish_year: int | None = None
    # Open Library's cover image id; the image URL is built from it.
    cover_id: int | None = None
    # Lets us skip books we've already imported. A best seller Open Library doesn't list yet
    # has a key of our own, "/works/AB<Apple's book id>", until it does (discover.py).
    open_library_key: str | None = Field(default=None, unique=True)
    # A cover and a blurb from somewhere other than Open Library, for a book it has neither for.
    cover_url: str | None = None
    description: str | None = None


class BookAuthor(SQLModel, table=True):
    """Links a book to each of its authors."""

    book_id: int = Field(foreign_key="book.id", primary_key=True)
    author_id: int = Field(foreign_key="author.id", primary_key=True)


class CustomBook(SQLModel, table=True):
    """A book a user added by hand because we couldn't find it."""

    id: int | None = Field(default=None, primary_key=True)
    book_name: str
    author: str
    release_date: date | None = None
    created_by_id: uuid.UUID = Field(foreign_key="user.id")


class Review(SQLModel, table=True):
    __table_args__ = (
        UniqueConstraint("book_id", "user_id"),
        CheckConstraint("rating BETWEEN 1 AND 5"),
    )

    id: int | None = Field(default=None, primary_key=True)
    book_id: int = Field(foreign_key="book.id")
    user_id: uuid.UUID = Field(foreign_key="user.id")
    rating: int
    content: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class BookshelfEntry(SQLModel, table=True):
    __table_args__ = (
        UniqueConstraint("owner_id", "book_id"),
        UniqueConstraint("owner_id", "custom_book_id"),
        # A foreign key can't point at two tables, so exactly one of these is set.
        CheckConstraint("(book_id IS NULL) != (custom_book_id IS NULL)"),
        CheckConstraint("progress_percent IS NULL OR progress_percent BETWEEN 0 AND 100"),
    )

    id: int | None = Field(default=None, primary_key=True)
    owner_id: uuid.UUID = Field(foreign_key="user.id")
    book_id: int | None = Field(default=None, foreign_key="book.id")
    custom_book_id: int | None = Field(default=None, foreign_key="custombook.id")
    reading_progress: ReadingProgress = ReadingProgress.NOT_STARTED
    # How far through, when known (0-100), and who said so: "manual" or a digital library such
    # as "audible". See reading_progress.py for how the two are kept from fighting.
    progress_percent: int | None = None
    progress_source: str | None = None
    progress_updated_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))
    # When it reached "done", for yearly reading goals. Kept by stamp_finished below, whichever
    # way the progress changed (by hand, a scan, an Audible sync).
    finished_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))
    created_at: datetime = Field(default_factory=utcnow)


@event.listens_for(BookshelfEntry, "before_insert")
@event.listens_for(BookshelfEntry, "before_update")
def stamp_finished(_mapper, _connection, entry: BookshelfEntry) -> None:
    """Record when a book was finished; moving it back off "done" clears the date."""
    if ReadingProgress(entry.reading_progress) == ReadingProgress.DONE:
        if entry.finished_at is None:
            entry.finished_at = utcnow()
    else:
        entry.finished_at = None


class Scan(SQLModel, table=True):
    """One bookshelf scan: the photos a user uploaded and the job that reads them.

    Status values are ScanStatus. A dedicated worker (worker.py) claims `queued` rows
    oldest first; the app polls the row until it is ready, failed or cancelled."""

    id: str = Field(primary_key=True)
    owner_id: uuid.UUID = Field(foreign_key="user.id", index=True)
    status: str = Field(default=ScanStatus.QUEUED.value, index=True)
    # Where the books come from: "photos" (the vision model reads uploaded photos) or
    # "audible" (the user's Audible library is fetched instead; no photos, no model).
    source: str = Field(default="photos")
    # The uploaded photos in blob storage: [{"pathname", "url", "width", "height"}].
    photos: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    # How many times a worker has started this scan; it is failed after too many crashes.
    attempts: int = 0
    error: str | None = None
    worker_id: str | None = None
    model: str | None = None
    # One line about what the worker is doing right now ("Reading shelf 2 of 5"), shown to
    # the user while they wait. Mostly set by the model itself through a tool.
    progress: str | None = None
    # What the model answered, verbatim, and what the run cost: for debugging and tuning.
    raw_output: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    stats: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())
    started_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))
    # Touched by the worker after every model round; also where a cancel is noticed.
    heartbeat_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))
    finished_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))
    confirmed_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))


class WorkerStatus(SQLModel, table=True):
    """A scan worker announces itself here every few seconds while it runs, so the API can
    tell users whether anyone is reading scans right now (and the queue is not just stuck)."""

    id: str = Field(primary_key=True)
    model: str | None = None
    # How many scans it runs at once, and how many it is running now.
    slots: int = 0
    running: int = 0
    started_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())
    last_seen_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())


class ScanItem(SQLModel, table=True):
    """One book the model found in a scan, with its Open Library candidates. The user
    edits these on the review screen before confirming the scan."""

    id: int | None = Field(default=None, primary_key=True)
    scan_id: str = Field(foreign_key="scan.id", index=True)
    # Order on the review screen: shelf by shelf, left to right.
    position: int
    photo_index: int = 0
    shelf: int | None = None
    title: str
    authors: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # Exactly what was printed on the book, as read; `title`/`authors` are the normalised guess.
    raw_text: str | None = None
    confidence: str = "medium"  # high | medium | low
    source: str = "read"  # read | inferred | hidden
    kind: str | None = None  # spine | flat | face
    isbn: str | None = None
    notes: str | None = None
    # From digital-library imports only: the item's id there (an Audible ASIN), so a later sync
    # can find the shelf entry, and how far the reader had got when it was imported.
    external_id: str | None = Field(default=None, index=True)
    progress_percent: int | None = None
    finished: bool = Field(default=False, sa_column_kwargs={"server_default": text("false")})
    # A book visible in the photo but not on the bookshelf itself (floor, desk ...).
    out_of_frame: bool = False
    # Open Library search docs, best first, each with a "score" (0-100).
    candidates: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    selected_key: str | None = None
    match_score: int | None = None
    match_state: str = MatchState.NOT_FOUND.value
    removed: bool = False
    # Set when the scan was confirmed and this book was added to the user's shelf.
    bookshelf_entry_id: int | None = Field(default=None, foreign_key="bookshelfentry.id")


class SearchCache(SQLModel, table=True):
    """What Open Library answered for a search, so we never ask it the same thing twice."""

    # The search text, lowercased with extra spaces removed.
    query: str = Field(primary_key=True)
    results: list[dict] = Field(sa_column=Column(JSON))
    # Refreshed on every search. Searches nobody repeats for a week are deleted.
    last_searched_at: datetime = Field(default_factory=utcnow, index=True)


class AudibleAccount(SQLModel, table=True):
    """A user's Audible account, linked by signing in on Amazon's own page. Bookbinding is
    registered on the account as an Audible device (it shows in Amazon's device list), and
    the tokens that registration returned are kept here encrypted (see audible_link.py)."""

    id: int | None = Field(default=None, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", unique=True, index=True)
    # Audible marketplace, e.g. "us", "uk", "de" (audible_link.COUNTRIES).
    country_code: str
    # The device serial the registration used; needed to tell registrations apart.
    device_serial: str
    customer_name: str | None = None
    # Fernet-encrypted JSON of the Authenticator (access/refresh tokens, device keys, cookies).
    auth_blob: str
    linked_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())
    last_import_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))


class AudibleLink(SQLModel, table=True):
    """A sign-in that has been started but not finished: the PKCE verifier and device serial
    the login URL was built with, kept until the app brings back Amazon's redirect URL."""

    state: str = Field(primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", index=True)
    country_code: str
    device_serial: str
    code_verifier: str
    created_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())


class UserProfile(SQLModel, table=True):
    user_id: uuid.UUID = Field(primary_key=True, foreign_key="user.id")
    name: str
    username: str | None = Field(default=None, unique=True, index=True)
    bio: str = ""
    title: str = ""
    avatar_tone: str = "clay"
    banner: str = "#4A6530"
    # Lets friends see the book this reader is on. Off unless they turn it on.
    share_reading: bool = Field(default=False, sa_column_kwargs={"server_default": text("false")})
    # Books they mean to finish this year, and which year that was set for: a goal from last
    # year doesn't carry over.
    reading_goal: int | None = None
    reading_goal_year: int | None = None


class ProfilePhoto(SQLModel, table=True):
    user_id: uuid.UUID = Field(primary_key=True, foreign_key="user.id")
    digest: str
    jpeg: bytes = Field(sa_column=Column(LargeBinary, nullable=False))


class Favourite(SQLModel, table=True):
    entry_id: int = Field(primary_key=True, foreign_key="bookshelfentry.id", ondelete="CASCADE")


class TriviaRound(SQLModel, table=True):
    """One themed round of the daily trivia. Every day gets a few, created the first time
    anyone opens the games page (trivia.py); everyone plays the same questions."""

    __table_args__ = (UniqueConstraint("day", "topic"),)

    id: int | None = Field(default=None, primary_key=True)
    # The UTC day the round is open on; it closes at the next UTC midnight.
    day: date = Field(index=True)
    # A key of trivia_bank.TOPICS.
    topic: str
    # trivia_bank question ids, in the order they are asked.
    question_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))


class TriviaAttempt(SQLModel, table=True):
    """One user playing one round. The server times each question and scores the answers,
    so the app can't claim a faster answer than it gave."""

    __table_args__ = (UniqueConstraint("round_id", "user_id"),)

    id: int | None = Field(default=None, primary_key=True)
    round_id: int = Field(foreign_key="triviaround.id", index=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", index=True)
    # Index of the question being answered; equals the question count once finished.
    question_index: int = 0
    # When the current question was shown, so its answer can be timed.
    question_started_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))
    # One {"choice", "correct", "points"} per answered question.
    answers: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    score: int = 0
    correct: int = 0
    started_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())
    finished_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))


# --- Community -------------------------------------------------------------------------------


class Follow(SQLModel, table=True):
    """One reader following another. Two readers who follow each other are friends."""

    __table_args__ = (CheckConstraint("follower_id <> followee_id"),)

    follower_id: uuid.UUID = Field(foreign_key="user.id", primary_key=True, ondelete="CASCADE")
    followee_id: uuid.UUID = Field(foreign_key="user.id", primary_key=True, index=True, ondelete="CASCADE")
    created_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())


class PostKind(str, Enum):
    TEXT = "text"
    PHOTO = "photo"
    BOOK = "book"
    PASSAGE = "passage"
    POLL = "poll"


class Post(SQLModel, table=True):
    """Something a reader shared in the community feed. Every signed-in reader can see it."""

    __table_args__ = (CheckConstraint("rating IS NULL OR rating BETWEEN 1 AND 5"),)

    # A UUIDv7 (see User.id): unguessable, and sorting by it sorts by time, which the feed's
    # paging relies on.
    id: uuid.UUID | None = Field(default=None, primary_key=True, sa_column_kwargs={"server_default": text("uuidv7()")})
    author_id: uuid.UUID = Field(foreign_key="user.id", index=True, ondelete="CASCADE")
    # A PostKind value.
    kind: str
    text: str = ""
    # The book a "book" post is about, and the author's stars for it.
    book_id: int | None = Field(default=None, foreign_key="book.id")
    rating: int | None = None
    spoiler: bool = False
    # One {"pathname", "width", "height"} per photo, in the Blob store (storage.py).
    photos: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    poll_options: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # Set while the author has it pinned to the top of their profile (community.MAX_PINNED).
    pinned_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())


class PostLike(SQLModel, table=True):
    post_id: uuid.UUID = Field(foreign_key="post.id", primary_key=True, ondelete="CASCADE")
    user_id: uuid.UUID = Field(foreign_key="user.id", primary_key=True, index=True, ondelete="CASCADE")
    created_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())


class PollVote(SQLModel, table=True):
    """One reader's answer to a poll post; voting again changes it."""

    post_id: uuid.UUID = Field(foreign_key="post.id", primary_key=True, ondelete="CASCADE")
    user_id: uuid.UUID = Field(foreign_key="user.id", primary_key=True, ondelete="CASCADE")
    # Index into Post.poll_options.
    option: int


class PostComment(SQLModel, table=True):
    """A comment on a post, or a reply to one. Replies are one level deep: a reply to a reply
    is stored as a reply to the comment at the top of the thread."""

    id: uuid.UUID | None = Field(default=None, primary_key=True, sa_column_kwargs={"server_default": text("uuidv7()")})
    post_id: uuid.UUID = Field(foreign_key="post.id", index=True, ondelete="CASCADE")
    author_id: uuid.UUID = Field(foreign_key="user.id", index=True, ondelete="CASCADE")
    parent_id: uuid.UUID | None = Field(default=None, foreign_key="postcomment.id", ondelete="CASCADE")
    text: str
    created_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())


class DismissedPick(SQLModel, table=True):
    """A recommended book a reader answered "Not for me". It is never recommended to them
    again, and it counts as a book they would not pick up (recommender/signals.py)."""

    user_id: uuid.UUID = Field(foreign_key="user.id", primary_key=True, ondelete="CASCADE")
    book_id: int = Field(foreign_key="book.id", primary_key=True)
    created_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())


class TrainedModel(SQLModel, table=True):
    """The recommender's trained model that is loaded right now: one row, id 1. The books it
    knows are in BookVector. Written by `python -m recommender.cli load`, read by
    recommender/store.py."""

    id: int = Field(default=1, primary_key=True)
    # The day it was trained, and what it was trained on.
    made: str
    source: str
    # How many numbers a vector has, how many books the model knows, and how many nearest
    # neighbours each book lists.
    dims: int
    books: int
    neighbours: int
    # The average of the trained readers' vectors: `dims` 4-byte floats (scoring.own_taste).
    typical: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    # The most-liked books as BookVector rows, best first: what a reader is shown while their
    # shelf is too short to go on.
    popular: list[int] = Field(sa_column=Column(ARRAY(Integer), nullable=False))
    loaded_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())


class BookVector(SQLModel, table=True):
    """What training learned about one book. `row` is the book's number in the trained model;
    `neighbours` names other books by theirs."""

    row: int = Field(sa_column=Column(Integer, primary_key=True, autoincrement=False))
    book_id: int = Field(foreign_key="book.id", unique=True)
    # The first author's Open Library key, so one author cannot fill a list of picks.
    author: str
    # One vector per outcome ("would pick it up", "would enjoy it"): `dims` 2-byte floats each.
    picks_up: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    enjoys: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    # The books read by the most similar readers, nearest first.
    neighbours: list[int] = Field(sa_column=Column(ARRAY(Integer), nullable=False))


class WorkAlias(SQLModel, table=True):
    """Another Open Library key for a trained book. Open Library often has one book as several
    works (duplicates nobody merged yet), and a reader's shelf may hold any of them; every
    key the catalog recognised as the same book points at its BookVector row here.

    `row` is deliberately not a foreign key: the two tables are only ever rewritten together
    (recommender/store.py), and the check would cost a lookup for each of half a million rows."""

    open_library_key: str = Field(primary_key=True)
    row: int


class BookListCache(SQLModel, table=True):
    """What discover.py keeps: the last best seller chart fetched for each list, so the home
    screen asks Apple once every few hours and not once per visit, and the Open Library work
    found for each chart book that someone has opened."""

    # A chart's slug ("top", "fantasy"), or "work:<Apple's book id>".
    key: str = Field(primary_key=True)
    payload: dict = Field(sa_column=Column(JSON))
    fetched_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())
