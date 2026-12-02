import httpx

from settings import settings

SEARCH_URL = "https://openlibrary.org/search.json"
FIELDS = "key,title,author_key,author_name,cover_i,first_publish_year,isbn"
RESULT_LIMIT = 10
# Open Library allows 3 requests/second instead of 1 if this includes a contact.
USER_AGENT = "BookshelfCapstone/0.1" + (f" ({settings.open_library_contact})" if settings.open_library_contact else "")


def _search(params: dict) -> list[dict]:
    response = httpx.get(
        SEARCH_URL,
        params={"fields": FIELDS, "limit": RESULT_LIMIT, **params},
        headers={"User-Agent": USER_AGENT},
        timeout=15,
    )
    response.raise_for_status()
    return response.json()["docs"]


def search_books(title: str) -> list[dict]:
    return _search({"q": title})


def search_candidates(title: str, author: str | None = None, limit: int = 5) -> list[dict]:
    """Matches for a book read off a shelf: by title and author when we have both."""
    params = {"title": title, "limit": limit}
    if author:
        params["author"] = author
    return _search(params)


def search_text(query: str, limit: int = 5) -> list[dict]:
    """Free-text search, the fallback when the title/author fields find nothing."""
    return _search({"q": query, "limit": limit})


def search_isbn(isbn: str) -> list[dict]:
    """Exact lookup by ISBN-10/13; the same doc shape as a search, so covers come along."""
    return _search({"isbn": isbn, "limit": 3})


def work_details(open_library_key: str) -> dict:
    """A work's own record ("/works/OL…W"): description and subjects, which searches lack."""
    response = httpx.get(f"https://openlibrary.org{open_library_key}.json", headers={"User-Agent": USER_AGENT}, timeout=5)
    response.raise_for_status()
    return response.json()


def trending(period: str = "weekly", limit: int = 30) -> list[dict]:
    """What readers are picking up on Open Library this period; the same doc shape as a search."""
    response = httpx.get(
        f"https://openlibrary.org/trending/{period}.json",
        params={"limit": limit},
        headers={"User-Agent": USER_AGENT},
        timeout=15,
    )
    response.raise_for_status()
    return response.json()["works"]


def most_read(subject: str, limit: int = 30) -> list[dict]:
    """The books in a subject that most readers have on their Open Library shelves, among works
    with an English edition (it drops most foreign-language entries, though a translated work
    keeps its original title)."""
    return _search({"q": f'subject:"{subject}" language:eng', "sort": "readinglog", "limit": limit})


def cover_url(cover_id: int, size: str = "M") -> str:
    return f"https://covers.openlibrary.org/b/id/{cover_id}-{size}.jpg"
