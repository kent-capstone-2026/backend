"""The New York Times Books API (developer.nytimes.com/docs/books-product/1/overview).

Only bestsellers.py calls this, and only through its cache. The key goes in the query string,
as the API requires, so these URLs must never be logged.
"""

import httpx

from settings import settings

BASE_URL = "https://api.nytimes.com/svc/books/v3"


def _get(path: str) -> dict:
    response = httpx.get(f"{BASE_URL}{path}", params={"api-key": settings.nyt_api_key}, timeout=10)
    response.raise_for_status()
    return response.json()["results"]


def overview() -> dict:
    """This week's top books on every list: {published_date, lists: [{list_name_encoded, ...}]}."""
    return _get("/lists/overview.json")


def current_list(slug: str) -> dict:
    """One whole list as published this week: {list_name_encoded, display_name, books, ...}."""
    return _get(f"/lists/current/{slug}.json")
