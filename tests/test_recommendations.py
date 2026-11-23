"""Book picks: the scoring rules, the signals read from a reader's history, and the routes."""

import math
import sys

import pytest
from sqlalchemy import event
from sqlmodel import func, select

import database
from models import Book, BookshelfEntry, DismissedPick, Favourite, ReadingProgress, Review
from recommender import cli, scoring, signals
from recommender import model as trained
from recommender.scoring import ENJOYS, PICKS_UP, Event
from settings import settings


def key(n: int) -> str:
    return f"/works/OLREC{n}W"


@pytest.fixture
def books(session, tiny_model):
    """The tiny model's eight books, imported the way the catalog loader does it."""
    rows = [Book(book_name=f"Book {n}", open_library_key=key(n), cover_id=100 + n, first_publish_year=2000 + n) for n in range(1, 9)]
    session.add_all(rows)
    session.commit()
    return {n: row.id for n, row in enumerate(rows, 1)}


def shelve(session, user, book_id, stage=ReadingProgress.NOT_STARTED, favourite=False, stars=None):
    entry = BookshelfEntry(owner_id=user.id, book_id=book_id, reading_progress=stage)
    session.add(entry)
    session.commit()
    if favourite:
        session.add(Favourite(entry_id=entry.id))
    if stars:
        session.add(Review(book_id=book_id, user_id=user.id, rating=stars))
    session.commit()


def names(response) -> list[str]:
    return [pick["book_name"] for pick in response.json()["picks"]]


# --- scoring ----------------------------------------------------------------------------------


def liked(*numbers: int) -> list[Event]:
    return [Event(key(n), outcome, 1.0) for n in numbers for outcome in (PICKS_UP, ENJOYS)]


def test_a_reader_is_pulled_toward_books_like_the_ones_they_have(tiny_model):
    reader = scoring.fit_reader(tiny_model, liked(1, 2), seed="reader:day", passes=20, rate=0.1)
    scores = scoring.blend(tiny_model, reader, lean=0.5)
    assert sorted(scoring.best_rows(scores, skip={0, 1}, limit=2)) == [2, 3]
    enjoyment = scoring.enjoyment(tiny_model, reader, list(range(8)))
    assert min(enjoyment[row] for row in range(4)) > max(enjoyment[row] for row in range(4, 8))
    assert all(0.0 <= value <= 1.0 for value in enjoyment.values())


def test_the_same_seed_gives_the_same_vector_and_another_seed_does_not(tiny_model):
    events = liked(1, 2, 5)
    assert scoring.fit_reader(tiny_model, events, "reader:monday") == scoring.fit_reader(tiny_model, events, "reader:monday")
    assert scoring.fit_reader(tiny_model, events, "reader:monday") != scoring.fit_reader(tiny_model, events, "reader:tuesday")


def test_averaging_several_fits_steadies_the_vector(tiny_model):
    events = liked(1, 2, 5)
    spread = lambda fits: max(abs(a - b) for a, b in zip(scoring.fit_reader(tiny_model, events, "one", fits=fits), scoring.fit_reader(tiny_model, events, "two", fits=fits)))
    assert spread(16) < spread(1)


def test_events_about_books_outside_the_model_are_ignored(tiny_model):
    assert scoring.fit_reader(tiny_model, [Event("/works/OLNOTHERE", PICKS_UP, 1.0)], "seed") == [0.0] * tiny_model.dims


def test_a_book_the_reader_turned_down_scores_lower(tiny_model):
    plain = scoring.fit_reader(tiny_model, liked(1, 2), "seed", passes=20, rate=0.1)
    turned_down = scoring.fit_reader(tiny_model, liked(1, 2) + [Event(key(6), PICKS_UP, 0.0)], "seed", passes=20, rate=0.1)
    assert scoring.dot(turned_down, tiny_model.picks_up[5]) < scoring.dot(plain, tiny_model.picks_up[5])


