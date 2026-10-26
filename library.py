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


@router.get("")
def list_library(user: CurrentUser, session: Session = Depends(get_session)) -> list[LibraryItemOut]:
    entries = session.exec(select(BookshelfEntry).where(BookshelfEntry.owner_id == user.id).order_by(BookshelfEntry.created_at.desc(), BookshelfEntry.id.desc())).all()
    out = []
    for entry in entries:
        if entry.book_id is not None:
            book = session.get(Book, entry.book_id)
            authors = session.exec(select(Author).join(BookAuthor, BookAuthor.author_id == Author.id).where(BookAuthor.book_id == book.id)).all()
            out.append(LibraryItemOut(
                id=entry.id,
                book_name=book.book_name,
                authors=[author_name(a) for a in authors],
                first_publish_year=book.first_publish_year,
                cover_url=cover_url(book.cover_id) if book.cover_id else None,
                open_library_key=book.open_library_key,
                custom=False,
                reading_progress=entry.reading_progress.value if hasattr(entry.reading_progress, "value") else str(entry.reading_progress),
                added_at=entry.created_at,
            ))
        else:
            custom = session.get(CustomBook, entry.custom_book_id)
            out.append(LibraryItemOut(
                id=entry.id,
                book_name=custom.book_name,
                authors=[a.strip() for a in custom.author.split(",") if a.strip()],
                first_publish_year=custom.release_date.year if custom.release_date else None,
                cover_url=None,
                open_library_key=None,
                custom=True,
                reading_progress=entry.reading_progress.value if hasattr(entry.reading_progress, "value") else str(entry.reading_progress),
                added_at=entry.created_at,
            ))
    return out
