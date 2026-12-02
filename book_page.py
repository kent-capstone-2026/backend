"""One book's page: its details, where the signed-in user has it shelved, and where to get it.

    GET /books/works/{work_id}           a book we have imported, by its Open Library work id ("OL893414W")
    PUT /books/works/{work_id}/rating    the signed-in user's stars for it (1-5), or null to take them back
"""

import re
from urllib.parse import quote, quote_plus

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from auth.deps import CurrentUser
from books import cached_search
from database import get_session
from library import LibraryItemOut, authors_by_book, to_items
from models import Book, BookshelfEntry, Review
from open_library import cover_url, work_details
from settings import settings

router = APIRouter(prefix="/books/works", tags=["books"])

# How many Open Library subjects to show; works often list dozens.
SUBJECT_LIMIT = 6


class BuyLink(BaseModel):
    # hardcover | paperback | ebook | audio | library
    format: str
    retailer: str
    note: str
    url: str
    # Independent bookshops get an "Indie pick" badge.
    indie: bool = False


class BookPageOut(BaseModel):
    open_library_key: str
    book_name: str
    authors: list[str]
    first_publish_year: int | None
    cover_url: str | None
    # From Open Library's work record; null when it has none or is unreachable.
    description: str | None
    subjects: list[str]
    # The user's shelf entry for this book, if it is in their library.
    library_entry: LibraryItemOut | None
    # The user's own stars for it (1-5), if they have rated it.
    my_rating: int | None
    buy_links: list[BuyLink]


class RatingRequest(BaseModel):
    # 1-5 stars; null takes the rating back.
    rating: int | None = Field(default=None, ge=1, le=5)


def amazon(query: str, extra: str = "") -> str:
    tag = f"&tag={quote_plus(settings.amazon_associate_tag)}" if settings.amazon_associate_tag else ""
    return f"https://www.amazon.com/s?k={quote_plus(query)}{extra}{tag}"


def buy_links(title: str, author: str | None) -> list[BuyLink]:
    """Retailer searches for the title and author. Searches rather than product pages, since
    we don't store ISBNs per edition; each lands on the book in one tap."""
    q = f"{title} {author}" if author else title
    return [
        BuyLink(format="paperback", retailer="Bookshop.org", note="Supports independent bookshops", url=f"https://bookshop.org/search?keywords={quote_plus(q)}", indie=True),
        BuyLink(format="paperback", retailer="Amazon", note="Free delivery with Prime", url=amazon(q, "&i=stripbooks")),
        BuyLink(format="paperback", retailer="Barnes & Noble", note="Pick up in store", url=f"https://www.barnesandnoble.com/s/{quote(q)}"),
        BuyLink(format="paperback", retailer="ThriftBooks", note="Used copies", url=f"https://www.thriftbooks.com/browse/?b.search={quote_plus(q)}"),
        BuyLink(format="ebook", retailer="Kindle", note="Kindle devices and app", url=amazon(q, "&i=digital-text")),
        BuyLink(format="ebook", retailer="Kobo", note="EPUB, read on any device", url=f"https://www.kobo.com/search?query={quote_plus(q)}"),
        BuyLink(format="audio", retailer="Libro.fm", note="Supports independent bookshops", url=f"https://libro.fm/search?q={quote_plus(q)}", indie=True),
        BuyLink(format="audio", retailer="Audible", note="Or 1 credit with membership", url=f"https://www.audible.com/search?keywords={quote_plus(q)}"),
        BuyLink(format="library", retailer="WorldCat", note="Borrow it free from a library near you", url=f"https://search.worldcat.org/search?q={quote_plus(q)}"),
    ]


