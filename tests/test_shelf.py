import pytest
from fastapi.testclient import TestClient
from sqlmodel import func, select

import main
from auth import tokens
from models import BookshelfEntry, CustomBook, User

DUNE = {
    "key": "/works/OL893414W",
    "title": "Dune",
    "author_key": ["OL79034A"],
    "author_name": ["Frank Herbert"],
    "cover_i": 11481354,
    "first_publish_year": 1965,
    "number_of_pages_median": 612,
}
GOOD_OMENS = {
    "key": "/works/OL1W",
    "title": "Good Omens",
    "author_key": ["OL25712A", "OL53305A"],
    "author_name": ["Terry Pratchett", "Neil Gaiman"],
}


@pytest.fixture(autouse=True)
def searchable(open_library):
    open_library.answers["dune"] = [DUNE]
    open_library.answers["good omens"] = [GOOD_OMENS]


def add(client, query, doc, **extra):
    client.get("/books/search", params={"title": query})
    return client.post("/shelf", json={"query": query, "open_library_key": doc["key"], **extra})


@pytest.fixture
def other_client(session):
    """A second signed-in user, sharing the app but not the shelf."""
    other = User(email="other@example.com", email_verified=True)
    session.add(other)
    session.commit()
    session.refresh(other)
    with TestClient(main.app) as client:
        client.headers["Authorization"] = f"Bearer {tokens.create_access_token(other.id)}"
        yield client


def test_a_new_shelf_is_empty(client):
    assert client.get("/shelf").json() == []


def test_adding_a_book_puts_it_on_the_shelf_with_its_details(client):
    response = add(client, "dune", DUNE)

    assert response.status_code == 201
    entry = response.json()
    assert entry["book_name"] == "Dune"
    assert entry["authors"] == ["Frank Herbert"]
    assert entry["page_count"] == 612
    assert entry["cover_url"].endswith("/11481354-M.jpg")
    assert entry["reading_progress"] == "not_started"
    assert entry["current_page"] is None
    assert client.get("/shelf").json() == [entry]


def test_authors_keep_their_order(client):
    entry = add(client, "good omens", GOOD_OMENS).json()
    assert entry["authors"] == ["Terry Pratchett", "Neil Gaiman"]
    assert entry["page_count"] is None
    assert entry["cover_url"] is None


def test_a_book_can_go_straight_onto_a_shelf_other_than_want_to_read(client):
    entry = add(client, "dune", DUNE, reading_progress="done").json()
    assert entry["reading_progress"] == "done"


# A double tap in the app must not create a second copy or reset progress.
def test_adding_the_same_book_twice_returns_the_existing_entry(client, session):
    first = add(client, "dune", DUNE).json()
    client.patch(f"/shelf/{first['id']}", json={"current_page": 40})

    again = add(client, "dune", DUNE, reading_progress="done")

    assert again.status_code == 200
    assert again.json()["id"] == first["id"]
    assert again.json()["current_page"] == 40
    assert again.json()["reading_progress"] == "not_started"
    assert session.exec(select(func.count()).select_from(BookshelfEntry)).one() == 1


def test_only_books_from_a_search_can_be_added(client):
    response = client.post("/shelf", json={"query": "dune", "open_library_key": DUNE["key"]})
    assert response.status_code == 404


def test_newest_books_come_first(client):
    add(client, "dune", DUNE)
    add(client, "good omens", GOOD_OMENS)
    assert [e["book_name"] for e in client.get("/shelf").json()] == ["Good Omens", "Dune"]


def test_progress_and_page_can_be_updated_separately(client):
    entry = add(client, "dune", DUNE).json()

    response = client.patch(f"/shelf/{entry['id']}", json={"reading_progress": "halfway"})
    assert response.json()["reading_progress"] == "halfway"

    response = client.patch(f"/shelf/{entry['id']}", json={"current_page": 311})
    assert response.json()["current_page"] == 311
    assert response.json()["reading_progress"] == "halfway"


def test_bad_updates_are_refused(client):
    entry = add(client, "dune", DUNE).json()
    url = f"/shelf/{entry['id']}"

    assert client.patch(url, json={"current_page": -1}).status_code == 422
    assert client.patch(url, json={"reading_progress": "skimmed"}).status_code == 422
    assert client.patch(url, json={"reading_progress": None}).status_code == 422


def test_a_page_can_be_cleared(client):
    entry = add(client, "dune", DUNE).json()
    client.patch(f"/shelf/{entry['id']}", json={"current_page": 10})

    response = client.patch(f"/shelf/{entry['id']}", json={"current_page": None})
    assert response.json()["current_page"] is None


def test_a_book_can_be_removed(client):
    entry = add(client, "dune", DUNE).json()

    assert client.delete(f"/shelf/{entry['id']}").status_code == 204
    assert client.get("/shelf").json() == []
    assert client.delete(f"/shelf/{entry['id']}").status_code == 404


def test_shelves_are_private(client, other_client):
    entry = add(client, "dune", DUNE).json()
    url = f"/shelf/{entry['id']}"

    assert other_client.get("/shelf").json() == []
    assert other_client.patch(url, json={"current_page": 1}).status_code == 404
    assert other_client.delete(url).status_code == 404
    assert client.get("/shelf").json()[0]["current_page"] is None


def test_two_readers_can_shelve_the_same_book(client, other_client):
    add(client, "dune", DUNE)
    assert add(other_client, "dune", DUNE).status_code == 201


def test_hand_entered_books_show_up_too(client, session, user):
    custom = CustomBook(book_name="Grandma's Recipes", author="Rosa Reyes", created_by_id=user.id)
    session.add(custom)
    session.commit()
    session.add(BookshelfEntry(owner_id=user.id, custom_book_id=custom.id))
    session.commit()

    [entry] = client.get("/shelf").json()
    assert entry["book_name"] == "Grandma's Recipes"
    assert entry["authors"] == ["Rosa Reyes"]
    assert entry["open_library_key"] is None


def test_the_shelf_needs_a_signed_in_user(anon_client):
    assert anon_client.get("/shelf").status_code == 401
    assert anon_client.post("/shelf", json={}).status_code == 401
