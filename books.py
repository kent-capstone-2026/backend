from collections.abc import Callable
from datetime import timedelta

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, delete, select

from models import Author, Book, BookAuthor, SearchCache, utcnow
from open_library import cover_url, search_books

CACHE_LIFETIME = timedelta(days=7)


def normalize(query: str) -> str:
    return " ".join(query.lower().split())


def search(session: Session, query: str) -> list[dict]:
    """Return Open Library's matches for the query, asking it only if nobody has
    searched the same thing in the past week."""
    return cached_search(session, normalize(query), lambda: search_books(query))


def cached_search(session: Session, key: str, fetch: Callable[[], list[dict]]) -> list[dict]:
    """Open Library's answer for `key`, from the cache when it is fresh, else from `fetch()`.
    Keys are namespaced by the caller (plain titles here, "title|author" for scan matching)."""
    cached = session.exec(
        select(SearchCache).where(
            SearchCache.query == key,
            SearchCache.last_searched_at >= utcnow() - CACHE_LIFETIME,
        )
    ).first()
    if cached:
        cached.last_searched_at = utcnow()
        session.commit()
        return cached.results

    results = fetch()
    # Merge so an expired row for this search is refreshed instead of colliding.
    session.merge(SearchCache(query=key, results=results))
    try:
        session.commit()
    except IntegrityError:
        # A simultaneous request saved the same search first. Ours is identical.
        session.rollback()
    return results


def delete_expired_searches(session: Session) -> None:
    """Remove searches nobody has repeated within CACHE_LIFETIME.

    Expired searches are already ignored by search(), so this only frees space.
    Nothing calls it yet; once hosted, run it on a schedule (for example a
    Cloudflare cron trigger).
    """
    session.exec(
        delete(SearchCache).where(
            SearchCache.last_searched_at < utcnow() - CACHE_LIFETIME
        )
    )
    session.commit()


def save_book(session: Session, query: str, open_library_key: str) -> Book | None:
    """Save one of the books a search returned. Returns None if it wasn't one."""
    cached = session.get(SearchCache, normalize(query))
    if cached is None:
        return None
    doc = next((d for d in cached.results if d["key"] == open_library_key), None)
    if doc is None:
        return None

    try:
        return insert_book(session, doc)
    except IntegrityError:
        # A simultaneous request imported the same book or author first. Retrying
        # finds their rows instead of inserting ours.
        session.rollback()
        return insert_book(session, doc)


def book_cover(book: Book, size: str = "M") -> str | None:
    """A book's cover: Open Library's when it has one, else the one that came with the book."""
    return cover_url(book.cover_id, size) if book.cover_id else book.cover_url


def insert_book(session: Session, doc: dict) -> Book:
    book = session.exec(select(Book).where(Book.open_library_key == doc["key"])).first()
    if book:
        return book

    book = Book(
        book_name=doc["title"],
        first_publish_year=doc.get("first_publish_year"),
        cover_id=doc.get("cover_i"),
        open_library_key=doc["key"],
    )
    session.add(book)
    session.flush()
    for key, name in zip(doc.get("author_key", []), doc.get("author_name", [])):
        author = get_or_create_author(session, key, name)
        session.add(BookAuthor(book_id=book.id, author_id=author.id))
    session.commit()
    session.refresh(book)
    return book


def import_books(session: Session, docs: list[dict]) -> dict[str, Book]:
    """Import many Open Library docs in a handful of statements, where insert_book would
    spend several per book (each a network round trip to a hosted database). Returns the
    Book for every doc key, existing or new. Rows are flushed, not committed."""
    by_key: dict[str, dict] = {}
    for doc in docs:
        if doc.get("key") and doc["key"] not in by_key:
            by_key[doc["key"]] = doc
    if not by_key:
        return {}

    books = {b.open_library_key: b for b in session.exec(select(Book).where(Book.open_library_key.in_(list(by_key)))).all()}
    new_books = [
        Book(book_name=doc["title"], first_publish_year=doc.get("first_publish_year"), cover_id=doc.get("cover_i"), open_library_key=key)
        for key, doc in by_key.items()
        if key not in books
    ]
    if not new_books:
        return books
    session.add_all(new_books)
    session.flush()  # one multi-row INSERT ... RETURNING
    books.update({b.open_library_key: b for b in new_books})

    # Authors of the new books: fetch the ones we have, create the rest, link them all.
    wanted: dict[str, str] = {}
    for book in new_books:
        doc = by_key[book.open_library_key]
        for key, name in zip(doc.get("author_key", []), doc.get("author_name", [])):
            wanted.setdefault(key, name)
    authors: dict[str, Author] = {}
    if wanted:
        authors = {a.open_library_key: a for a in session.exec(select(Author).where(Author.open_library_key.in_(list(wanted)))).all()}
        new_authors = [_new_author(key, name) for key, name in wanted.items() if key not in authors]
        if new_authors:
            session.add_all(new_authors)
            session.flush()
            authors.update({a.open_library_key: a for a in new_authors})
    links = []
    for book in new_books:
        doc = by_key[book.open_library_key]
        # Open Library sometimes lists the same author twice on one work.
        for key in dict.fromkeys(doc.get("author_key", [])):
            if key in authors:
                links.append(BookAuthor(book_id=book.id, author_id=authors[key].id))
    if links:
        session.add_all(links)
        session.flush()
    return books


def _new_author(key: str, name: str) -> Author:
    first_name, _, last_name = name.rpartition(" ")
    if not first_name:
        first_name, last_name = last_name, None
    return Author(first_name=first_name, last_name=last_name, open_library_key=key)


def get_or_create_author(session: Session, key: str, name: str) -> Author:
    author = session.exec(select(Author).where(Author.open_library_key == key)).first()
    if author:
        return author

    author = _new_author(key, name)
    session.add(author)
    session.flush()
    return author
