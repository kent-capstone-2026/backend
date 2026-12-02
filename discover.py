"""The home screen's discover feed: the books selling best right now, from Apple Books' charts.

    GET /discover                    the feed: new releases, the top ten, a shelf per genre
    GET /discover/{slug}             one whole chart
    GET /discover/books/{id}/work    the Open Library work for a chart book, so it can open

A chart is what people are buying today, so it is both new and popular; books out for more
than RECENT_DAYS are left off, or the lists fill with The Hunger Games and Dune whenever they
go on sale. Charts are kept in BookListCache and refetched every few hours; when Apple is
down the last chart is served.

Apple's books have no Open Library key, so a book is matched to its work when someone opens
it. A book Open Library doesn't list yet (common in its release week) still gets a book page:
it is imported from what Apple told us, under a key of our own, and handed over to its Open
Library work once that exists.
"""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from rapidfuzz import fuzz
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

import apple_books
import open_library
from auth.deps import CurrentUser
from auth.tokens import as_utc
from books import _new_author, insert_book
from database import get_session
from models import Author, Book, BookAuthor, BookListCache, utcnow
from scans.matching import norm, title_similarity

log = logging.getLogger(__name__)

router = APIRouter(prefix="/discover", tags=["discover"])

ATTRIBUTION = "Charts from Apple Books"

# slug, name, Apple's genre id (None for the chart of every book).
LISTS = [
    ("top", "Best sellers", None),
    ("fiction", "Fiction", 9031),
    ("thrillers", "Thrillers", 9032),
    ("fantasy", "Sci-fi & fantasy", 9020),
    ("romance", "Romance", 9003),
    ("biography", "Biography & memoir", 9008),
    ("history", "History", 9015),
    ("self-improvement", "Self-improvement", 9025),
    ("business", "Business & money", 9009),
]
BY_SLUG = {slug: (name, genre_id) for slug, name, genre_id in LISTS}

MAX_AGE = timedelta(hours=3)
# After a failed fetch the chart we have is served this long before Apple is asked again.
RETRY_AFTER = timedelta(minutes=15)
CHART_SIZE = 100
LIST_SIZE = 50
# A book counts as current for a year after it comes out, and as new for two weeks.
RECENT_DAYS = 365
NEW_DAYS = 14
# The feed: how many books each part shows.
TOP_SIZE = 10
NEW_SIZE = 6
SHELF_SIZE = 8
# A genre with fewer current books than this has no shelf.
SHELF_MIN = 4
# Long enough to be the description on a book page; the home screen shows its first lines.
SUMMARY_LENGTH = 1500

# Numbered volumes and light novels crowd the fantasy chart with forty-word titles.
SERIAL = re.compile(r"light novel|\bvol(?:ume)?\.? ?\d", re.IGNORECASE)

# A book Open Library didn't have is looked for again this often, and sooner after an outage.
RECHECK_AFTER = timedelta(days=1)

# How sure a match to an Open Library work has to be (0-100; see scans/matching.py).
TITLE_MATCH = 85
AUTHOR_MATCH = 75

# Module attributes so tests can replace the network calls.
chart = apple_books.chart
search_candidates = open_library.search_candidates


class ChartBook(BaseModel):
    # Apple's id for the book; opens it through /discover/books/{id}/work.
    id: str
    # Its place among the current books on its chart, 1 first.
    rank: int
    title: str
    author: str
    cover_url: str | None
    summary: str | None
    # "2026-12-01"
    release_date: str | None
    # Out within the last two weeks.
    new: bool
    # Apple's own, narrower genre: "Historical Mysteries".
    genre: str | None


class Shelf(BaseModel):
    slug: str
    name: str
    books: list[ChartBook]


class DiscoverOut(BaseModel):
    # This week's and last week's releases that are already selling, best first.
    new_releases: list[ChartBook]
    top: list[ChartBook]
    genres: list[Shelf]
    attribution: str = ATTRIBUTION


class ListOut(Shelf):
    attribution: str = ATTRIBUTION


class WorkOut(BaseModel):
    # "/works/OL…W", or "/works/AB…" for a book Open Library doesn't list yet.
    open_library_key: str


# --- Reading Apple's feed ---------------------------------------------------------------------


def clean_title(title: str) -> str:
    """Apple adds notes to titles: "Pachinko (National Book Award Finalist)"."""
    cleaned = title.strip()
    while True:
        shorter = re.sub(r"\s*\([^()]*\)\s*$", "", cleaned)
        if shorter == cleaned or not shorter:
            return cleaned
        cleaned = shorter


def clean_summary(text: str) -> str | None:
    text = " ".join(re.sub(r"<[^>]+>", " ", text or "").split())
    if len(text) > SUMMARY_LENGTH:
        text = text[:SUMMARY_LENGTH].rsplit(" ", 1)[0].rstrip(",;:.") + "…"
    return text or None


