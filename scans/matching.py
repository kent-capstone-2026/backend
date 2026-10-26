"""Turns what the model read into Open Library works.

Each book gets up to three searches (ISBN, title+author, title, then free text as a last
resort), the results are scored against the extracted title and authors with fuzzy string
similarity, and the best candidate decides the match state. All candidates are kept so the
reviewer can pick a different one. Searches go through the shared SearchCache."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from rapidfuzz import fuzz, utils
from sqlmodel import Session

import open_library
from books import cached_search
from models import MatchState
from scans.schema import ShelfBook

log = logging.getLogger(__name__)

MATCHED_AT = 80
REVIEW_AT = 55
CANDIDATES = 5
RETRY_AFTER_SECONDS = 1.0

# Module attributes so tests can replace the network calls.
search_candidates = open_library.search_candidates
search_text = open_library.search_text
search_isbn = open_library.search_isbn


def norm(text: str) -> str:
    return utils.default_process(text or "")


def title_similarity(read: str, candidate: str) -> float:
    """0-100. token_set_ratio forgives a subtitle the spine left out, but on its own it also
    calls "Dune" a perfect match for "Dune Messiah"; token_sort_ratio pulls those apart."""
    a, b = norm(read), norm(candidate)
    return 0.6 * fuzz.token_set_ratio(a, b) + 0.4 * fuzz.token_sort_ratio(a, b)


def score_doc(book: ShelfBook, doc: dict) -> int:
    """0-100: how well an Open Library doc fits what was read off the shelf."""
    title = title_similarity(book.title, doc.get("title", ""))
    names = doc.get("author_name") or []
    if book.authors and names:
        author = max(fuzz.token_set_ratio(norm(a), norm(n)) for a in book.authors for n in names)
        return round(0.7 * title + 0.3 * author)
    # Nothing to check the author against: a perfect title alone is still a little uncertain.
    return round(title * 0.9)


@dataclass
class Match:
    candidates: list[dict]
    selected_key: str | None
    score: int | None
    state: str


def _lookup(session: Session | None, key: str, fetch: Callable[[], list[dict]]) -> list[dict]:
    """One search, surviving an Open Library hiccup: a failed request is retried once and
    then counts as "no results", so one bad response cannot fail a whole scan. Failures are
    never cached, so the next scan (or a re-search from the review screen) asks again."""

    def fetch_with_retry() -> list[dict]:
        try:
            return fetch()
        except httpx.HTTPError:
            time.sleep(RETRY_AFTER_SECONDS)
            return fetch()

    try:
        return cached_search(session, key, fetch_with_retry) if session is not None else fetch_with_retry()
    except httpx.HTTPError as e:
        log.warning("Open Library search %s failed twice (%s); continuing without it", key, e)
        return []


def find_candidates(book: ShelfBook, session: Session | None = None) -> list[dict]:
    author = book.authors[0] if book.authors else None
    searches: list[tuple[str, Callable[[], list[dict]]]] = []
    if book.isbn:
        searches.append((f"scan:isbn={book.isbn}", lambda: search_isbn(book.isbn)))
    if author:
        searches.append((f"scan:t={norm(book.title)}|a={norm(author)}", lambda: search_candidates(book.title, author, CANDIDATES)))
    searches.append((f"scan:t={norm(book.title)}", lambda: search_candidates(book.title, None, CANDIDATES)))
    if author:
        searches.append((f"scan:q={norm(book.title + ' ' + author)}", lambda: search_text(f"{book.title} {author}", CANDIDATES)))

    found: dict[str, dict] = {}
    for key, fetch in searches:
        for doc in _lookup(session, key, fetch):
            if doc.get("key") and doc["key"] not in found:
                found[doc["key"]] = doc
        # Enough to choose from; later, broader searches only add noise.
        if len(found) >= CANDIDATES:
            break
    return list(found.values())


def match(book: ShelfBook, session: Session | None = None) -> Match:
    if book.source == "hidden" and not book.authors:
        # "Unknown book, page edges only": there is nothing to search for, and a search would
        # only return something irrelevant that happens to be called "Unknown".
        return Match([], None, None, MatchState.NOT_FOUND.value)
    scored = []
    for doc in find_candidates(book, session):
        scored.append({**doc, "score": score_doc(book, doc)})
    scored.sort(key=lambda d: d["score"], reverse=True)
    scored = scored[:CANDIDATES]
    if not scored:
        return Match([], None, None, MatchState.NOT_FOUND.value)
    best = scored[0]
    if best["score"] >= MATCHED_AT and not needs_a_look(book):
        return Match(scored, best["key"], best["score"], MatchState.MATCHED.value)
    if best["score"] >= REVIEW_AT:
        return Match(scored, best["key"], best["score"], MatchState.NEEDS_REVIEW.value)
    return Match(scored, None, best["score"], MatchState.NOT_FOUND.value)


def needs_a_look(book: ShelfBook) -> bool:
    """A perfect title score is not enough on its own: "Norma" with no author read off the
    spine matches an 1831 opera libretto perfectly. Without an author to check, or when the
    model itself was unsure, the best we claim is "needs review"."""
    return not book.authors or book.confidence == "low" or book.source == "hidden"
