from datetime import timedelta

import httpx
from sqlmodel import func, select

import books
from models import Author, Book, BookAuthor, SearchCache, utcnow

# Trimmed copies of what Open Library really returns.
DUNE = {
    "key": "/works/OL893414W",
    "title": "Dune",
    "author_key": ["OL79034A"],
    "author_name": ["Frank Herbert"],
    "cover_i": 11481354,
    "first_publish_year": 1965,
}
DUNE_MESSIAH = {
    "key": "/works/OL893461W",
    "title": "Dune Messiah",
    "author_key": ["OL79034A"],
    "author_name": ["Frank Herbert"],
    "first_publish_year": 1969,
}
GOOD_OMENS = {
    "key": "/works/OL1W",
    "title": "Good Omens",
    "author_key": ["OL25712A", "OL53305A"],
    "author_name": ["Terry Pratchett", "Neil Gaiman"],
}
NO_AUTHOR = {"key": "/works/OL2W", "title": "Anonymous Poems"}


def search(client, title):
    return client.get("/books/search", params={"title": title})


def save(client, query, doc):
    return client.post("/books", json={"query": query, "open_library_key": doc["key"]})


def count(session, model):
    return session.exec(select(func.count()).select_from(model)).one()


def age_search(session, query, days):
    row = session.get(SearchCache, query)
    row.last_searched_at = utcnow() - timedelta(days=days)
    session.commit()


# Not asking Open Library twice for the same search is the whole point of the
# cache, even when the capitalization or spacing differs.
def test_repeating_a_search_does_not_ask_open_library_again(client, open_library):
    open_library.answers["Dune"] = [DUNE]

    for title in ["Dune", "dune", "  DUNE "]:
        assert search(client, title).json()[0]["book_name"] == "Dune"

    assert open_library.calls == ["Dune"]


# Typos get repeated, so remembering only successful searches would still cost a
# request every time.
def test_a_search_with_no_matches_is_remembered(client, open_library):
    assert search(client, "zxqv").json() == []
    assert search(client, "zxqv").json() == []

    assert open_library.calls == ["zxqv"]


# An outage has to be reported, not saved as "no matches", or a real book would
# look missing for a week.
def test_an_open_library_outage_is_reported_and_not_remembered(client, open_library):
    open_library.error = httpx.ConnectError("down")
    assert search(client, "Dune").status_code == 502

    open_library.error = None
    open_library.answers["Dune"] = [DUNE]
    assert search(client, "Dune").json()[0]["book_name"] == "Dune"


# Search results include wrong matches, so only a book the user confirms may be
# stored.
def test_searching_does_not_save_any_books(client, open_library, session):
    open_library.answers["Dune"] = [DUNE, DUNE_MESSIAH]

    search(client, "Dune")

    assert count(session, Book) == 0


# Books can have several authors, and our first design silently dropped all but one.
def test_saving_a_book_keeps_every_author(client, open_library, session):
    open_library.answers["Good Omens"] = [GOOD_OMENS]
    search(client, "Good Omens")

    assert save(client, "Good Omens", GOOD_OMENS).status_code == 204

    names = session.exec(select(Author.last_name)).all()
    assert set(names) == {"Pratchett", "Gaiman"}
    assert count(session, BookAuthor) == 2


# A new author row per book would split one author's books across duplicates.
def test_books_by_the_same_author_share_one_author_row(client, open_library, session):
    open_library.answers["Dune"] = [DUNE, DUNE_MESSIAH]
    search(client, "Dune")

    save(client, "Dune", DUNE)
    save(client, "Dune", DUNE_MESSIAH)

    assert count(session, Book) == 2
    assert count(session, Author) == 1


# A double tap, or two different searches that return the same book, must not
# duplicate it.
def test_saving_the_same_book_twice_stores_it_once(client, open_library, session):
    open_library.answers["dune"] = [DUNE]
    open_library.answers["dune!"] = [DUNE]
    search(client, "dune")
    search(client, "dune!")

    for query in ["dune", "dune", "dune!"]:
        assert save(client, query, DUNE).status_code == 204

    assert count(session, Book) == 1


# Nobody is logged in yet, so POST /books must only save books it returned itself,
# or anyone could fill the shared table with junk.
def test_a_book_that_was_not_in_the_search_cannot_be_saved(client, open_library, session):
    open_library.answers["Dune"] = [DUNE]
    search(client, "Dune")

    assert save(client, "Dune", GOOD_OMENS).status_code == 404
    assert save(client, "never searched", DUNE).status_code == 404
    assert count(session, Book) == 0


# Some Open Library records have no author or cover, and the code used to crash on
# them.
def test_a_book_with_no_listed_author_can_be_searched_and_saved(
    client, open_library, session
):
    open_library.answers["poems"] = [NO_AUTHOR]

    shown = search(client, "poems").json()[0]
    assert shown["authors"] == []
    assert shown["cover_url"] is None

    assert save(client, "poems", NO_AUTHOR).status_code == 204
    assert count(session, Book) == 1


# A search people keep repeating should stay cached, so each repeat has to restart
# its week.
def test_a_search_stays_cached_while_people_keep_repeating_it(
    client, open_library, session
):
    open_library.answers["dune"] = [DUNE]
    search(client, "dune")
    age_search(session, "dune", days=6)

    search(client, "dune")

    assert open_library.calls == ["dune"]
    session.expire_all()
    restarted = session.get(SearchCache, "dune").last_searched_at
    assert restarted > utcnow() - timedelta(minutes=1)


# Open Library's data changes, so a search nobody repeated for a week is fetched
# again and replaces the old row.
def test_a_search_older_than_a_week_is_fetched_again(client, open_library, session):
    open_library.answers["dune"] = [DUNE]
    search(client, "dune")
    age_search(session, "dune", days=8)
    open_library.answers["dune"] = [DUNE, DUNE_MESSIAH]

    fresh = search(client, "dune").json()

    assert len(fresh) == 2
    assert open_library.calls == ["dune", "dune"]
    assert count(session, SearchCache) == 1


# Deleting searches that are still fresh would throw away cache entries people are
# still using.
def test_the_cleanup_removes_only_searches_older_than_a_week(
    client, open_library, session
):
    for query in ["old", "recent"]:
        open_library.answers[query] = [DUNE]
        search(client, query)
    age_search(session, "old", days=8)
    age_search(session, "recent", days=6)

    books.delete_expired_searches(session)

    assert session.exec(select(SearchCache.query)).all() == ["recent"]


# Author names must reach Open Library as a general query rather than a title filter.
def test_book_search_matches_author_names(monkeypatch):
    import open_library as catalog

    queries = []

    def get(url, *, params, headers, timeout):
        queries.append(params)
        return httpx.Response(200, json={"docs": [DUNE]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(catalog.httpx, "get", get)

    assert catalog.search_books("Frank Herbert") == [DUNE]
    assert queries[0]["q"] == "Frank Herbert"
    assert "title" not in queries[0]


def test_importing_a_book_that_lists_an_author_twice_links_them_once(session):
    """Open Library sometimes repeats an author on one work; the catalog import met it."""
    import books
    from models import BookAuthor

    doc = {"key": "/works/OLTWICEW", "title": "Twice", "author_key": ["OL1A", "OL1A", "OL2A"], "author_name": ["One", "One", "Two"]}
    imported = books.import_books(session, [doc])
    session.commit()
    assert count(session, BookAuthor) == 2 and imported["/works/OLTWICEW"].book_name == "Twice"
