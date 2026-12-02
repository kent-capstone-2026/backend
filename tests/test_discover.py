from datetime import timedelta

import httpx
import pytest
from sqlmodel import select

import discover
from models import Author, Book, BookListCache, utcnow

TODAY = utcnow().date()


def days_ago(days: int) -> str:
    return f"{(TODAY - timedelta(days=days)).isoformat()}T00:00:00-07:00"


def entry(book_id, title, author, released, summary="A story.", genre="Fiction & Literature"):
    """A trimmed copy of what Apple's feed really returns for one book."""
    return {
        "im:name": {"label": title},
        "im:artist": {"label": author},
        "im:image": [{"label": f"https://is1-ssl.mzstatic.com/image/thumb/{book_id}.jpg/0x55bb.png"}, {"label": f"https://is1-ssl.mzstatic.com/image/thumb/{book_id}.jpg/0x170bb.png"}],
        "summary": {"label": summary},
        "id": {"label": f"https://books.apple.com/us/book/id{book_id}", "attributes": {"im:id": str(book_id)}},
        "category": {"attributes": {"label": genre}},
        "im:releaseDate": {"label": released},
    }


BLEED = entry(1, "Bleed", "Robin Cook", days_ago(1), "A doctor finds <b>trouble</b>.\n\nAgain.", "Mysteries & Thrillers")
HUNGER_GAMES = entry(2, "The Hunger Games (Hunger Games, Book One)", "Suzanne Collins", "2009-09-01T00:00:00-07:00")
HOLLOW = entry(3, "The Hollow", "Michael Connelly", days_ago(40))
LIGHT_NOVEL = entry(4, "Backstabbed in a Backwater Dungeon: Volume 14 (Light Novel)", "Meikyou Shisui", days_ago(1))
PACHINKO = entry(5, "Pachinko (National Book Award Finalist)", "Min Jin Lee", days_ago(200))
NO_ID = {"im:name": {"label": "An entry without an id"}}
TRIAL = entry(6, "The Murder Trial", "James Patterson & Nancy Allen", days_ago(9), summary="")
TOP = [BLEED, HUNGER_GAMES, HOLLOW, LIGHT_NOVEL, PACHINKO, NO_ID, TRIAL]


def shelf(first_id):
    return [entry(first_id + i, f"Book {first_id + i}", "Some Author", days_ago(30 + i)) for i in range(5)]


class FakeApple:
    def __init__(self):
        self.calls: list[int | None] = []
        self.error: Exception | None = None
        # Genre id -> its chart. Thrillers has too few current books for a shelf.
        self.charts = {None: TOP, 9031: shelf(100), 9032: [BLEED, HUNGER_GAMES], 9020: shelf(200)}

    def chart(self, genre_id=None, limit=100):
        self.calls.append(genre_id)
        if self.error:
            raise self.error
        return self.charts.get(genre_id, [])


class FakeOpenLibrary:
    def __init__(self):
        self.calls: list[tuple] = []
        self.docs: list[dict] = []
        self.error: Exception | None = None

    def candidates(self, title, author=None, limit=5):
        self.calls.append((title, author))
        if self.error:
            raise self.error
        return self.docs


@pytest.fixture(autouse=True)
def apple(monkeypatch):
    fake = FakeApple()
    monkeypatch.setattr(discover, "chart", fake.chart)
    return fake


@pytest.fixture(autouse=True)
def lookup(monkeypatch):
    fake = FakeOpenLibrary()
    monkeypatch.setattr(discover, "search_candidates", fake.candidates)
    return fake


def age(session, slug, **by):
    session.get(BookListCache, slug).fetched_at = utcnow() - timedelta(**by)
    session.commit()


# --- The feed -------------------------------------------------------------------------------


def test_the_top_chart_leaves_out_old_books_and_serials(client):
    page = client.get("/discover").json()

    # The Hunger Games (2009), the light novel and the entry without an id are gone, and the
    # rest are ranked again from 1.
    assert [(b["rank"], b["title"]) for b in page["top"]] == [(1, "Bleed"), (2, "The Hollow"), (3, "Pachinko"), (4, "The Murder Trial")]
    assert page["attribution"] == "Charts from Apple Books"


def test_books_come_cleaned_up(client):
    bleed = client.get("/discover").json()["top"][0]
    assert bleed == {
        "id": "1",
        "rank": 1,
        "title": "Bleed",
        "author": "Robin Cook",
        "cover_url": "https://is1-ssl.mzstatic.com/image/thumb/1.jpg/400x600bb.jpg",
        "summary": "A doctor finds trouble . Again.",
        "release_date": (TODAY - timedelta(days=1)).isoformat(),
        "new": True,
        "genre": "Mysteries & Thrillers",
    }


def test_a_long_summary_is_cut_at_a_word():
    summary = discover.clean_summary("word " * 1000)
    assert len(summary) <= discover.SUMMARY_LENGTH + 1 and summary.endswith("word…")


def test_new_releases_are_the_last_two_weeks_with_a_blurb(client):
    page = client.get("/discover").json()
    # The Murder Trial is new too, but has no summary to show.
    assert [b["title"] for b in page["new_releases"]] == ["Bleed"]
    assert [b["new"] for b in page["top"]] == [True, False, False, True]


