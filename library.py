"""The user's shelf: what confirmed scans (and the book form) put there.

    GET    /library         every book on the signed-in user's shelf, newest first
    POST   /library         add one book from an Open Library search by hand
    POST   /library/custom  add a book Open Library doesn't have, typed in by hand
    DELETE /library/{id}    take one book off the shelf
    DELETE /library         empty the shelf (demo convenience; imported books and authors stay)"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, delete, select, update

from auth.deps import CurrentUser
from books import save_book
from database import get_session
from models import Author, Book, BookAuthor, BookshelfEntry, CustomBook, ScanItem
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


class AddToLibraryRequest(BaseModel):
    # The search the book came from, as for POST /books: only books a search returned can be added.
    query: str
    open_library_key: str


class AddCustomBookRequest(BaseModel):
    book_name: str = Field(min_length=1, max_length=300)
    author: str = Field(min_length=1, max_length=300)


class ClearedOut(BaseModel):
    removed: int


@router.delete("")
def clear_library(user: CurrentUser, session: Session = Depends(get_session)) -> ClearedOut:
    """Remove every book from the signed-in user's shelf. Books and authors imported from
    Open Library are shared and stay; the user's own custom books go with their entries.
    Scan items that pointed at the removed entries are unlinked, so a scan can be
    confirmed again afterwards."""
    entries = session.exec(select(BookshelfEntry).where(BookshelfEntry.owner_id == user.id)).all()
    if not entries:
        return ClearedOut(removed=0)
    entry_ids = [e.id for e in entries]
    custom_ids = [e.custom_book_id for e in entries if e.custom_book_id is not None]
    session.exec(update(ScanItem).where(ScanItem.bookshelf_entry_id.in_(entry_ids)).values(bookshelf_entry_id=None))
    session.exec(delete(BookshelfEntry).where(BookshelfEntry.id.in_(entry_ids)))
    if custom_ids:
        session.exec(delete(CustomBook).where(CustomBook.id.in_(custom_ids)))
    session.commit()
    return ClearedOut(removed=len(entry_ids))


def progress_value(entry: BookshelfEntry) -> str:
    return entry.reading_progress.value if hasattr(entry.reading_progress, "value") else str(entry.reading_progress)


@router.get("")
def list_library(user: CurrentUser, session: Session = Depends(get_session)) -> list[LibraryItemOut]:
    entries = session.exec(select(BookshelfEntry).where(BookshelfEntry.owner_id == user.id).order_by(BookshelfEntry.created_at.desc(), BookshelfEntry.id.desc())).all()
    return to_items(session, entries)


@router.post("", status_code=201)
def add_to_library(body: AddToLibraryRequest, user: CurrentUser, response: Response, session: Session = Depends(get_session)) -> LibraryItemOut:
    """Add a book the user picked from a search. Adding one that is already on the shelf
    answers 200 with the existing entry, so a double tap is harmless."""
    book = save_book(session, body.query, body.open_library_key)
    if book is None:
        raise HTTPException(404, "That book wasn't in the search results")

    def existing() -> BookshelfEntry | None:
        return session.exec(select(BookshelfEntry).where(BookshelfEntry.owner_id == user.id, BookshelfEntry.book_id == book.id)).first()

    entry = existing()
    if entry is None:
        entry = BookshelfEntry(owner_id=user.id, book_id=book.id)
        session.add(entry)
        try:
            session.commit()
            session.refresh(entry)
        except IntegrityError:
            # A simultaneous request added the same book first.
            session.rollback()
            entry = existing()
            response.status_code = 200
    else:
        response.status_code = 200
    return to_items(session, [entry])[0]


@router.post("/custom", status_code=201)
def add_custom_book(body: AddCustomBookRequest, user: CurrentUser, session: Session = Depends(get_session)) -> LibraryItemOut:
    book_name, author = body.book_name.strip(), body.author.strip()
    if not book_name or not author:
        raise HTTPException(422, "A book needs a title and an author")
    custom = CustomBook(book_name=book_name, author=author, created_by_id=user.id)
    session.add(custom)
    session.flush()
    entry = BookshelfEntry(owner_id=user.id, custom_book_id=custom.id)
    session.add(entry)
    session.commit()
    session.refresh(entry)
    return to_items(session, [entry])[0]


@router.delete("/{entry_id}", status_code=204)
def remove_from_library(entry_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    entry = session.get(BookshelfEntry, entry_id)
    # Someone else's book answers the same as a missing one, so ids can't be probed.
    if entry is None or entry.owner_id != user.id:
        raise HTTPException(404, "That book isn't in your library")
    # Unlink scan items, as clear_library does, so the scan can be confirmed again.
    session.exec(update(ScanItem).where(ScanItem.bookshelf_entry_id == entry.id).values(bookshelf_entry_id=None))
    custom_id = entry.custom_book_id
    session.delete(entry)
    if custom_id is not None:
        session.exec(delete(CustomBook).where(CustomBook.id == custom_id))
    session.commit()


def to_items(session: Session, entries: list[BookshelfEntry]) -> list[LibraryItemOut]:
    """Any number of entries in four queries: every statement is a round trip to the
    hosted database, so nothing here is fetched per book."""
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
