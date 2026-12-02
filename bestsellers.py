"""New York Times best seller lists for the home page.

    GET  /bestsellers          this week's lists, top books on each
    GET  /bestsellers/{list}   one whole list
    POST /bestsellers/open     the Open Library work for a best seller, so it opens on its book page

Answers come from BestsellerCache, refreshed at most every CACHE_HOURS: the lists change weekly
and the API allows about 500 calls a day. When the API is down, the last answer is served.
"""

import re
from datetime import timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

import nyt
from auth.deps import CurrentUser
from auth.tokens import as_utc
from books import cached_search, insert_book, normalize
from database import get_session
from models import BestsellerCache, utcnow
from open_library import search_candidates, search_isbn
from settings import settings

router = APIRouter(prefix="/bestsellers", tags=["bestsellers"])

CACHE_HOURS = 6
ATTRIBUTION = "Data provided by The New York Times"

# Lists shown first, with the short names their chips use. Everything else follows in the
# API's order under its own display name.
FEATURED = {
    "combined-print-and-e-book-fiction": "Fiction",
    "combined-print-and-e-book-nonfiction": "Nonfiction",
    "hardcover-fiction": "Hardcover fiction",
    "hardcover-nonfiction": "Hardcover nonfiction",
    "trade-fiction-paperback": "Paperback fiction",
    "young-adult-hardcover": "Young adult",
    "advice-how-to-and-miscellaneous": "Advice & how-to",
    "graphic-books-and-manga": "Graphic & manga",
}

SLUG = re.compile(r"^[a-z0-9-]{1,80}$")
SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to", "with"}


class BestsellerOut(BaseModel):
    rank: int
    # The rank a week ago; null for a new entry.
    rank_last_week: int | None
    weeks_on_list: int
    title: str
    author: str
    description: str | None
    cover_url: str | None
    isbn13: str | None
    publisher: str | None


class ListOut(BaseModel):
    slug: str
    name: str
    books: list[BestsellerOut]


class BestsellersOut(BaseModel):
    published_date: str | None
    lists: list[ListOut]
    # The New York Times asks for this credit wherever its data is shown.
    attribution: str = ATTRIBUTION


class OpenIn(BaseModel):
    isbn13: str | None = None
    title: str
    author: str | None = None


class OpenOut(BaseModel):
    # "/works/OL…W"
    open_library_key: str


def title_case(text: str) -> str:
    """NYT titles come in capitals ("THE WOMEN"); show them as "The Women". Split on spaces
    only, so "DON'T" becomes "Don't", not "Don'T"."""
    words = text.lower().split()
    last = len(words) - 1
    # Small words stay lowercase, except as the first or last word ("Don't Let Him In").
    return " ".join(w if 0 < i < last and w in SMALL_WORDS else w[:1].upper() + w[1:] for i, w in enumerate(words))


def book_out(raw: dict) -> BestsellerOut:
    return BestsellerOut(
        rank=raw.get("rank") or 0,
        rank_last_week=raw.get("rank_last_week") or None,
        weeks_on_list=raw.get("weeks_on_list") or 0,
        title=title_case(raw.get("title") or ""),
        author=raw.get("author") or "",
        description=(raw.get("description") or "").strip() or None,
        cover_url=raw.get("book_image") or None,
        isbn13=raw.get("primary_isbn13") or None,
        publisher=raw.get("publisher") or None,
    )


def list_out(raw: dict) -> ListOut:
    slug = raw.get("list_name_encoded") or ""
    name = FEATURED.get(slug) or raw.get("display_name") or raw.get("list_name") or slug
    return ListOut(slug=slug, name=name, books=[book_out(b) for b in sorted(raw.get("books", []), key=lambda b: b.get("rank") or 99)])


def cached(session: Session, key: str, fetch) -> dict:
    """The API's answer for `key`: from the cache when under CACHE_HOURS old, else fetched and
    stored. If fetching fails, an older answer is better than none."""
    if not settings.nyt_api_key:
        raise HTTPException(503, "Best sellers aren't set up on this server (NYT_API_KEY)")
    row = session.get(BestsellerCache, key)
    if row and utcnow() - as_utc(row.fetched_at) < timedelta(hours=CACHE_HOURS):
        return row.payload
    try:
        payload = fetch()
    except httpx.HTTPStatusError as e:
        if row:
            return row.payload
        status = e.response.status_code
        raise HTTPException(404 if status == 404 else 502, "That list doesn't exist" if status == 404 else "The New York Times isn't answering right now")
    except httpx.HTTPError:
        # Never pass the error on: its message includes the request URL, which holds the key.
        if row:
            return row.payload
        raise HTTPException(502, "The New York Times isn't answering right now")
    session.merge(BestsellerCache(key=key, payload=payload, fetched_at=utcnow()))
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
    return payload


@router.get("")
def bestsellers(user: CurrentUser, session: Session = Depends(get_session)) -> BestsellersOut:
    results = cached(session, "overview", nyt.overview)
    lists = [list_out(raw) for raw in results.get("lists", [])]
    order = list(FEATURED)
    lists.sort(key=lambda l: order.index(l.slug) if l.slug in FEATURED else len(order))
    return BestsellersOut(published_date=results.get("published_date"), lists=[l for l in lists if l.books])


@router.get("/{slug}")
def bestseller_list(slug: str, user: CurrentUser, session: Session = Depends(get_session)) -> ListOut:
    if not SLUG.match(slug):
        raise HTTPException(404, "That list doesn't exist")
    return list_out(cached(session, f"list:{slug}", lambda: nyt.current_list(slug)))


@router.post("/open")
def open_bestseller(body: OpenIn, user: CurrentUser, session: Session = Depends(get_session)) -> OpenOut:
    """Find the best seller on Open Library, by ISBN first and then by title and author, and
    import it so its book page can show it. Searches go through the shared search cache."""
    docs: list[dict] = []
    isbn = "".join(ch for ch in (body.isbn13 or "") if ch.isdigit())
    try:
        if len(isbn) == 13:
            docs = cached_search(session, f"bestseller:isbn={isbn}", lambda: search_isbn(isbn))
        if not any(d.get("key") for d in docs):
            title = title_case(body.title)
            docs = cached_search(session, f"bestseller:title={normalize(title)}|author={normalize(body.author or '')}", lambda: search_candidates(title, body.author or None))
    except httpx.HTTPError:
        raise HTTPException(502, "Open Library isn't answering right now")
    doc = next((d for d in docs if d.get("key") and d.get("title")), None)
    if doc is None:
        raise HTTPException(404, "We couldn't find that book on Open Library yet")
    return OpenOut(open_library_key=insert_book(session, doc).open_library_key)
