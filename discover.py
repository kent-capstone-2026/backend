"""Book lists for the home screen, from Open Library: what's trending this week, and the books
most readers have shelved in a few genres.

    GET /discover          the lists on offer (no books; cheap)
    GET /discover/{slug}   one list's books, best first

Every book is imported when its list is fetched, so tapping one opens its book page straight
away. Answers are kept in BookListCache: Open Library is asked at most once per list every few
hours, and when it is down the last answer is served.
"""

from datetime import timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from auth.deps import CurrentUser
from auth.tokens import as_utc
from books import import_books
from database import get_session
from models import BookListCache, utcnow
from open_library import cover_url, most_read, trending

router = APIRouter(prefix="/discover", tags=["discover"])

ATTRIBUTION = "Book data from Open Library"
LIST_SIZE = 30

# slug, name, Open Library subject (None for trending). Genres were picked for clean results:
# broader subjects such as "mystery" or "history" are tagged on Harry Potter and the like.
LISTS = [
    ("trending", "Trending", None),
    ("fantasy", "Fantasy", "fantasy"),
    ("romance", "Romance", "romance"),
    ("thriller", "Thriller", "thriller"),
    ("historical-fiction", "Historical fiction", "historical fiction"),
    ("young-adult", "Young adult", "young adult fiction"),
    ("self-help", "Self-help", "self-help"),
    ("biography", "Biography", "biography"),
    ("poetry", "Poetry", "poetry"),
]
BY_SLUG = {slug: (name, subject) for slug, name, subject in LISTS}

# Trending moves daily; what readers have shelved in a genre barely moves at all.
TRENDING_MAX_AGE = timedelta(hours=6)
# The fields kept per book; trending answers also carry every edition, which we don't need.
FIELDS = ("key", "title", "author_name", "author_key", "cover_i", "first_publish_year")
GENRE_MAX_AGE = timedelta(hours=24)


class ListSummary(BaseModel):
    slug: str
    name: str


class DiscoverOut(BaseModel):
    lists: list[ListSummary]
    attribution: str = ATTRIBUTION


class DiscoverBookOut(BaseModel):
    rank: int
    # "/works/OL…W": opens its book page.
    open_library_key: str
    title: str
    authors: list[str]
    first_publish_year: int | None
    cover_url: str | None


class ListOut(BaseModel):
    slug: str
    name: str
    books: list[DiscoverBookOut]
    attribution: str = ATTRIBUTION


def fetch(slug: str) -> list[dict]:
    subject = BY_SLUG[slug][1]
    return trending("weekly", LIST_SIZE) if subject is None else most_read(subject, LIST_SIZE)


def cached_docs(session: Session, slug: str) -> list[dict]:
    max_age = TRENDING_MAX_AGE if slug == "trending" else GENRE_MAX_AGE
    row = session.get(BookListCache, slug)
    if row and utcnow() - as_utc(row.fetched_at) < max_age:
        return row.payload["docs"]
    try:
        docs = [{f: d[f] for f in FIELDS if f in d} for d in fetch(slug) if d.get("key") and d.get("title")]
    except httpx.HTTPError:
        if row:
            return row.payload["docs"]
        raise HTTPException(502, "Open Library isn't answering right now")
    import_books(session, docs)
    session.merge(BookListCache(key=slug, payload={"docs": docs}, fetched_at=utcnow()))
    try:
        session.commit()
    except IntegrityError:
        # A simultaneous request stored the same list first.
        session.rollback()
    return docs


def book_out(rank: int, doc: dict) -> DiscoverBookOut:
    return DiscoverBookOut(
        rank=rank,
        open_library_key=doc["key"],
        title=doc["title"],
        authors=doc.get("author_name") or [],
        first_publish_year=doc.get("first_publish_year"),
        cover_url=cover_url(doc["cover_i"]) if doc.get("cover_i") else None,
    )


@router.get("")
def discover(user: CurrentUser) -> DiscoverOut:
    return DiscoverOut(lists=[ListSummary(slug=slug, name=name) for slug, name, _ in LISTS])


@router.get("/{slug}")
def discover_list(
    slug: str,
    user: CurrentUser,
    limit: int = Query(default=LIST_SIZE, ge=1, le=LIST_SIZE),
    session: Session = Depends(get_session),
) -> ListOut:
    if slug not in BY_SLUG:
        raise HTTPException(404, "No such list")
    docs = cached_docs(session, slug)
    return ListOut(slug=slug, name=BY_SLUG[slug][0], books=[book_out(i + 1, d) for i, d in enumerate(docs[:limit])])
