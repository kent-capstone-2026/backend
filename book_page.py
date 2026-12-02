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
from books import book_cover, cached_search
from database import get_session
from library import LibraryItemOut, authors_by_book, to_items
from models import Book, BookshelfEntry, Review
from open_library import work_details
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
    # From Open Library's work record, else the blurb the book came with; null when neither.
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


# A reference link's target, on a line of its own: "[1]: https://…".
DEFINITION = r"[ \t]*\[[^\]]+\]:[ \t]*\S[^\n]*"


def tidy_markdown(text: str) -> str:
    """Open Library descriptions are markdown, which the app parses and renders. This keeps
    all of it and drops only what is noise on a book page: source footnotes, and catalog
    sections after a rule ("Contains", "Also contained in"), which list other works rather than
    describe the book. Reference links ("[words][2]") are left for the app to resolve."""
    text = text.replace("\r\n", "\n")
    catalog = re.search(r"^\s*(?:[-*_]\s*){3,}$\s*(?:\*\*)?\s*(?:contains|also contained in|see also)\b", text, flags=re.M | re.I)
    if catalog:
        # The targets of links above the cut are written below it.
        text = text[: catalog.start()] + "\n\n" + "\n".join(re.findall(rf"^{DEFINITION}$", text[catalog.start() :], flags=re.M))
    text = re.sub(r"\s*\(\s*\[source\](?:\[[^\]]*\]|\([^)]*\))\s*\)", "", text, flags=re.I)  # ([source][1]) or ([source](url)), and the space before it
    # A rule with nothing under it but link targets would be drawn as the last thing on the page.
    text = re.sub(rf"(?:(?:^|\n)[ \t]*(?:[-*_][ \t]*){{3,}}(?=\n|$))+(?=(?:\s*\n{DEFINITION})*\s*$)", "", text)
    text = re.sub(r"[ \t]+$", "", text, flags=re.M)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    # Link targets alone show nothing.
    return text if re.sub(rf"^{DEFINITION}$", "", text, flags=re.M).strip() else ""


def description_of(work: dict) -> str | None:
    # Open Library stores it either as a string or as {"type": "/type/text", "value": "..."}.
    value = work.get("description")
    if isinstance(value, dict):
        value = value.get("value")
    if not isinstance(value, str):
        return None
    return tidy_markdown(value) or None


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
    # A book Open Library doesn't list (a best seller with a key of our own) has no record to ask for.
    work = {}
    if key.startswith("/works/OL"):
        try:
            work = cached_search(session, f"work:{key}", lambda: [work_details(key)])[0]
        except httpx.HTTPError:
            pass

    return BookPageOut(
        open_library_key=key,
        book_name=book.book_name,
        authors=authors,
        first_publish_year=book.first_publish_year,
        cover_url=book_cover(book, "L"),
        description=description_of(work) or book.description,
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