def cover(entry: dict) -> str | None:
    """The largest cover on offer is 170px tall; the same address serves any size."""
    images = entry.get("im:image") or []
    url = images[-1].get("label") if images else None
    return re.sub(r"/[^/]+$", "/400x600bb.jpg", url) if url else None


def label(entry: dict, field: str) -> str:
    return ((entry.get(field) or {}).get("label") or "").strip()


def stored_book(entry: dict) -> dict | None:
    """What we keep of a feed entry, or None for one without the fields we need."""
    book_id = ((entry.get("id") or {}).get("attributes") or {}).get("im:id")
    title = clean_title(label(entry, "im:name"))
    if not book_id or not title or SERIAL.search(label(entry, "im:name")):
        return None
    return {
        "id": str(book_id),
        "title": title,
        "author": label(entry, "im:artist"),
        "cover_url": cover(entry),
        "summary": clean_summary(label(entry, "summary")),
        "release_date": label(entry, "im:releaseDate")[:10] or None,
        "genre": ((entry.get("category") or {}).get("attributes") or {}).get("label"),
    }


def fetch(slug: str) -> list[dict]:
    """A chart from Apple, or nothing if it can't be had: never an error, so one bad chart
    doesn't take the others down with it."""
    try:
        return [book for book in map(stored_book, chart(BY_SLUG[slug][1], CHART_SIZE)) if book]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
        log.warning("Apple Books chart %s failed: %r", slug, e)
        return []


# --- The cache --------------------------------------------------------------------------------


def charts(session: Session, slugs: list[str]) -> dict[str, list[dict]]:
    """Every book kept for each chart (old books included), refetching the stale charts
    together. A chart we have never managed to fetch is left out."""
    rows = {row.key: row for row in session.exec(select(BookListCache).where(BookListCache.key.in_(slugs))).all()}
    now = utcnow()
    # A row without "books" is one an earlier version of this module left under the same slug.
    kept = {slug: row.payload["books"] for slug, row in rows.items() if row.payload.get("books")}
    stale = [slug for slug in slugs if slug not in rows or "books" not in rows[slug].payload or now - as_utc(rows[slug].fetched_at) >= MAX_AGE]
    if not stale:
        return kept

    with ThreadPoolExecutor(max_workers=5) as pool:
        fetched = dict(zip(stale, pool.map(fetch, stale)))
    for slug, books in fetched.items():
        row = rows.get(slug)
        if books:
            kept[slug] = books
            if row:
                row.payload, row.fetched_at = {"books": books}, now
            else:
                session.add(BookListCache(key=slug, payload={"books": books}, fetched_at=now))
        elif row and row.payload.get("books"):
            row.fetched_at = now - MAX_AGE + RETRY_AFTER
        elif row:
            row.payload, row.fetched_at = {"books": []}, now - MAX_AGE + RETRY_AFTER
        else:
            # Nothing to serve, but remember the attempt so the next visit doesn't repeat it.
            session.add(BookListCache(key=slug, payload={"books": []}, fetched_at=now - MAX_AGE + RETRY_AFTER))
    try:
        session.commit()
    except IntegrityError:
        # A simultaneous request stored the same chart first.
        session.rollback()
    return kept


def current(books: list[dict], today: date) -> list[ChartBook]:
    """The chart without its old books, ranked again from 1."""
    earliest = (today - timedelta(days=RECENT_DAYS)).isoformat()
    new_from = (today - timedelta(days=NEW_DAYS)).isoformat()
    out = []
    for book in books:
        released = book.get("release_date")
        if not released or released < earliest:
            continue
        out.append(ChartBook(**book, rank=len(out) + 1, new=new_from <= released <= today.isoformat()))
    return out


# --- Routes -----------------------------------------------------------------------------------


@router.get("")
def discover(user: CurrentUser, session: Session = Depends(get_session)) -> DiscoverOut:
    today = utcnow().date()
    kept = charts(session, [slug for slug, _, _ in LISTS])
    if "top" not in kept:
        raise HTTPException(502, "The charts aren't answering right now")
    top = current(kept["top"], today)
    genres = [Shelf(slug=slug, name=name, books=current(kept[slug], today)[:SHELF_SIZE]) for slug, name, _ in LISTS[1:] if slug in kept]
    return DiscoverOut(
        new_releases=[book for book in top if book.new and book.summary][:NEW_SIZE],
        top=top[:TOP_SIZE],
        genres=[shelf for shelf in genres if len(shelf.books) >= SHELF_MIN],
    )


