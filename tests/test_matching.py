from scans import matching
from scans.schema import ShelfBook

DUNE = {"key": "/works/OL1W", "title": "Dune", "author_name": ["Frank Herbert"]}
MESSIAH = {"key": "/works/OL2W", "title": "Dune Messiah", "author_name": ["Frank Herbert"]}
OTHER_DUNE = {"key": "/works/OL3W", "title": "Dune", "author_name": ["Somebody Else"]}


def test_exact_title_and_author_match_best():
    book = ShelfBook(title="Dune", authors=["Frank Herbert"])
    assert matching.score_doc(book, DUNE) == 100
    assert matching.score_doc(book, DUNE) > matching.score_doc(book, OTHER_DUNE)
    assert matching.score_doc(book, DUNE) > matching.score_doc(book, MESSIAH)


def test_spine_abbreviations_and_case_do_not_matter():
    book = ShelfBook(title="DUNE MESSIAH", authors=["HERBERT"])
    assert matching.score_doc(book, MESSIAH) >= matching.MATCHED_AT


def test_a_title_alone_is_a_little_less_certain():
    assert matching.score_doc(ShelfBook(title="Dune"), DUNE) == 90


def test_states_follow_the_best_score(shelf_search):
    shelf_search.by_title["dune"] = [MESSIAH, DUNE]
    found = matching.match(ShelfBook(title="Dune", authors=["Frank Herbert"]))
    assert found.state == "matched" and found.selected_key == DUNE["key"]
    assert [d["key"] for d in found.candidates] == [DUNE["key"], MESSIAH["key"]]

    shelf_search.by_title["dun"] = [MESSIAH]
    found = matching.match(ShelfBook(title="Dun", authors=["Herbert"]))
    assert found.state == "needs_review" and found.selected_key == MESSIAH["key"]

    shelf_search.by_title["completely different"] = [DUNE]
    found = matching.match(ShelfBook(title="Completely Different", authors=["Nobody"]))
    assert found.state == "not_found" and found.selected_key is None and found.candidates

    assert matching.match(ShelfBook(title="Nothing")).state == "not_found"


def test_isbn_is_tried_first_and_then_broader_searches(shelf_search):
    shelf_search.by_isbn["9780441013593"] = [DUNE]
    matching.match(ShelfBook(title="x", isbn="978-0-441-01359-3"))
    assert shelf_search.calls[0] == ("isbn", "9780441013593")

    shelf_search.calls.clear()
    matching.match(ShelfBook(title="Dune", authors=["Frank Herbert"]))
    kinds = [c[0] for c in shelf_search.calls]
    assert kinds == ["candidates", "candidates", "text"]


def test_searches_are_cached_per_title_and_author(session, shelf_search):
    shelf_search.by_title["dune"] = [DUNE]
    book = ShelfBook(title="Dune", authors=["Frank Herbert"])
    matching.match(book, session)
    calls = len(shelf_search.calls)
    matching.match(book, session)
    assert len(shelf_search.calls) == calls


def test_a_title_alone_or_a_shaky_read_is_never_more_than_needs_review(shelf_search):
    shelf_search.by_title["norma"] = [{"key": "/works/OL9W", "title": "Norma", "author_name": ["Vincenzo Bellini"]}]
    assert matching.match(ShelfBook(title="Norma")).state == "needs_review"
    assert matching.match(ShelfBook(title="Norma", authors=["Vincenzo Bellini"], confidence="low")).state == "needs_review"
    assert matching.match(ShelfBook(title="Norma", authors=["Vincenzo Bellini"], source="hidden")).state == "needs_review"
    assert matching.match(ShelfBook(title="Norma", authors=["Vincenzo Bellini"], confidence="high")).state == "matched"


def test_an_open_library_error_is_retried_then_ignored(shelf_search, monkeypatch):
    import httpx

    monkeypatch.setattr(matching.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def flaky(title, author=None, limit=5):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectTimeout("slow")
        return [DUNE]

    monkeypatch.setattr(matching, "search_candidates", flaky)
    found = matching.match(ShelfBook(title="Dune", authors=["Frank Herbert"]))
    assert found.state == "matched" and calls["n"] >= 2  # retried once, then the broader searches ran too

    def broken(title, author=None, limit=5):
        raise httpx.HTTPStatusError("500", request=httpx.Request("GET", "https://openlibrary.org"), response=httpx.Response(500))

    monkeypatch.setattr(matching, "search_candidates", broken)
    found = matching.match(ShelfBook(title="Dune", authors=["Frank Herbert"]))
    assert found.state == "not_found" and found.candidates == []


def test_failed_searches_are_not_cached(session, shelf_search, monkeypatch):
    import httpx

    monkeypatch.setattr(matching.time, "sleep", lambda _s: None)
    attempts = {"n": 0}

    def flaky(title, author=None, limit=5):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise httpx.ConnectTimeout("slow")
        return [DUNE]

    monkeypatch.setattr(matching, "search_candidates", flaky)
    assert matching.match(ShelfBook(title="Dune"), session).state == "not_found"
    # Open Library is back: the same search succeeds instead of serving a cached failure.
    assert matching.match(ShelfBook(title="Dune"), session).state == "needs_review"


def test_hidden_books_with_no_author_are_not_searched(shelf_search):
    shelf_search.by_title["unknown book"] = [{"key": "/works/OL8W", "title": "Unknown Book", "author_name": ["Someone"]}]
    found = matching.match(ShelfBook(title="Unknown book", source="hidden"))
    assert found.state == "not_found" and found.candidates == [] and shelf_search.calls == []
    # With an author read off the spine there is something to go on.
    assert matching.match(ShelfBook(title="Unknown book", authors=["Someone"], source="hidden")).state == "needs_review"
