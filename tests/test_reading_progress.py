"""Setting how far through a book you are by hand (PATCH /library/{id} with progress_percent).
How that combines with progress synced from Audible is in test_audible.py."""

from models import Book, BookshelfEntry, ReadingProgress
from tests.test_community import sign_in


def shelf_entry(session, user, progress=ReadingProgress.NOT_STARTED):
    book = Book(book_name="Piranesi", open_library_key="/works/OL20893680W")
    session.add(book)
    session.commit()
    entry = BookshelfEntry(owner_id=user.id, book_id=book.id, reading_progress=progress)
    session.add(entry)
    session.commit()
    session.refresh(entry)
    return entry


def test_a_percentage_sets_the_stage(client, user, session):
    entry = shelf_entry(session, user)
    for percent, stage in [(10, "just_started"), (50, "halfway"), (80, "almost_finished"), (100, "done"), (0, "not_started")]:
        body = client.patch(f"/library/{entry.id}", json={"progress_percent": percent}).json()
        assert (body["reading_progress"], body["progress_percent"], body["progress_source"]) == (stage, percent, "manual")
    assert client.patch(f"/library/{entry.id}", json={"progress_percent": 101}).status_code == 422
    assert client.patch(f"/library/{entry.id}", json={"progress_percent": -1}).status_code == 422


# Moving a book to another shelf keeps a percentage that still fits it and drops one that doesn't.
def test_moving_shelves_keeps_only_a_fitting_percentage(client, user, session):
    entry = shelf_entry(session, user)
    url = f"/library/{entry.id}"
    client.patch(url, json={"progress_percent": 60})

    assert client.patch(url, json={"reading_progress": "halfway"}).json()["progress_percent"] == 60
    moved = client.patch(url, json={"reading_progress": "just_started"}).json()
    assert moved["progress_percent"] is None and moved["progress_source"] == "manual"
    assert client.patch(url, json={"reading_progress": "done"}).json()["progress_percent"] == 100
    assert client.patch(url, json={"reading_progress": "not_started"}).json()["progress_percent"] is None


def test_clearing_the_percentage_keeps_the_stage(client, user, session):
    entry = shelf_entry(session, user)
    client.patch(f"/library/{entry.id}", json={"progress_percent": 60})
    cleared = client.patch(f"/library/{entry.id}", json={"progress_percent": None}).json()
    assert (cleared["reading_progress"], cleared["progress_percent"], cleared["progress_source"]) == ("halfway", None, None)


def test_nobody_else_can_set_your_progress(client, user, session):
    entry = shelf_entry(session, user)
    _, other = sign_in(session, "maya@example.com", "Maya")
    assert other.patch(f"/library/{entry.id}", json={"progress_percent": 50}).status_code == 404
    assert client.patch(f"/library/{entry.id}", json={}).status_code == 422