def test_taking_the_typical_taste_out_leaves_what_is_the_readers_own():
    reader, typical = [3.0, 1.0, 0.0, 2.0], [2.0, 0.0, 0.0, 0.0]
    # All of the shadow on the typical reader gone: nothing is left along it, the rest is untouched.
    assert scoring.own_taste(reader, typical, 1.0) == [0.0, 1.0, 0.0, 2.0]
    assert scoring.own_taste(reader, typical, 0.5) == [1.5, 1.0, 0.0, 2.0]
    assert scoring.own_taste(reader, typical, 0.0) == reader
    # A model with no typical reader (all zeros) changes nothing.
    assert scoring.own_taste(reader, [0.0] * 4, 1.0) == reader


def test_the_typical_taste_changes_the_order_but_not_the_match(client, session, user, books, tiny_model, monkeypatch):
    from recommender import model as trained

    # A typical reader who leans the way of books 1-4, and a reader who leans that way too but
    # also somewhat toward books 5-8. With the typical taste taken out, what is left is 5-8.
    leaning = trained.build(tiny_model.keys, tiny_model.picks_up, tiny_model.enjoys, tiny_model.likes, tiny_model.authors, typical=[1.0, 0.0, 0.2, 0.0])
    monkeypatch.setattr(trained, "load", lambda: leaning)
    monkeypatch.setattr(scoring, "fit_reader", lambda *args, **kwargs: [1.0, 0.6, 0.2, 0.2])
    monkeypatch.setattr(settings, "recommender_min_books", 2)
    shelve(session, user, books[1])
    shelve(session, user, books[5])
    monkeypatch.setattr(settings, "recommender_own_taste", 0.0)
    whole = client.get("/recommendations").json()["picks"]
    monkeypatch.setattr(settings, "recommender_own_taste", 1.0)
    own = client.get("/recommendations").json()["picks"]
    assert {p["book_name"] for p in whole[:3]} == {"Book 2", "Book 3", "Book 4"}
    assert {p["book_name"] for p in own[:3]} == {"Book 6", "Book 7", "Book 8"}
    assert {p["book_name"]: p["match"] for p in whole} == {p["book_name"]: p["match"] for p in own}


def test_one_author_cannot_fill_the_list():
    scores = [9.0, 8.0, 7.0, 6.0, 5.0, 4.0]
    authors = ["rowling", "rowling", "rowling", "tolkien", "rowling", "austen"]
    assert scoring.best_rows(scores, skip=set(), limit=4, authors=authors, per_author=2) == [0, 1, 3, 5]
    assert scoring.best_rows(scores, skip={0}, limit=3) == [1, 2, 3]


def test_log_sigmoid_stays_finite_for_extreme_scores():
    assert math.isfinite(scoring.log_sigmoid(-5000.0)) and scoring.log_sigmoid(5000.0) == pytest.approx(0.0)
    assert scoring.log_sigmoid(0.0) == pytest.approx(math.log(0.5))


def test_the_closest_shelf_book_is_one_from_the_same_group(tiny_model):
    assert scoring.closest(tiny_model, rows=[2, 6], among=[0, 5]) == {2: 0, 6: 5}
    assert scoring.closest(tiny_model, rows=[2], among=[]) == {}


# --- signals ----------------------------------------------------------------------------------


def test_stronger_evidence_wins_when_signals_overlap():
    history = signals.history_from([
        ("shelf", key(1), "DONE"),
        ("favourite", key(1), ""),
        ("review", key(1), "2"),
        ("shelf", key(2), "NOT_STARTED"),
        ("dismissed", key(2), ""),
        ("dismissed", key(3), ""),
        ("shelf", None, "DONE"),
    ])
    events = {(e.key, e.outcome): (e.truth, e.weight) for e in history.events}
    # Two stars on the book's page outweigh having pinned it and finished it.
    assert events[(key(1), ENJOYS)] == (0.25, 1.0)
    # A book turned down and later added to the shelf counts as picked up.
    assert events[(key(2), PICKS_UP)] == (1.0, 1.0)
    assert events[(key(3), PICKS_UP)] == (0.0, 1.0)
    assert (key(2), ENJOYS) not in events
    assert history.shelf == {key(1), key(2)} and history.dismissed == {key(2), key(3)} and history.loved == set()
    assert history.rated == {key(1)} and history.disliked == {key(1)}


