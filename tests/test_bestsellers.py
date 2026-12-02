from datetime import timedelta

import httpx
import pytest

import bestsellers
import nyt
import settings as settings_module
from models import BestsellerCache, Book, utcnow

KEY = "secret-nyt-key"

# Trimmed copies of what the Books API really returns.
FICTION = {
    "list_name_encoded": "combined-print-and-e-book-fiction",
    "display_name": "Combined Print & E-Book Fiction",
    "books": [
        {"rank": 2, "rank_last_week": 1, "weeks_on_list": 40, "title": "FOURTH WING", "author": "Rebecca Yarros", "book_image": "https://img/4w.jpg", "primary_isbn13": "9781649374042", "publisher": "Red Tower", "description": "Violet joins the riders."},
        {"rank": 1, "rank_last_week": 0, "weeks_on_list": 1, "title": "DON'T LET HIM IN", "author": "Lisa Jewell", "book_image": "", "primary_isbn13": "9781668033333", "publisher": "Atria", "description": ""},
    ],
}
NONFICTION = {"list_name_encoded": "combined-print-and-e-book-nonfiction", "display_name": "Combined Print & E-Book Nonfiction", "books": [{"rank": 1, "title": "THE WAGER", "author": "David Grann"}]}
OBSCURE = {"list_name_encoded": "series-books", "display_name": "Children’s Series", "books": [{"rank": 1, "title": "WINGS OF FIRE", "author": "Tui T. Sutherland"}]}
EMPTY = {"list_name_encoded": "audio-fiction", "display_name": "Audio Fiction", "books": []}
OVERVIEW = {"published_date": "2026-11-29", "lists": [OBSCURE, NONFICTION, EMPTY, FICTION]}

FOURTH_WING_DOC = {"key": "/works/OL1W", "title": "Fourth Wing", "author_key": ["OL9A"], "author_name": ["Rebecca Yarros"], "cover_i": 42}


class FakeNyt:
    def __init__(self):
        self.calls: list[str] = []
        self.error: Exception | None = None

    def overview(self):
        self.calls.append("overview")
        if self.error:
            raise self.error
        return OVERVIEW

    def current_list(self, slug):
        self.calls.append(slug)
        if self.error:
            raise self.error
        if slug == FICTION["list_name_encoded"]:
            return FICTION
        raise httpx.HTTPStatusError("not found", request=httpx.Request("GET", f"https://api/{slug}?api-key={KEY}"), response=httpx.Response(404))


@pytest.fixture(autouse=True)
def api(monkeypatch):
    fake = FakeNyt()
    monkeypatch.setattr(nyt, "overview", fake.overview)
    monkeypatch.setattr(nyt, "current_list", fake.current_list)
    monkeypatch.setattr(settings_module.settings, "nyt_api_key", KEY)
    return fake


class FakeOpenLibrary:
    def __init__(self):
        self.by_isbn: dict[str, list[dict]] = {}
        self.by_title: dict[str, list[dict]] = {}
        self.calls: list[tuple] = []

    def isbn(self, isbn):
        self.calls.append(("isbn", isbn))
        return self.by_isbn.get(isbn, [])

    def candidates(self, title, author=None, limit=5):
        self.calls.append(("title", title, author))
        return self.by_title.get(title, [])


@pytest.fixture
def lookup(monkeypatch):
    fake = FakeOpenLibrary()
    monkeypatch.setattr(bestsellers, "search_isbn", fake.isbn)
    monkeypatch.setattr(bestsellers, "search_candidates", fake.candidates)
    return fake


# --- Lists --------------------------------------------------------------------------------


def test_the_lists_come_back_cleaned_up(client):
    page = client.get("/bestsellers").json()

    assert page["published_date"] == "2026-11-29"
    assert page["attribution"] == "Data provided by The New York Times"
    fiction = page["lists"][0]
    assert fiction["slug"] == "combined-print-and-e-book-fiction"
    assert fiction["name"] == "Fiction"
    # Sorted by rank, title-cased, and empty values made null.
    first, second = fiction["books"]
    assert (first["rank"], first["title"], first["cover_url"], first["description"], first["rank_last_week"]) == (1, "Don't Let Him In", None, None, None)
    assert (second["rank"], second["title"], second["weeks_on_list"], second["isbn13"]) == (2, "Fourth Wing", 40, "9781649374042")


def test_featured_lists_come_first_and_empty_ones_are_dropped(client):
    names = [l["name"] for l in client.get("/bestsellers").json()["lists"]]
    assert names == ["Fiction", "Nonfiction", "Children’s Series"]


