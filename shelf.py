"""The signed-in user's bookshelf: which books they have, and how far into each."""

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from auth.deps import CurrentUser
from books import save_book
from database import get_session
from models import Author, Book, BookAuthor, BookshelfEntry, CustomBook, ReadingProgress
from open_library import cover_url

router = APIRouter(prefix="/shelf", tags=["shelf"])


class ShelfEntryOut(BaseModel):
    id: int
    # Null for books the user typed in by hand.
    open_library_key: str | None
    book_name: str
    authors: list[str]
    first_publish_year: int | None
    cover_url: str | None
    page_count: int | None
    reading_progress: ReadingProgress
    current_page: int | None


class AddToShelfRequest(BaseModel):
    # The search the book came from, as for POST /books.
    query: str
    open_library_key: str
    reading_progress: ReadingProgress = ReadingProgress.NOT_STARTED


class UpdateShelfEntryRequest(BaseModel):
    reading_progress: ReadingProgress | None = None
    current_page: int | None = Field(default=None, ge=0)


def author_names(session: Session, book_id: int) -> list[str]:
    authors = session.exec(
        select(Author).join(BookAuthor).where(BookAuthor.book_id == book_id).order_by(Author.id)
    ).all()
    return [" ".join(filter(None, [a.first_name, a.last_name])) for a in authors]


def to_entry_out(session: Session, entry: BookshelfEntry) -> ShelfEntryOut:
    progress = {"reading_progress": entry.reading_progress, "current_page": entry.current_page}
    if entry.book_id is not None:
        book = session.get(Book, entry.book_id)
        return ShelfEntryOut(
            id=entry.id,
            open_library_key=book.open_library_key,
            book_name=book.book_name,
            authors=author_names(session, book.id),
            first_publish_year=book.first_publish_year,
            cover_url=cover_url(book.cover_id) if book.cover_id else None,
            page_count=book.page_count,
            **progress,
        )
    custom = session.get(CustomBook, entry.custom_book_id)
    return ShelfEntryOut(
        id=entry.id,
        open_library_key=None,
        book_name=custom.book_name,
        authors=[custom.author],
        first_publish_year=custom.release_date.year if custom.release_date else None,
        cover_url=None,
        page_count=None,
        **progress,
    )


def own_entry(session: Session, user_id: int, entry_id: int) -> BookshelfEntry:
    entry = session.get(BookshelfEntry, entry_id)
    # Someone else's entry answers the same as a missing one, so ids can't be probed.
    if entry is None or entry.owner_id != user_id:
        raise HTTPException(404, "That book isn't on your shelf")
    return entry


@router.get("")
def list_shelf(user: CurrentUser, session: Session = Depends(get_session)) -> list[ShelfEntryOut]:
    entries = session.exec(
        select(BookshelfEntry)
        .where(BookshelfEntry.owner_id == user.id)
        .order_by(BookshelfEntry.created_at.desc(), BookshelfEntry.id.desc())
    ).all()
    return [to_entry_out(session, e) for e in entries]


@router.post("", status_code=201)
def add_to_shelf(
    body: AddToShelfRequest,
    user: CurrentUser,
    response: Response,
    session: Session = Depends(get_session),
) -> ShelfEntryOut:
    """Add a book from a search to the shelf. Adding one that is already there
    returns the existing entry unchanged, so a double tap is harmless."""
    book = save_book(session, body.query, body.open_library_key)
    if book is None:
        raise HTTPException(404, "That book wasn't in the search results")

    def existing():
        return session.exec(
            select(BookshelfEntry).where(
                BookshelfEntry.owner_id == user.id, BookshelfEntry.book_id == book.id
            )
        ).first()

    entry = existing()
    if entry is None:
        entry = BookshelfEntry(
            owner_id=user.id, book_id=book.id, reading_progress=body.reading_progress
        )
        session.add(entry)
        try:
            session.commit()
        except IntegrityError:
            # A simultaneous request added the same book first.
            session.rollback()
            entry = existing()
        else:
            session.refresh(entry)
            return to_entry_out(session, entry)
    response.status_code = 200
    return to_entry_out(session, entry)


@router.patch("/{entry_id}")
def update_shelf_entry(
    entry_id: int,
    body: UpdateShelfEntryRequest,
    user: CurrentUser,
    session: Session = Depends(get_session),
) -> ShelfEntryOut:
    changes = body.model_dump(exclude_unset=True)
    if "reading_progress" in changes and changes["reading_progress"] is None:
        raise HTTPException(422, "reading_progress can't be null")
    entry = own_entry(session, user.id, entry_id)
    for field, value in changes.items():
        setattr(entry, field, value)
    session.commit()
    session.refresh(entry)
    return to_entry_out(session, entry)


@router.delete("/{entry_id}", status_code=204)
def remove_from_shelf(entry_id: int, user: CurrentUser, session: Session = Depends(get_session)):
    session.delete(own_entry(session, user.id, entry_id))
    session.commit()