@router.get("/books/{book_id}/work")
def chart_book_work(book_id: str, user: CurrentUser, session: Session = Depends(get_session)) -> WorkOut:
    """The book page key for a chart book, importing the book on the way, so every book on a
    chart can be opened and shelved. Only books on a chart we hold can be asked for."""
    key = f"work:{book_id}"
    known = session.get(BookListCache, key)
    # Rows written before books could be imported without a match are all matches.
    if known and (known.payload.get("matched", True) or utcnow() - as_utc(known.fetched_at) < RECHECK_AFTER):
        return WorkOut(open_library_key=known.payload["open_library_key"])

    rows = session.exec(select(BookListCache).where(BookListCache.key.in_(list(BY_SLUG)))).all()
    chart_book = next((b for row in rows for b in row.payload.get("books", []) if b["id"] == book_id), None)
    if chart_book is None:
        if known:
            return WorkOut(open_library_key=known.payload["open_library_key"])
        raise HTTPException(404, "That book isn't on the charts")

    checked_at = utcnow()
    try:
        doc = match(chart_book["title"], chart_book["author"])
    except httpx.HTTPError:
        # Open Library is down: the book still opens, and is looked for again soon.
        doc, checked_at = None, utcnow() - RECHECK_AFTER + RETRY_AFTER

    ours = session.exec(select(Book).where(Book.open_library_key == own_key(book_id))).first()
    if doc is None:
        book = ours or import_chart_book(session, chart_book)
    elif ours is None or session.exec(select(Book).where(Book.open_library_key == doc["key"])).first():
        book = insert_book(session, doc)
    else:
        # Open Library has caught up: our copy becomes its work, keeping the shelves it is on.
        ours.open_library_key, ours.cover_id = doc["key"], doc.get("cover_i")
        ours.first_publish_year = doc.get("first_publish_year") or ours.first_publish_year
        book = ours
    work = book.open_library_key
    session.merge(BookListCache(key=key, payload={"open_library_key": work, "matched": doc is not None}, fetched_at=checked_at))
    try:
        session.commit()
    except IntegrityError:
        # A simultaneous request imported the same book first.
        session.rollback()
        stored = session.get(BookListCache, key)
        if stored is None:
            raise HTTPException(503, "Try that again in a moment")
        work = stored.payload["open_library_key"]
    return WorkOut(open_library_key=work)


def own_key(book_id: str) -> str:
    """The key of a chart book imported without an Open Library work: AB for Apple Books."""
    return f"/works/AB{book_id}"


def import_chart_book(session: Session, chart_book: dict) -> Book:
    """A Book made from what Apple's chart says, for one Open Library doesn't list. Its authors
    are the ones we already have by that name, else new ones with no Open Library key."""
    released = chart_book.get("release_date") or ""
    book = Book(
        book_name=chart_book["title"],
        first_publish_year=int(released[:4]) if released[:4].isdigit() else None,
        open_library_key=own_key(chart_book["id"]),
        cover_url=chart_book.get("cover_url"),
        description=chart_book.get("summary"),
    )
    session.add(book)
    session.flush()
    for name in dict.fromkeys(author_names(chart_book.get("author") or "")):
        wanted = _new_author("", name)
        author = session.exec(
            select(Author).where(Author.first_name == wanted.first_name, col(Author.last_name) == wanted.last_name).order_by(col(Author.id))
        ).first()
        if author is None:
            author = Author(first_name=wanted.first_name, last_name=wanted.last_name)
            session.add(author)
            session.flush()
        session.add(BookAuthor(book_id=book.id, author_id=author.id))
    return book


@router.get("/{slug}")
def discover_list(
    slug: str,
    user: CurrentUser,
    limit: int = Query(default=LIST_SIZE, ge=1, le=LIST_SIZE),
    session: Session = Depends(get_session),
) -> ListOut:
    if slug not in BY_SLUG:
        raise HTTPException(404, "No such list")
    kept = charts(session, [slug])
    if slug not in kept:
        raise HTTPException(502, "The charts aren't answering right now")
    return ListOut(slug=slug, name=BY_SLUG[slug][0], books=current(kept[slug], utcnow().date())[:limit])


# --- Matching a chart book to Open Library ----------------------------------------------------


def author_names(author: str) -> list[str]:
    """ "James Patterson & Nancy Allen" is two people."""
    return [name.strip() for name in re.split(r"\s*(?:&|,| and )\s*", author) if name.strip()]


def match(title: str, author: str) -> dict | None:
    """The Open Library work that is this book, or None. Open Library lists summaries and
    study guides under a best seller's title, so the title and an author both have to agree."""
    authors = author_names(author)
    # "Red, White & Royal Blue: The Private Correspondence" is found by its whole title or not
    # at all; a plain subtitle ("Real Wealth: Make Money Work for You") is rarely on the work.
    main = title.split(":")[0].strip() or title
    best, best_score = None, 0.0
    for query in dict.fromkeys([title, main]):
        for doc in search_candidates(query, authors[0] if authors else None):
            if not doc.get("key") or not doc.get("title"):
                continue
            names = doc.get("author_name") or []
            titled = max(title_similarity(title, doc["title"]), title_similarity(main, doc["title"]) if query == main else 0)
            written = max((fuzz.token_set_ratio(norm(a), norm(n)) for a in authors for n in names), default=0)
            if titled >= TITLE_MATCH and written >= AUTHOR_MATCH and titled + written > best_score:
                best, best_score = doc, titled + written
        if best:
            return best
    return None