def plain_text(text: str) -> str:
    """Open Library descriptions are markdown; the app shows plain text. Drops emphasis and
    heading marks, turns links into their words, and removes source footnotes and rules, so
    "***A Game of Thrones*** is…" reads "A Game of Thrones is…". Catalog sections after a rule
    ("Contains", "Also contained in") list other works, not the book, so they are cut off."""
    text = text.replace("\r\n", "\n")
    catalog = re.search(r"^\s*(?:[-*_]\s*){3,}$\s*(?:\*\*)?\s*(?:contains|also contained in|see also)\b", text, flags=re.M | re.I)
    if catalog:
        text = text[: catalog.start()]
    text = re.sub(r"^\s*\[[^\]]+\]:\s*\S+.*$", "", text, flags=re.M)  # [1]: https://… footnotes
    text = re.sub(r"\s*\(\s*\[source\]\[[^\]]*\]\s*\)", "", text, flags=re.I)  # ([source][1]), and the space before it
    text = re.sub(r"\[((?:\\.|[^\]\\])+)\]\([^)]*\)", r"\1", text)  # [words](url), words may hold \[ \]
    text = re.sub(r"\[((?:\\.|[^\]\\])+)\]\[[^\]]*\]", r"\1", text)  # [words][1]
    text = re.sub(r"^\s*(?:[-*_]\s*){3,}$", "", text, flags=re.M)  # ---- rules
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)  # ### headings
    text = re.sub(r"(\*{1,3})(\S(?:.*?\S)?)\1", r"\2", text)  # *italic*, **bold**, ***both***
    text = re.sub(r"(?<!\w)(_{1,3})(\S(?:.*?\S)?)\1(?!\w)", r"\2", text)  # _italic_, __bold__
    text = re.sub(r"^\s*[-*]\s+", "• ", text, flags=re.M)  # list items
    text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!])", r"\1", text)  # markdown escapes: \[ → [
    text = re.sub(r"[ \t]+$", "", text, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def description_of(work: dict) -> str | None:
    # Open Library stores it either as a string or as {"type": "/type/text", "value": "..."}.
    value = work.get("description")
    if isinstance(value, dict):
        value = value.get("value")
    if not isinstance(value, str):
        return None
    return plain_text(value) or None


@router.get("/{work_id}")
def book_page(work_id: str, user: CurrentUser, session: Session = Depends(get_session)) -> BookPageOut:
    key = f"/works/{work_id}"
    book = session.exec(select(Book).where(Book.open_library_key == key)).first()
    if book is None:
        raise HTTPException(404, "We don't have that book yet")

    entry = session.exec(select(BookshelfEntry).where(BookshelfEntry.owner_id == user.id, BookshelfEntry.book_id == book.id)).first()
    authors = authors_by_book(session, [book.id]).get(book.id, [])
    review = own_review(session, book, user.id)

    # The page still works without a description, so an Open Library outage only hides it.
    try:
        work = cached_search(session, f"work:{key}", lambda: [work_details(key)])[0]
    except httpx.HTTPError:
        work = {}

    return BookPageOut(
        open_library_key=key,
        book_name=book.book_name,
        authors=authors,
        first_publish_year=book.first_publish_year,
        cover_url=cover_url(book.cover_id, "L") if book.cover_id else None,
        description=description_of(work),
        subjects=[s for s in work.get("subjects", []) if isinstance(s, str)][:SUBJECT_LIMIT],
        library_entry=to_items(session, [entry])[0] if entry else None,
        my_rating=review.rating if review else None,
        buy_links=buy_links(book.book_name, authors[0] if authors else None),
    )


def own_review(session: Session, book: Book, user_id) -> Review | None:
    return session.exec(select(Review).where(Review.book_id == book.id, Review.user_id == user_id)).first()


@router.put("/{work_id}/rating", status_code=204)
def rate(work_id: str, body: RatingRequest, user: CurrentUser, session: Session = Depends(get_session)) -> Response:
    """The reader's stars for a book, whether or not it is on their shelf. The recommender reads
    them as how much the reader enjoyed it (recommender/signals.py)."""
    book = session.exec(select(Book).where(Book.open_library_key == f"/works/{work_id}")).first()
    if book is None:
        raise HTTPException(404, "We don't have that book yet")

    def save() -> None:
        review = own_review(session, book, user.id)
        if body.rating is None:
            if review is not None:
                session.delete(review)
        elif review is not None:
            review.rating = body.rating
        else:
            session.add(Review(book_id=book.id, user_id=user.id, rating=body.rating))
        session.commit()

    try:
        save()
    except IntegrityError:
        # A simultaneous request rated it first; this one's stars replace those.
        session.rollback()
        save()
    return Response(status_code=204)