def test_every_star_rating_has_a_signal():
    assert {f"rated_{stars}" for stars in range(1, 6)} <= signals.SIGNALS.keys()
    assert [signals.SIGNALS[f"rated_{stars}"][1][1] for stars in range(1, 6)] == [0.0, 0.25, 0.5, 0.75, 1.0]


def test_a_readers_history_is_read_from_the_database(session, user, books):
    shelve(session, user, books[1], ReadingProgress.DONE, favourite=True)
    shelve(session, user, books[2], stars=5)
    session.add(DismissedPick(user_id=user.id, book_id=books[3]))
    session.commit()
    history = signals.history(session, user.id)
    assert history.shelf == {key(1), key(2)} and history.dismissed == {key(3)} and history.loved == {key(1), key(2)}


# --- routes -----------------------------------------------------------------------------------


def test_a_small_shelf_gets_the_most_liked_books(client, session, user, books):
    shelve(session, user, books[2])
    response = client.get("/recommendations")
    assert response.status_code == 200 and response.json()["mode"] == "popular"
    # Most liked first, without the book already on the shelf.
    assert names(response) == ["Book 5", "Book 6", "Book 7", "Book 4", "Book 3", "Book 8", "Book 1"]
    assert all(pick["match"] is None and pick["reason"] is None for pick in response.json()["picks"])


def test_a_shelf_with_enough_books_gets_personal_picks(client, session, user, books, monkeypatch):
    monkeypatch.setattr(settings, "recommender_min_books", 2)
    shelve(session, user, books[1], favourite=True)
    shelve(session, user, books[2])
    body = client.get("/recommendations", params={"limit": 3}).json()
    assert body["mode"] == "personal" and len(body["picks"]) == 3
    first, second = body["picks"][0], body["picks"][1]
    # The two books left in the reader's group come first, each explained by a shelf book.
    assert {first["book_name"], second["book_name"]} == {"Book 3", "Book 4"}
    assert first["open_library_key"].startswith("/works/OLREC") and first["cover_url"] and first["first_publish_year"]
    assert isinstance(first["match"], int) and 0 <= first["match"] <= 100
    assert first["reason"]["book_name"] in ("Book 1", "Book 2")
    assert first["reason"]["kind"] == ("loved" if first["reason"]["book_name"] == "Book 1" else "shelf")
    assert not {"Book 1", "Book 2"} & set(names(client.get("/recommendations")))


def test_a_book_the_reader_rated_is_never_a_pick_and_a_disliked_one_is_never_a_reason(client, session, user, books, monkeypatch):
    monkeypatch.setattr(settings, "recommender_min_books", 2)
    shelve(session, user, books[1])
    # Rated without being shelved: two stars for a book in the same group, four for another.
    session.add(Review(book_id=books[2], user_id=user.id, rating=2))
    session.add(Review(book_id=books[5], user_id=user.id, rating=3))
    session.commit()
    body = client.get("/recommendations").json()
    assert body["mode"] == "personal"
    assert not {"Book 1", "Book 2", "Book 5"} & {pick["book_name"] for pick in body["picks"]}
    reasons = {pick["reason"]["book_name"]: pick["reason"]["kind"] for pick in body["picks"]}
    assert "Book 2" not in reasons and reasons.get("Book 5", "rated") == "rated" and reasons.get("Book 1", "shelf") == "shelf"


def test_picks_stay_the_same_between_requests(client, session, user, books, monkeypatch):
    monkeypatch.setattr(settings, "recommender_min_books", 2)
    shelve(session, user, books[1])
    shelve(session, user, books[5])
    assert client.get("/recommendations").json() == client.get("/recommendations").json()


def test_not_for_me_removes_a_book_until_reset(client, books):
    assert "Book 5" in names(client.get("/recommendations"))
    assert client.put("/recommendations/dismissed/OLREC5W").status_code == 204
    assert client.put("/recommendations/dismissed/OLREC5W").status_code == 204
    assert "Book 5" not in names(client.get("/recommendations"))
    assert client.delete("/recommendations/dismissed").status_code == 204
    assert "Book 5" in names(client.get("/recommendations"))


