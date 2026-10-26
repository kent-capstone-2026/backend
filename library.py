"""The user's shelf: what confirmed scans (and the book form) put there.

    GET /library    every book on the signed-in user's shelf, newest first"""

from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlmodel import Session, select

from auth.deps import CurrentUser
from database import get_session
from models import Author, Book, BookAuthor, BookshelfEntry, CustomBook
from open_library import cover_url

router = APIRouter(prefix="/library", tags=["library"])


class LibraryItemOut(BaseModel):
    id: int
    book_name: str
    authors: list[str]
    first_publish_year: int | None
    cover_url: str | None
    open_library_key: str | None
    # True for books added by hand or without an Open Library match.
    custom: bool
    reading_progress: str
    added_at: datetime


def author_name(author: Author) -> str:
    return f"{author.first_name} {author.last_name}".strip() if author.last_name else author.first_name


def progress_value(entry: BookshelfEntry) -> str:
    return entry.reading_progress.value if hasattr(entry.reading_progress, "value") else str(entry.reading_progress)


@router.get("")
def list_library(user: CurrentUser, session: Session = Depends(get_session)) -> list[LibraryItemOut]:
    """The whole shelf in four queries, however big it is: every statement is a round trip
    to the hosted database, so nothing here is fetched per book."""
    entries = session.exec(select(BookshelfEntry).where(BookshelfEntry.owner_id == user.id).order_by(BookshelfEntry.created_at.desc(), BookshelfEntry.id.desc())).all()
    book_ids = [e.book_id for e in entries if e.book_id is not None]
    custom_ids = [e.custom_book_id for e in entries if e.custom_book_id is not None]

    books: dict[int, Book] = {}
    authors_of: dict[int, list[str]] = {}
    if book_ids:
        books = {b.id: b for b in session.exec(select(Book).where(Book.id.in_(book_ids))).all()}
        rows = session.exec(select(BookAuthor.book_id, Author).join(Author, Author.id == BookAuthor.author_id).where(BookAuthor.book_id.in_(book_ids))).all()
        for book_id, author in rows:
            authors_of.setdefault(book_id, []).append(author_name(author))
    customs: dict[int, CustomBook] = {}
    if custom_ids:
        customs = {c.id: c for c in session.exec(select(CustomBook).where(CustomBook.id.in_(custom_ids))).all()}

    out = []
    for entry in entries:
        if entry.book_id is not None:
            book = books.get(entry.book_id)
            if book is None:
                continue
            out.append(LibraryItemOut(
                id=entry.id,
                book_name=book.book_name,
                authors=authors_of.get(book.id, []),
                first_publish_year=book.first_publish_year,
                cover_url=cover_url(book.cover_id) if book.cover_id else None,
                open_library_key=book.open_library_key,
                custom=False,
                reading_progress=progress_value(entry),
                added_at=entry.created_at,
            ))
        else:
            custom = customs.get(entry.custom_book_id)
            if custom is None:
                continue
            out.append(LibraryItemOut(
                id=entry.id,
                book_name=custom.book_name,
                authors=[a.strip() for a in custom.author.split(",") if a.strip()],
                first_publish_year=custom.release_date.year if custom.release_date else None,
                cover_url=None,
                open_library_key=None,
                custom=True,
                reading_progress=progress_value(entry),
                added_at=entry.created_at,
            ))
    return out