def test_a_genre_needs_enough_current_books_for_a_shelf(client):
    genres = client.get("/discover").json()["genres"]
    assert [g["slug"] for g in genres] == ["fiction", "fantasy"]
    assert genres[0]["name"] == "Fiction" and len(genres[0]["books"]) == 5


def test_the_charts_are_fetched_once_for_many_visits(client, apple):
    for _ in range(4):
        assert client.get("/discover").status_code == 200
    assert sorted(apple.calls, key=str) == sorted([genre_id for _, _, genre_id in discover.LISTS], key=str)


def test_a_stale_chart_is_fetched_again(client, apple, session):
    client.get("/discover/top")
    age(session, "top", hours=4)
    client.get("/discover/top")
    assert apple.calls == [None, None]


def test_an_outage_serves_the_last_chart_and_waits_before_asking_again(client, apple, session):
    client.get("/discover/top")
    age(session, "top", days=2)
    apple.error = httpx.ConnectError("down")

    for _ in range(3):
        response = client.get("/discover/top")
        assert response.status_code == 200
        assert response.json()["books"][0]["title"] == "Bleed"
    # One failed attempt, then the kept chart without asking.
    assert apple.calls == [None, None]


def test_an_answer_we_cannot_read_counts_as_an_outage(client, apple, session):
    client.get("/discover/top")
    age(session, "top", days=2)
    apple.error = KeyError("feed")
    assert client.get("/discover/top").json()["books"][0]["title"] == "Bleed"


def test_an_outage_with_nothing_kept_is_reported(client, apple):
    apple.error = httpx.ConnectError("down")
    assert client.get("/discover").status_code == 502
    assert client.get("/discover/top").status_code == 502


# The Open Library lists this replaced were kept under some of the same slugs.
def test_a_row_from_the_earlier_lists_is_replaced(client, apple, session):
    session.add(BookListCache(key="fiction", payload={"docs": [{"key": "/works/OL1W", "title": "Old"}]}, fetched_at=utcnow()))
    session.commit()

    assert [b["title"] for b in client.get("/discover/fiction").json()["books"]][0] == "Book 100"
    assert client.get("/discover").status_code == 200
    assert client.get("/discover/books/999/work").status_code == 404


def test_one_whole_chart(client, apple):
    page = client.get("/discover/fiction").json()
    assert page["name"] == "Fiction" and len(page["books"]) == 5
    assert len(client.get("/discover/fiction", params={"limit": 2}).json()["books"]) == 2
    assert client.get("/discover/fiction", params={"limit": 0}).status_code == 422
    assert apple.calls == [9031]


def test_an_unknown_list_is_not_found(client, apple):
    assert client.get("/discover/no-such-list").status_code == 404
    assert apple.calls == []


def test_discover_needs_a_signed_in_user(anon_client):
    assert anon_client.get("/discover").status_code == 401
    assert anon_client.get("/discover/top").status_code == 401
    assert anon_client.get("/discover/books/1/work").status_code == 401


# --- Opening a chart book -----------------------------------------------------------------------

BLEED_DOC = {"key": "/works/OL1W", "title": "Bleed", "author_key": ["OL9A"], "author_name": ["Robin Cook"], "cover_i": 42}
BLEED_GUIDE = {"key": "/works/OL2W", "title": "Summary of Bleed by Robin Cook", "author_key": ["OL8A"], "author_name": ["Quick Reads"]}
OTHER_BLEED = {"key": "/works/OL3W", "title": "Bleed", "author_key": ["OL7A"], "author_name": ["Ed Kurtz"]}


def test_a_chart_book_opens_on_its_open_library_work(client, lookup, session):
    client.get("/discover")
    lookup.docs = [BLEED_GUIDE, OTHER_BLEED, BLEED_DOC]

    response = client.get("/discover/books/1/work")

    assert response.json() == {"open_library_key": "/works/OL1W"}
    assert [b.open_library_key for b in session.exec(select(Book)).all()] == ["/works/OL1W"]
    assert client.get("/books/works/OL1W").json()["authors"] == ["Robin Cook"]
    assert lookup.calls == [("Bleed", "Robin Cook")]


def test_a_match_is_kept(client, lookup):
    client.get("/discover")
    lookup.docs = [BLEED_DOC]
    client.get("/discover/books/1/work")
    client.get("/discover/books/1/work")
    assert len(lookup.calls) == 1


# Open Library lists study guides and namesakes under a best seller's title.
def test_a_book_with_the_right_title_and_the_wrong_author_is_no_match(client, lookup):
    client.get("/discover")
    lookup.docs = [BLEED_GUIDE, OTHER_BLEED]
    assert client.get("/discover/books/1/work").json() == {"open_library_key": "/works/AB1"}