def test_dismissing_an_unknown_book_is_404(client, books):
    assert client.put("/recommendations/dismissed/OLNOTHERE").status_code == 404


def test_one_readers_dismissals_do_not_touch_anothers(client, session, books):
    from auth import tokens
    from models import User

    other = User(email="other@example.com", email_verified=True)
    session.add(other)
    session.commit()
    session.add(DismissedPick(user_id=other.id, book_id=books[5]))
    session.commit()
    assert "Book 5" in names(client.get("/recommendations"))
    assert client.delete("/recommendations/dismissed").status_code == 204
    assert session.exec(select(func.count()).select_from(DismissedPick)).one() == 1


def test_books_missing_from_the_database_are_left_out(client, session, tiny_model):
    session.add(Book(book_name="Only one loaded", open_library_key=key(5)))
    session.commit()
    assert names(client.get("/recommendations")) == ["Only one loaded"]


def test_no_model_files_means_no_picks(client, monkeypatch):
    monkeypatch.setattr(trained, "load", lambda: None)
    assert client.get("/recommendations").json() == {"mode": "popular", "picks": []}


def test_health_says_how_many_books_the_model_holds(anon_client, tiny_model, monkeypatch):
    assert anon_client.get("/health").json()["recommender_books"] == 8
    monkeypatch.setattr(trained, "load", lambda: None)
    assert anon_client.get("/health").json()["recommender_books"] == 0


def test_recommendations_need_a_signed_in_reader(anon_client):
    assert anon_client.get("/recommendations").status_code == 401


def test_picks_take_a_handful_of_statements(client, session, user, books, monkeypatch):
    """Every statement is a round trip to the hosted database, so the count must not grow with the shelf."""
    monkeypatch.setattr(settings, "recommender_min_books", 2)
    for n in (1, 2, 5, 6):
        shelve(session, user, books[n], favourite=n == 1)
    statements: list[str] = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", record)
    try:
        response = client.get("/recommendations")
    finally:
        event.remove(database.engine, "before_cursor_execute", record)
    assert response.status_code == 200 and response.json()["mode"] == "personal"
    selects = [st for st in statements if st.lstrip().upper().startswith("SELECT")]
    assert len(selects) <= 5, f"{len(selects)} SELECTs: {selects}"


# --- catalog and model files ------------------------------------------------------------------


def test_loading_the_catalog_twice_adds_nothing_the_second_time(session, monkeypatch, capsys):
    docs = [dict(key=f"/works/OLCAT{n}W", title=f"Catalog {n}", author_key=[f"OLCAT{n}A"], author_name=[f"Author {n}"], cover_i=n, first_publish_year=1990 + n, book_ids=[n], ratings_count=n) for n in range(1, 4)]
    monkeypatch.setattr(cli, "read_catalog", lambda: docs)
    monkeypatch.setattr(cli, "LOAD_CHUNK", 2)
    assert cli.load_catalog() == 0
    assert session.exec(select(func.count()).select_from(Book)).one() == 3
    assert cli.load_catalog() == 0
    assert session.exec(select(func.count()).select_from(Book)).one() == 3
    assert "0 were new" in capsys.readouterr().out.splitlines()[-1]


def test_the_committed_model_files_are_sound():
    trained.load.cache_clear()
    model = trained.load()
    if model is None:
        pytest.skip("no model files yet (recommender/model/vectors.json and vectors.bin)")
    assert len(set(model.keys)) == len(model.keys) == len(model.picks_up) == len(model.enjoys) == len(model.likes)
    assert all(len(row) == model.dims for row in model.picks_up + model.enjoys)
    assert all(math.isfinite(value) for row in model.picks_up + model.enjoys for value in row)
    assert set(model.keys) == {doc["key"] for doc in cli.read_catalog()}


def test_serving_never_loads_the_training_code():
    import main  # noqa: F401

    assert "torch" not in sys.modules and "recommender.training" not in sys.modules
