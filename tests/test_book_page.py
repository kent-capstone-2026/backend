import httpx
import pytest

import book_page
import settings as settings_module

DUNE = {
    "key": "/works/OL893414W",
    "title": "Dune",
    "author_key": ["OL79034A"],
    "author_name": ["Frank Herbert"],
    "cover_i": 11481354,
    "first_publish_year": 1965,
}


class FakeWorks:
    def __init__(self):
        self.work = {"description": {"type": "/type/text", "value": "A desert planet. "}, "subjects": ["Science fiction", "Ecology", 3]}
        self.error = None

    def __call__(self, key):
        if self.error:
            raise self.error
        return self.work


@pytest.fixture(autouse=True)
def works(monkeypatch):
    fake = FakeWorks()
    monkeypatch.setattr(book_page, "work_details", fake)
    return fake


def import_dune(client, open_library):
    open_library.answers["dune"] = [DUNE]
    client.get("/books/search", params={"title": "dune"})
    client.post("/books", json={"query": "dune", "open_library_key": DUNE["key"]})


def test_a_book_page_has_the_books_details(client, open_library):
    import_dune(client, open_library)

    page = client.get("/books/works/OL893414W").json()

    assert page["book_name"] == "Dune"
    assert page["authors"] == ["Frank Herbert"]
    assert page["cover_url"].endswith("/11481354-L.jpg")
    assert page["description"] == "A desert planet."
    assert page["subjects"] == ["Science fiction", "Ecology"]
    assert page["library_entry"] is None


def test_a_book_page_shows_where_the_user_shelved_it(client, open_library):
    import_dune(client, open_library)
    entry = client.post("/library", json={"open_library_key": DUNE["key"], "reading_progress": "halfway"}).json()

    page = client.get("/books/works/OL893414W").json()

    assert page["library_entry"]["id"] == entry["id"]
    assert page["library_entry"]["reading_progress"] == "halfway"


def test_a_plain_string_description_works_too(client, open_library, works):
    import_dune(client, open_library)
    works.work = {"description": "Spice."}
    assert client.get("/books/works/OL893414W").json()["description"] == "Spice."


# The page must still open when Open Library is down; only the description goes missing.
def test_an_open_library_outage_only_hides_the_description(client, open_library, works):
    import_dune(client, open_library)
    works.error = httpx.ConnectError("down")

    response = client.get("/books/works/OL893414W")

    assert response.status_code == 200
    assert response.json()["description"] is None
    assert response.json()["buy_links"]


def test_buy_links_cover_every_format(client, open_library):
    import_dune(client, open_library)
    links = client.get("/books/works/OL893414W").json()["buy_links"]

    assert {link["format"] for link in links} == {"paperback", "ebook", "audio", "library"}
    bookshop = next(link for link in links if link["retailer"] == "Bookshop.org")
    assert bookshop["indie"] is True
    assert bookshop["url"] == "https://bookshop.org/search?keywords=Dune+Frank+Herbert"


def test_amazon_links_carry_the_associate_tag_when_set(client, open_library, monkeypatch):
    import_dune(client, open_library)
    monkeypatch.setattr(settings_module.settings, "amazon_associate_tag", "bookbinding-20")

    links = client.get("/books/works/OL893414W").json()["buy_links"]

    amazon_links = [link["url"] for link in links if link["retailer"] in ("Amazon", "Kindle")]
    assert len(amazon_links) == 2
    assert all(url.endswith("&tag=bookbinding-20") for url in amazon_links)
    assert all("tag=" not in link["url"] for link in links if link["retailer"] not in ("Amazon", "Kindle"))


def test_without_a_tag_amazon_links_are_plain(client, open_library):
    import_dune(client, open_library)
    links = client.get("/books/works/OL893414W").json()["buy_links"]
    assert all("tag=" not in link["url"] for link in links)


def test_an_unknown_book_is_not_found(client):
    assert client.get("/books/works/OL1W").status_code == 404


def test_a_book_page_needs_a_signed_in_user(anon_client):
    assert anon_client.get("/books/works/OL893414W").status_code == 401


# Reopening a book must not wait on Open Library again while its details are cached.
def test_reopening_a_book_uses_cached_details(client, open_library, works):
    import_dune(client, open_library)
    first = client.get("/books/works/OL893414W").json()
    works.error = httpx.ConnectError("down")

    second = client.get("/books/works/OL893414W").json()

    assert second["description"] == first["description"] == "A desert planet."
    assert second["subjects"] == first["subjects"]


# A failed lookup must not hide details after Open Library recovers.
def test_failed_work_lookup_is_not_cached(client, open_library, works):
    import_dune(client, open_library)
    works.error = httpx.ConnectError("down")
    assert client.get("/books/works/OL893414W").json()["description"] is None
    works.error = None

    assert client.get("/books/works/OL893414W").json()["description"] == "A desert planet."


