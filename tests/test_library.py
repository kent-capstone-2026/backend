from fastapi.testclient import TestClient
from sqlmodel import func, select

import main
from auth import tokens
from models import BookshelfEntry, CustomBook, Scan, ScanItem, User

DUNE = {
    "key": "/works/OL893414W",
    "title": "Dune",
    "author_key": ["OL79034A"],
    "author_name": ["Frank Herbert"],
    "cover_i": 11481354,
    "first_publish_year": 1965,
}


def add(client, open_library, query="dune", doc=DUNE):
    open_library.answers[query] = [doc]
    client.get("/books/search", params={"title": query})
    return client.post("/library", json={"query": query, "open_library_key": doc["key"]})


def count(session, model):
    return session.exec(select(func.count()).select_from(model)).one()


def test_a_book_from_a_search_can_be_added_by_hand(client, open_library):
    response = add(client, open_library)

    assert response.status_code == 201
    book = response.json()
    assert book["book_name"] == "Dune"
    assert book["authors"] == ["Frank Herbert"]
    assert book["cover_url"].endswith("/11481354-M.jpg")
    assert book["custom"] is False
    assert book["reading_progress"] == "not_started"
    assert client.get("/library").json() == [book]


# A double tap in the app must not put the book on the shelf twice.
def test_adding_the_same_book_twice_keeps_one_copy(client, open_library, session):
    first = add(client, open_library).json()
    again = add(client, open_library)

    assert again.status_code == 200
    assert again.json()["id"] == first["id"]
    assert count(session, BookshelfEntry) == 1


def test_only_a_book_a_search_returned_can_be_added(client):
    response = client.post("/library", json={"query": "dune", "open_library_key": DUNE["key"]})
    assert response.status_code == 404


def test_one_book_can_be_removed(client, open_library):
    book = add(client, open_library).json()

    assert client.delete(f"/library/{book['id']}").status_code == 204
    assert client.get("/library").json() == []
    assert client.delete(f"/library/{book['id']}").status_code == 404


def test_removing_a_hand_typed_book_deletes_it_too(client, session, user):
    custom = CustomBook(book_name="Family Recipes", author="Rosa Reyes", created_by_id=user.id)
    session.add(custom)
    session.commit()
    entry = BookshelfEntry(owner_id=user.id, custom_book_id=custom.id)
    session.add(entry)
    session.commit()

    assert client.delete(f"/library/{entry.id}").status_code == 204
    assert count(session, CustomBook) == 0


def test_other_peoples_books_cannot_be_removed(client, open_library, session):
    book = add(client, open_library).json()
    other = User(email="other@example.com", email_verified=True)
    session.add(other)
    session.commit()
    session.refresh(other)

    with TestClient(main.app) as stranger:
        stranger.headers["Authorization"] = f"Bearer {tokens.create_access_token(other.id)}"
        assert stranger.delete(f"/library/{book['id']}").status_code == 404
        assert stranger.get("/library").json() == []
        # They can still shelve the same book for themselves.
        assert stranger.post("/library", json={"query": "dune", "open_library_key": DUNE["key"]}).status_code == 201

    assert len(client.get("/library").json()) == 1


def test_adding_needs_a_signed_in_user(anon_client):
    assert anon_client.post("/library", json={"query": "dune", "open_library_key": "x"}).status_code == 401
    assert anon_client.delete("/library/1").status_code == 401


def test_a_book_open_library_lacks_can_be_typed_in(client):
    response = client.post("/library/custom", json={"book_name": " Family Recipes ", "author": "Rosa Reyes"})

    assert response.status_code == 201
    book = response.json()
    assert book["book_name"] == "Family Recipes"
    assert book["authors"] == ["Rosa Reyes"]
    assert book["custom"] is True
    assert client.get("/library").json() == [book]


def test_a_typed_in_book_needs_a_title_and_author(client):
    assert client.post("/library/custom", json={"book_name": "", "author": "Rosa"}).status_code == 422
    assert client.post("/library/custom", json={"book_name": "   ", "author": "Rosa"}).status_code == 422
    assert client.post("/library/custom", json={"book_name": "Recipes"}).status_code == 422


def test_a_book_moves_between_shelves(client, open_library):
    book = add(client, open_library).json()

    for progress in ["halfway", "done", "not_started"]:
        response = client.patch(f"/library/{book['id']}", json={"reading_progress": progress})
        assert response.status_code == 200
        assert response.json()["reading_progress"] == progress
    assert client.get("/library").json()[0]["reading_progress"] == "not_started"


def test_a_shelf_must_be_a_real_one(client, open_library):
    book = add(client, open_library).json()
    assert client.patch(f"/library/{book['id']}", json={"reading_progress": "skimmed"}).status_code == 422
    assert client.patch(f"/library/{book['id']}", json={}).status_code == 422


def test_other_peoples_books_cannot_be_moved(client, open_library, session):
    book = add(client, open_library).json()
    other = User(email="mover@example.com", email_verified=True)
    session.add(other)
    session.commit()
    session.refresh(other)

    with TestClient(main.app) as stranger:
        stranger.headers["Authorization"] = f"Bearer {tokens.create_access_token(other.id)}"
        assert stranger.patch(f"/library/{book['id']}", json={"reading_progress": "done"}).status_code == 404

    assert client.get("/library").json()[0]["reading_progress"] == "not_started"


# The book page's Save button adds a book someone already imported, with no search behind it.
def test_an_imported_book_can_be_added_without_a_search(client, open_library, session):
    add(client, open_library)
    client.delete(f"/library/{client.get('/library').json()[0]['id']}")

    response = client.post("/library", json={"open_library_key": DUNE["key"], "reading_progress": "not_started"})

    assert response.status_code == 201
    assert response.json()["book_name"] == "Dune"


def test_a_book_can_go_straight_onto_another_shelf(client, open_library):
    open_library.answers["dune"] = [DUNE]
    client.get("/books/search", params={"title": "dune"})
    response = client.post("/library", json={"query": "dune", "open_library_key": DUNE["key"], "reading_progress": "done"})
    assert response.json()["reading_progress"] == "done"


def test_a_book_nobody_imported_needs_a_search_first(client):
    assert client.post("/library", json={"open_library_key": "/works/OL1W"}).status_code == 404


def test_books_imported_from_audible_are_marked_digital(client, open_library, session, user):
    book = add(client, open_library).json()
    assert book["digital"] is False

    scan = Scan(id="s1", owner_id=user.id, source="audible", status="ready")
    session.add(scan)
    session.commit()
    session.add(ScanItem(scan_id=scan.id, position=0, title="Dune", bookshelf_entry_id=book["id"]))
    session.commit()

    assert client.get("/library").json()[0]["digital"] is True
