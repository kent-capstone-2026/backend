from datetime import date, datetime, timezone
from enum import Enum

from sqlalchemy import JSON, CheckConstraint, Column, DateTime, UniqueConstraint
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


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class User(SQLModel, table=True):
    """A person. How they sign in lives in UserIdentity, so one person can use
    Google today and Apple tomorrow and still be one account."""

    id: int | None = Field(default=None, primary_key=True)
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
    user_id: int = Field(foreign_key="user.id", index=True)
    provider: str
    provider_user_id: str
    # The address the provider reported at link time, for support and auditing.
    provider_email: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class RefreshToken(SQLModel, table=True):
    """One row per refresh token we have issued, stored as a hash. Tokens rotate on
    every use; revoked rows are kept so a replayed token can be detected."""

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    token_hash: str = Field(unique=True, index=True)
    expires_at: datetime = Field(sa_column=tz_datetime())
    created_at: datetime = Field(default_factory=utcnow, sa_column=tz_datetime())
    revoked_at: datetime | None = Field(default=None, sa_column=tz_datetime(nullable=True))
    # e.g. "iPhone 15" or "web", so a user can see and end their sessions later.
    device_label: str | None = None


class UserCredential(SQLModel, table=True):
    """A password for signing in with email. Argon2id hash only; the password is never stored."""

    user_id: int = Field(foreign_key="user.id", primary_key=True)
    password_hash: str
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class EmailCode(SQLModel, table=True):
    """A one-time sign-in code emailed to a user: the second factor for email sign-in.
    The row is the "challenge"; its id is the handle the app holds while the user reads
    their email. The code itself is only stored hashed."""

    id: str = Field(primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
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

    user_id: int = Field(foreign_key="user.id", primary_key=True)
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
    # Open Library's median page count across editions, when it knows one.
    page_count: int | None = None
    # Lets us skip books we've already imported.
    open_library_key: str | None = Field(default=None, unique=True)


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
    created_by_id: int = Field(foreign_key="user.id")


class Review(SQLModel, table=True):
    __table_args__ = (
        UniqueConstraint("book_id", "user_id"),
        CheckConstraint("rating BETWEEN 1 AND 5"),
    )

    id: int | None = Field(default=None, primary_key=True)
    book_id: int = Field(foreign_key="book.id")
    user_id: int = Field(foreign_key="user.id")
    rating: int
    content: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class BookshelfEntry(SQLModel, table=True):
    __table_args__ = (
        UniqueConstraint("owner_id", "book_id"),
        UniqueConstraint("owner_id", "custom_book_id"),
        # A foreign key can't point at two tables, so exactly one of these is set.
        CheckConstraint("(book_id IS NULL) != (custom_book_id IS NULL)"),
    )

    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(foreign_key="user.id")
    book_id: int | None = Field(default=None, foreign_key="book.id")
    custom_book_id: int | None = Field(default=None, foreign_key="custombook.id")
    reading_progress: ReadingProgress = ReadingProgress.NOT_STARTED
    # The page the reader is on, if they track it.
    current_page: int | None = None
    created_at: datetime = Field(default_factory=utcnow)


class OcrJob(SQLModel, table=True):
    """A bookshelf photo waiting to be read. A worker picks up pending jobs."""

    id: int | None = Field(default=None, primary_key=True)
    owner_id: int = Field(foreign_key="user.id")
    # Where the uploaded photo is stored. Not a local path, so storage can change.
    image_key: str
    status: JobStatus = JobStatus.PENDING
    # Titles found in the photo, once the job is done.
    result: list[str] | None = Field(default=None, sa_column=Column(JSON))
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class SearchCache(SQLModel, table=True):
    """What Open Library answered for a search, so we never ask it the same thing twice."""

    # The search text, lowercased with extra spaces removed.
    query: str = Field(primary_key=True)
    results: list[dict] = Field(sa_column=Column(JSON))
    # Refreshed on every search. Searches nobody repeats for a week are deleted.
    last_searched_at: datetime = Field(default_factory=utcnow, index=True)