def test_titles_are_title_cased_sensibly():
    assert bestsellers.title_case("THE HOUSE OF THE SPIRITS") == "The House of the Spirits"
    assert bestsellers.title_case("DON'T LET HIM IN") == "Don't Let Him In"
    assert bestsellers.title_case("A COURT OF THORNS AND ROSES") == "A Court of Thorns and Roses"


# The API allows about 500 calls a day; one per user per visit would run out in a demo.
def test_the_api_is_called_once_for_many_visits(client, api):
    for _ in range(5):
        assert client.get("/bestsellers").status_code == 200
    assert api.calls == ["overview"]


def test_a_stale_answer_is_refreshed(client, api, session):
    client.get("/bestsellers")
    row = session.get(BestsellerCache, "overview")
    row.fetched_at = utcnow() - timedelta(hours=bestsellers.CACHE_HOURS + 1)
    session.commit()

    client.get("/bestsellers")
    assert api.calls == ["overview", "overview"]


def test_an_outage_serves_the_last_answer(client, api, session):
    client.get("/bestsellers")
    row = session.get(BestsellerCache, "overview")
    row.fetched_at = utcnow() - timedelta(days=3)
    session.commit()
    api.error = httpx.ConnectError("down")

    response = client.get("/bestsellers")
    assert response.status_code == 200
    assert response.json()["lists"][0]["name"] == "Fiction"


def test_an_outage_with_nothing_cached_is_reported(client, api):
    api.error = httpx.ConnectError("down")
    assert client.get("/bestsellers").status_code == 502


# The API key rides in the request URL, and httpx puts the URL in its error messages.
def test_errors_never_reveal_the_api_key(client, api):
    api.error = httpx.HTTPStatusError(f"boom https://api?api-key={KEY}", request=httpx.Request("GET", f"https://api?api-key={KEY}"), response=httpx.Response(500))
    response = client.get("/bestsellers")
    assert response.status_code == 502
    assert KEY not in response.text
    assert KEY not in client.get("/bestsellers/no-such-list").text


def test_without_a_key_best_sellers_are_off(client, api, monkeypatch):
    monkeypatch.setattr(settings_module.settings, "nyt_api_key", "")
    response = client.get("/bestsellers")
    assert response.status_code == 503
    assert api.calls == []


def test_one_whole_list(client, api):
    page = client.get("/bestsellers/combined-print-and-e-book-fiction").json()
    assert page["name"] == "Fiction" and len(page["books"]) == 2
    client.get("/bestsellers/combined-print-and-e-book-fiction")
    assert api.calls == ["combined-print-and-e-book-fiction"]


def test_an_unknown_list_is_not_found(client):
    assert client.get("/bestsellers/no-such-list").status_code == 404
    assert client.get("/bestsellers/BAD SLUG!").status_code == 404


def test_best_sellers_need_a_signed_in_user(anon_client):
    assert anon_client.get("/bestsellers").status_code == 401


# --- Opening a best seller --------------------------------------------------------------------


def test_a_best_seller_opens_by_isbn(client, lookup, session):
    lookup.by_isbn["9781649374042"] = [FOURTH_WING_DOC]

    response = client.post("/bestsellers/open", json={"isbn13": "9781649374042", "title": "Fourth Wing", "author": "Rebecca Yarros"})

    assert response.json() == {"open_library_key": "/works/OL1W"}
    assert session.exec(Book.__table__.select()).first() is not None
    assert lookup.calls == [("isbn", "9781649374042")]


def test_without_an_isbn_match_it_falls_back_to_title_and_author(client, lookup):
    lookup.by_title["Fourth Wing"] = [FOURTH_WING_DOC]

    response = client.post("/bestsellers/open", json={"isbn13": "9780000000000", "title": "FOURTH WING", "author": "Rebecca Yarros"})

    assert response.json()["open_library_key"] == "/works/OL1W"
    assert lookup.calls == [("isbn", "9780000000000"), ("title", "Fourth Wing", "Rebecca Yarros")]


def test_opening_the_same_best_seller_again_uses_the_cache(client, lookup):
    lookup.by_isbn["9781649374042"] = [FOURTH_WING_DOC]
    body = {"isbn13": "9781649374042", "title": "Fourth Wing", "author": "Rebecca Yarros"}
    client.post("/bestsellers/open", json=body)
    client.post("/bestsellers/open", json=body)
    assert len(lookup.calls) == 1


def test_a_book_open_library_lacks_is_not_found(client, lookup):
    response = client.post("/bestsellers/open", json={"isbn13": "9780000000000", "title": "Unknown", "author": "Nobody"})
    assert response.status_code == 404
