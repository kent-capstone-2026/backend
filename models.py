from datetime import date, datetime, timezone
from enum import Enum

from sqlalchemy import JSON, CheckConstraint, Column, UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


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
    __table_args__ = (UniqueConstraint("oauth_provider", "oauth_id"),)

    id: int | None = Field(default=None, primary_key=True)
    first_name: str
    last_name: str
    email: str = Field(unique=True, index=True)
    # Null for users who only sign in with OAuth.
    password_hash: str | None = None
    # e.g. "google". Both are null for users who signed up with a password.
    oauth_provider: str | None = None
    oauth_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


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