def test_a_book_can_be_rated_rerated_and_unrated(client, open_library):
    import_dune(client, open_library)
    assert client.get("/books/works/OL893414W").json()["my_rating"] is None

    assert client.put("/books/works/OL893414W/rating", json={"rating": 4}).status_code == 204
    assert client.get("/books/works/OL893414W").json()["my_rating"] == 4
    assert client.put("/books/works/OL893414W/rating", json={"rating": 2}).status_code == 204
    assert client.get("/books/works/OL893414W").json()["my_rating"] == 2
    assert client.put("/books/works/OL893414W/rating", json={"rating": None}).status_code == 204
    assert client.get("/books/works/OL893414W").json()["my_rating"] is None
    # Taking back a rating that isn't there is harmless.
    assert client.put("/books/works/OL893414W/rating", json={"rating": None}).status_code == 204


def test_ratings_are_one_to_five_stars(client, open_library):
    import_dune(client, open_library)
    assert client.put("/books/works/OL893414W/rating", json={"rating": 0}).status_code == 422
    assert client.put("/books/works/OL893414W/rating", json={"rating": 6}).status_code == 422


def test_an_unknown_book_cannot_be_rated(client):
    assert client.put("/books/works/OL0W/rating", json={"rating": 5}).status_code == 404


def test_a_rating_counts_toward_the_readers_picks(client, session, user, open_library):
    from recommender import signals
    from recommender.scoring import ENJOYS

    import_dune(client, open_library)
    client.put("/books/works/OL893414W/rating", json={"rating": 5})
    history = signals.history(session, user.id)
    assert [(e.key, e.truth) for e in history.events if e.outcome == ENJOYS] == [("/works/OL893414W", 1.0)]
    assert history.loved == {"/works/OL893414W"} and history.shelf == set()


# --- Descriptions: Open Library writes markdown; the app shows plain text ---------------------


def test_markdown_emphasis_and_headings_are_removed():
    # The start of A Game of Thrones' real description.
    raw = "***A Game of Thrones*** is the inaugural novel in ***A Song of Ice and Fire***, by **George R. R. Martin**.\r\n\r\n### Plot Summary\r\n\r\nSet in *Westeros*."
    assert book_page.plain_text(raw) == "A Game of Thrones is the inaugural novel in A Song of Ice and Fire, by George R. R. Martin.\n\nPlot Summary\n\nSet in Westeros."


def test_links_keep_their_words_and_footnotes_go():
    raw = "A [classic](https://example.org/x) of the genre ([source][1]).\n\n----------\n\n[1]: https://en.wikipedia.org/wiki/Dune"
    assert book_page.plain_text(raw) == "A classic of the genre."


def test_lists_become_bullets_and_underscores_inside_words_stay():
    raw = "Includes:\n- *The Hobbit*\n- The Two Towers\n\nSee snake_case and __bold__ text."
    assert book_page.plain_text(raw) == "Includes:\n• The Hobbit\n• The Two Towers\n\nSee snake_case and bold text."


def test_ordinary_text_is_left_alone():
    # Harry Potter's real description: capitals, quotes, and a semicolon, no markdown.
    raw = "Harry saw a purple wax seal bearing a coat of arms; a lion, an eagle, a badger and a snake surrounding a large letter 'H'.\r\n\r\nHARRY POTTER has never even heard of Hogwarts. 5 * 3 is not emphasis."
    assert book_page.plain_text(raw) == "Harry saw a purple wax seal bearing a coat of arms; a lion, an eagle, a badger and a snake surrounding a large letter 'H'.\n\nHARRY POTTER has never even heard of Hogwarts. 5 * 3 is not emphasis."


def test_the_book_page_serves_the_plain_description(client, open_library, works):
    import_dune(client, open_library)
    works.work = {"description": "**Dune** is set on *Arrakis*. ([source][1])\n\n[1]: https://example.org"}
    assert client.get("/books/works/OL893414W").json()["description"] == "Dune is set on Arrakis."


def test_a_description_that_is_only_markup_counts_as_none(client, open_library, works):
    import_dune(client, open_library)
    works.work = {"description": "----------\n\n[1]: https://example.org"}
    assert client.get("/books/works/OL893414W").json()["description"] is None


def test_catalog_lists_after_a_rule_are_cut_off():
    # The shape of The Lord of the Rings' real description.
    raw = "One Ring to rule them all.\r\n\r\n---\r\n\r\n**Contains**\r\n\r\n- [The Two Towers](https://openlibrary.org/works/OL27479W)\r\n- [The Lord of the Rings \\[2/2\\]](https://openlibrary.org/works/OL1W)"
    assert book_page.plain_text(raw) == "One Ring to rule them all."


def test_escaped_brackets_in_link_words_are_kept_as_brackets():
    assert book_page.plain_text("Read [Volume \\[2/2\\]](https://x.org) next.") == "Read Volume [2/2] next."
