from datetime import timedelta

import httpx
import pytest
from sqlmodel import select

import discover
from models import Book, BookListCache, utcnow

# Trimmed copies of what Open Library really returns.
ATOMIC = {"key": "/works/OL17930368W", "title": "Atomic Habits", "author_name": ["James Clear"], "author_key": ["OL7422948A"], "cover_i": 12539702, "first_publish_year": 2016, "editions": {"numFound": 42}, "ia": ["x"]}
REAPING = {"key": "/works/OL1W", "title": "Sunrise on the Reaping", "author_name": ["Suzanne Collins"], "author_key": ["OL2A"]}
NO_KEY = {"title": "A doc without a key"}
GOT = {"key": "/works/OL2W", "title": "A Game of Thrones", "author_name": ["George R. R. Martin"], "author_key": ["OL3A"], "cover_i": 9269962}


class FakeOpenLibrary:
    def __init__(self):
        self.calls: list[tuple] = []
        self.error: Exception | None = None

    def trending(self, period="weekly", limit=30):
        self.calls.append(("trending", period))
        if self.error:
            raise self.error
        return [ATOMIC, NO_KEY, REAPING]

    def most_read(self, subject, limit=30):
        self.calls.append(("most_read", subject))
        if self.error:
            raise self.error
        return [GOT]


@pytest.fixture(autouse=True)
def ol(monkeypatch):
    fake = FakeOpenLibrary()
    monkeypatch.setattr(discover, "trending", fake.trending)
    monkeypatch.setattr(discover, "most_read", fake.most_read)
    return fake


def test_the_lists_on_offer_cost_no_lookups(client, ol):
    page = client.get("/discover").json()
    assert [l["slug"] for l in page["lists"]][:3] == ["trending", "fantasy", "romance"]
    assert page["attribution"] == "Book data from Open Library"
    assert ol.calls == []


def test_trending_books_come_ranked_and_cleaned_up(client, ol):
    page = client.get("/discover/trending").json()

    assert page["name"] == "Trending"
    first, second = page["books"]
    assert first == {
        "rank": 1,
        "open_library_key": "/works/OL17930368W",
        "title": "Atomic Habits",
        "authors": ["James Clear"],
        "first_publish_year": 2016,
        "cover_url": "https://covers.openlibrary.org/b/id/12539702-M.jpg",
    }
    # The doc without a key was dropped; one without a cover has none.
    assert (second["rank"], second["title"], second["cover_url"]) == (2, "Sunrise on the Reaping", None)
    assert ol.calls == [("trending", "weekly")]


def test_a_genre_is_its_most_read_books(client, ol):
    page = client.get("/discover/fantasy").json()
    assert [b["title"] for b in page["books"]] == ["A Game of Thrones"]
    assert ol.calls == [("most_read", "fantasy")]


# Tapping a book opens its book page, which needs the book imported.
def test_listed_books_open_on_their_book_page(client, session):
    client.get("/discover/trending")
    assert {b.open_library_key for b in session.exec(select(Book)).all()} == {"/works/OL17930368W", "/works/OL1W"}

    page = client.get("/books/works/OL17930368W")
    assert page.status_code == 200
    assert page.json()["authors"] == ["James Clear"]


def test_only_the_fields_we_use_are_kept(client, session):
    client.get("/discover/trending")
    stored = session.get(BookListCache, "trending").payload["docs"][0]
    assert set(stored) == set(discover.FIELDS)


def test_a_list_is_fetched_once_for_many_visits(client, ol):
    for _ in range(5):
        client.get("/discover/trending")
    assert ol.calls == [("trending", "weekly")]


def test_the_home_screen_can_ask_for_fewer_books(client):
    assert len(client.get("/discover/trending", params={"limit": 1}).json()["books"]) == 1
    assert client.get("/discover/trending", params={"limit": 0}).status_code == 422
    assert client.get("/discover/trending", params={"limit": 31}).status_code == 422


def test_trending_refreshes_sooner_than_a_genre(client, ol, session):
    client.get("/discover/trending")
    client.get("/discover/fantasy")
    for slug in ("trending", "fantasy"):
        session.get(BookListCache, slug).fetched_at = utcnow() - timedelta(hours=7)
    session.commit()

    client.get("/discover/trending")
    client.get("/discover/fantasy")
    assert ol.calls.count(("trending", "weekly")) == 2
    assert ol.calls.count(("most_read", "fantasy")) == 1


def test_an_outage_serves_the_last_answer(client, ol, session):
    client.get("/discover/trending")
    session.get(BookListCache, "trending").fetched_at = utcnow() - timedelta(days=3)
    session.commit()
    ol.error = httpx.ConnectError("down")

    response = client.get("/discover/trending")
    assert response.status_code == 200
    assert response.json()["books"][0]["title"] == "Atomic Habits"


def test_an_outage_with_nothing_kept_is_reported(client, ol):
    ol.error = httpx.ConnectError("down")
    assert client.get("/discover/trending").status_code == 502


def test_an_unknown_list_is_not_found(client, ol):
    assert client.get("/discover/no-such-list").status_code == 404
    assert ol.calls == []


def test_discover_needs_a_signed_in_user(anon_client):
    assert anon_client.get("/discover").status_code == 401
    assert anon_client.get("/discover/trending").status_code == 401