# A book out this week is often not on Open Library yet. It still has to open.
def test_a_book_open_library_lacks_gets_a_page_from_what_apple_says(client, lookup, session):
    client.get("/discover")

    assert client.get("/discover/books/1/work").json() == {"open_library_key": "/works/AB1"}

    page = client.get("/books/works/AB1").json()
    assert page["book_name"] == "Bleed"
    assert page["authors"] == ["Robin Cook"]
    assert page["cover_url"] == "https://is1-ssl.mzstatic.com/image/thumb/1.jpg/400x600bb.jpg"
    assert page["description"] == "A doctor finds trouble . Again."
    assert page["first_publish_year"] == TODAY.year or page["first_publish_year"] == TODAY.year - 1
    assert page["buy_links"]


def test_it_can_be_shelved_and_keeps_its_cover_there(client):
    client.get("/discover")
    client.get("/discover/books/1/work")

    added = client.post("/library", json={"open_library_key": "/works/AB1", "reading_progress": "not_started"})
    assert added.status_code == 201
    assert added.json()["cover_url"] == "https://is1-ssl.mzstatic.com/image/thumb/1.jpg/400x600bb.jpg"
    assert client.put("/books/works/AB1/rating", json={"rating": 4}).status_code == 204


def test_two_authors_are_two_people_and_known_ones_are_reused(client, session):
    known = Author(first_name="James", last_name="Patterson", open_library_key="OL22258A")
    session.add(known)
    session.commit()
    client.get("/discover")
    client.get("/discover/books/6/work")

    assert client.get("/books/works/AB6").json()["authors"] == ["James Patterson", "Nancy Allen"]
    assert len(session.exec(select(Author).where(Author.last_name == "Patterson")).all()) == 1


def test_it_is_not_looked_for_again_the_same_day(client, lookup):
    client.get("/discover")
    for _ in range(3):
        client.get("/discover/books/1/work")
    assert len(lookup.calls) == 1


def test_once_open_library_lists_it_our_copy_becomes_that_work(client, lookup, session):
    client.get("/discover")
    client.get("/discover/books/1/work")
    client.post("/library", json={"open_library_key": "/works/AB1"})
    age(session, "work:1", days=2)
    lookup.docs = [BLEED_DOC]

    assert client.get("/discover/books/1/work").json() == {"open_library_key": "/works/OL1W"}

    # One book, still on the shelf, now with Open Library's cover.
    assert [b.open_library_key for b in session.exec(select(Book)).all()] == ["/works/OL1W"]
    shelf = client.get("/library").json()
    assert [(b["open_library_key"], b["cover_url"]) for b in shelf] == [("/works/OL1W", "https://covers.openlibrary.org/b/id/42-M.jpg")]
    # And it is settled: no more lookups.
    age(session, "work:1", days=2)
    client.get("/discover/books/1/work")
    assert len(lookup.calls) == 2


def test_a_work_someone_already_imported_is_used_as_it_is(client, lookup, session):
    client.get("/discover")
    client.get("/discover/books/1/work")
    session.add(Book(book_name="Bleed", open_library_key="/works/OL1W"))
    session.commit()
    age(session, "work:1", days=2)
    lookup.docs = [BLEED_DOC]

    assert client.get("/discover/books/1/work").json() == {"open_library_key": "/works/OL1W"}
    assert {b.open_library_key for b in session.exec(select(Book)).all()} == {"/works/OL1W", "/works/AB1"}


def test_a_book_that_left_the_charts_keeps_its_page(client, apple, session):
    client.get("/discover")
    client.get("/discover/books/1/work")
    apple.charts = {None: [HOLLOW]}
    for slug, _, _ in discover.LISTS:
        age(session, slug, hours=4)
    client.get("/discover")
    age(session, "work:1", days=2)

    assert client.get("/discover/books/1/work").json() == {"open_library_key": "/works/AB1"}


def test_either_of_two_authors_will_do(client, lookup):
    client.get("/discover")
    lookup.docs = [{"key": "/works/OL5W", "title": "The Murder Trial", "author_key": ["OL1A"], "author_name": ["Nancy Allen"]}]
    assert client.get("/discover/books/6/work").json() == {"open_library_key": "/works/OL5W"}
    assert lookup.calls[0] == ("The Murder Trial", "James Patterson")


def test_a_subtitle_open_library_lacks_still_matches():
    discover.search_candidates = lambda title, author=None, limit=5: [] if ":" in title else [{"key": "/works/OL6W", "title": "Real Wealth", "author_name": ["Tyler Gardner"]}]
    assert discover.match("Real Wealth: Make Money Work for You", "Tyler Gardner")["key"] == "/works/OL6W"


def test_only_books_on_a_chart_can_be_opened(client, lookup):
    client.get("/discover")
    assert client.get("/discover/books/999/work").status_code == 404
    assert lookup.calls == []


def test_open_library_being_down_still_opens_the_book_and_asks_again_soon(client, lookup, session):
    client.get("/discover")
    lookup.error = httpx.ConnectError("down")
    assert client.get("/discover/books/1/work").json() == {"open_library_key": "/works/AB1"}

    lookup.error, lookup.docs = None, [BLEED_DOC]
    assert client.get("/discover/books/1/work").json() == {"open_library_key": "/works/AB1"}
    age(session, "work:1", hours=24)
    assert client.get("/discover/books/1/work").json() == {"open_library_key": "/works/OL1W"}
