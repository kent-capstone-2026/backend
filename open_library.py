import httpx

SEARCH_URL = "https://openlibrary.org/search.json"
FIELDS = "key,title,author_key,author_name,cover_i,first_publish_year,number_of_pages_median"
RESULT_LIMIT = 10
# Open Library allows 3 requests/second instead of 1 if this includes a contact email.
USER_AGENT = "BookshelfCapstone/0.1"


def search_books(title: str) -> list[dict]:
    response = httpx.get(
        SEARCH_URL,
        params={"title": title, "fields": FIELDS, "limit": RESULT_LIMIT},
        headers={"User-Agent": USER_AGENT},
        timeout=10,
    )
    response.raise_for_status()
    return response.json()["docs"]


def cover_url(cover_id: int, size: str = "M") -> str:
    return f"https://covers.openlibrary.org/b/id/{cover_id}-{size}.jpg"
