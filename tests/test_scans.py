"""The scan flow end to end, with the model, Open Library and blob storage faked."""

import asyncio
from datetime import timedelta
from io import BytesIO

from PIL import Image
from sqlmodel import func, select

import models
import worker
from models import Author, Book, BookshelfEntry, CustomBook, Scan, ScanItem, ScanStatus, utcnow
from scans.extraction import RoundInfo
from scans.schema import Extraction, ShelfBook
from scans.service import ScanCancelled

DUNE = {"key": "/works/OL893414W", "title": "Dune", "author_key": ["OL79034A"], "author_name": ["Frank Herbert"], "cover_i": 11481354, "first_publish_year": 1965}
MESSIAH = {"key": "/works/OL893461W", "title": "Dune Messiah", "author_key": ["OL79034A"], "author_name": ["Frank Herbert"], "first_publish_year": 1969}
HOBBIT = {"key": "/works/OL262758W", "title": "The Hobbit", "author_key": ["OL26320A"], "author_name": ["J.R.R. Tolkien"], "cover_i": 1}


def jpeg(width=120, height=90, color="navy") -> bytes:
    out = BytesIO()
    Image.new("RGB", (width, height), color).save(out, "JPEG")
    return out.getvalue()


def upload(client, *photos):
    files = [("photos", (f"shelf{i}.jpg", data, "image/jpeg")) for i, data in enumerate(photos or (jpeg(),))]
    return client.post("/scans", files=files)


def count(session, model):
    return session.exec(select(func.count()).select_from(model)).one()


def response_text(client, scan_id):
    return client.get(f"/scans/{scan_id}").text


class FakeExtractor:
    """Plays the model: returns a fixed list, or runs a hook so a test can interfere mid-run."""

    model = "fake/vision"

    def __init__(self, books=None, before_round=None, error=None):
        self.books = books or []
        self.before_round = before_round
        self.error = error
        self.runs = 0

    async def extract(self, photos, on_round=None, on_progress=None):
        self.runs += 1
        self.photos = photos
        if self.before_round:
            self.before_round()
        if on_round:
            await on_round(RoundInfo(rounds=1, crop_calls=2, input_tokens=100, output_tokens=50, reasoning_tokens=10, cached_tokens=0, cache_write_tokens=0, cost=0.01, model=self.model, context_tokens=100))
        if self.error:
            raise self.error
        return Extraction(books=self.books), {"rounds": 1, "crop_calls": 2, "input_tokens": 100, "output_tokens": 50, "reasoning_tokens": 10, "cached_tokens": 0, "context_tokens": 100, "cost": 0.01, "nudges": 0, "crops": []}


def run_worker(scan_id, extractor):
    asyncio.run(worker.run_one(scan_id, extractor))


SHELF = [
    ShelfBook(title="Dune", authors=["Frank Herbert"], raw_text="DUNE FRANK HERBERT", confidence="high", shelf=1, position=1, kind="spine"),
    ShelfBook(title="The Hobbit", authors=["Tolkien"], raw_text="TOLKIEN THE HOBBIT", confidence="medium", shelf=1, position=2, kind="spine"),
    ShelfBook(title="Unknown Zine", authors=[], raw_text="ZINE", confidence="low", source="hidden", shelf=2, position=1),
]


# --- Upload -----------------------------------------------------------------------------------


def test_upload_queues_a_scan_and_stores_normalised_photos(client, session, photo_storage):
    response = upload(client, jpeg(300, 200))
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "queued"
    assert body["photos"] == [{"width": 300, "height": 200}]
    assert body["items"] == []

    stored = photo_storage.blobs
    assert list(stored) == [f"scans/1/{body['id']}/0.jpg"]
    assert Image.open(BytesIO(next(iter(stored.values())))).format == "JPEG"
    assert client.get(f"/scans/{body['id']}").json()["status"] == "queued"


def test_upload_rejects_things_that_are_not_photos(client):
    assert client.post("/scans", files=[("photos", ("notes.txt", b"hello", "text/plain"))]).status_code == 415
    assert client.post("/scans", files=[("photos", ("x.jpg", b"not really a jpeg", "image/jpeg"))]).status_code == 422
    too_many = [("photos", (f"{i}.jpg", jpeg(), "image/jpeg")) for i in range(7)]
    assert client.post("/scans", files=too_many).status_code == 422


def test_upload_needs_photo_storage(client, monkeypatch):
    import storage

    monkeypatch.setattr(storage, "configured", lambda: False)
    assert upload(client).status_code == 503


def test_scans_belong_to_their_owner(client, anon_client, session):
    scan_id = upload(client).json()["id"]
    other = __import__("models").User(email="other@example.com")
    session.add(other)
    session.commit()
    from auth import tokens

    anon_client.headers["Authorization"] = f"Bearer {tokens.create_access_token(other.id)}"
    assert anon_client.get(f"/scans/{scan_id}").status_code == 404
    assert anon_client.get("/scans").json() == []


# --- Worker -----------------------------------------------------------------------------------


def test_worker_claims_oldest_first_and_produces_matched_items(client, session, shelf_search):
    shelf_search.by_title["dune"] = [DUNE, MESSIAH]
    shelf_search.by_title["the hobbit"] = [HOBBIT]
    first = upload(client).json()["id"]
    second = upload(client).json()["id"]

    assert worker.claim("w1") == first
    assert worker.claim("w2") == second
    assert worker.claim("w3") is None
    claimed = session.get(Scan, first)
    assert claimed.status == "processing" and claimed.attempts == 1 and claimed.worker_id == "w1"

    extractor = FakeExtractor(SHELF)
    run_worker(first, extractor)
    assert len(extractor.photos) == 1 and extractor.photos[0].view_width == 120

    body = client.get(f"/scans/{first}").json()
    assert body["status"] == "ready"
    assert body["meter"]["crop_calls"] == 2 and body["meter"]["rounds"] == 1 and body["meter"]["seconds"] >= 0
    # Cost, cumulative token counts and the model name never reach the client.
    assert "stats" not in body and "cost" not in response_text(client, first) and "fake/vision" not in response_text(client, first)
    titles = [(i["title"], i["match_state"], i["selected_key"]) for i in body["items"]]
    assert titles == [
        ("Dune", "matched", DUNE["key"]),
        ("The Hobbit", "matched", HOBBIT["key"]),
        ("Unknown Zine", "not_found", None),
    ]
    dune = body["items"][0]
    assert [c["open_library_key"] for c in dune["candidates"]] == [DUNE["key"], MESSIAH["key"]]
    assert dune["candidates"][0]["cover_url"].endswith("11481354-M.jpg")
    assert dune["candidates"][0]["score"] > dune["candidates"][1]["score"]
    assert body["items"][2]["source"] == "hidden"
    summaries = {s["id"]: s for s in client.get("/scans").json()}
    assert summaries[first]["item_count"] == 3 and summaries[first]["status"] == "ready"
    assert summaries[second]["item_count"] == 0 and summaries[second]["status"] == "processing"


def test_cancelling_a_queued_scan_deletes_its_photos_and_hides_it_from_workers(client, photo_storage):
    scan_id = upload(client).json()["id"]
    body = client.post(f"/scans/{scan_id}/cancel").json()
    assert body["status"] == "cancelled"
    assert photo_storage.blobs == {} and len(photo_storage.deleted) == 1
    assert worker.claim("w1") is None
    # Cancelling again is harmless.
    assert client.post(f"/scans/{scan_id}/cancel").json()["status"] == "cancelled"


def test_cancelling_a_running_scan_is_noticed_at_the_next_heartbeat(client, session, photo_storage):
    scan_id = upload(client).json()["id"]
    assert worker.claim("w1") == scan_id

    def cancel_from_the_app():
        assert client.post(f"/scans/{scan_id}/cancel").json()["status"] == "cancelled"
        # The running job does not delete photos until it notices.
        assert photo_storage.blobs

    extractor = FakeExtractor(SHELF, before_round=cancel_from_the_app)
    run_worker(scan_id, extractor)

    scan = session.get(Scan, scan_id)
    assert scan.status == "cancelled"
    assert photo_storage.blobs == {}
    assert count(session, ScanItem) == 0


def test_a_crashing_scan_is_retried_then_failed(client, session):
    scan_id = upload(client).json()["id"]
    for attempt in (1, 2, 3):
        assert worker.claim("w1") == scan_id
        run_worker(scan_id, FakeExtractor(error=RuntimeError("provider down")))
        scan = session.get(Scan, scan_id)
        session.refresh(scan)
        assert scan.attempts == attempt
        assert scan.error == "RuntimeError: provider down"
        assert scan.status == ("failed" if attempt == 3 else "queued")
    assert worker.claim("w1") is None
    assert client.get(f"/scans/{scan_id}").json()["error"] == "RuntimeError: provider down"


def test_startup_requeues_everything_a_previous_run_left_processing(client, session):
    scan_id = upload(client).json()["id"]
    worker.claim("old-worker")
    assert worker.requeue_abandoned(only_stale=False) == 1
    scan = session.get(Scan, scan_id)
    assert scan.status == "queued" and scan.worker_id is None


def test_only_stale_heartbeats_are_requeued_while_running(client, session):
    fresh = upload(client).json()["id"]
    stale = upload(client).json()["id"]
    worker.claim("w1")
    worker.claim("w1")
    row = session.get(Scan, stale)
    row.heartbeat_at = utcnow() - timedelta(hours=1)
    session.add(row)
    session.commit()

    assert worker.requeue_abandoned(only_stale=True) == 1
    assert session.get(Scan, stale).status == "queued"
    assert session.get(Scan, fresh).status == "processing"


def test_a_worker_shutting_down_requeues_its_scan(client, session):
    scan_id = upload(client).json()["id"]
    worker.claim("w1")
    worker.requeue(scan_id)
    assert session.get(Scan, scan_id).status == "queued"
    # But never a scan the user cancelled meanwhile.
    client.post(f"/scans/{scan_id}/cancel")
    worker.requeue(scan_id)
    assert session.get(Scan, scan_id).status == "cancelled"


# --- Review -----------------------------------------------------------------------------------


def ready_scan(client, shelf_search, books=SHELF):
    shelf_search.by_title["dune"] = [DUNE, MESSIAH]
    shelf_search.by_title["the hobbit"] = [HOBBIT]
    scan_id = upload(client).json()["id"]
    worker.claim("w1")
    run_worker(scan_id, FakeExtractor(books))
    return client.get(f"/scans/{scan_id}").json()


def test_editing_the_title_searches_again(client, shelf_search):
    scan = ready_scan(client, shelf_search)
    zine = scan["items"][2]
    assert zine["candidates"] == []

    shelf_search.by_title["dune messiah"] = [MESSIAH]
    body = client.patch(f"/scans/{scan['id']}/items/{zine['id']}", json={"title": "Dune Messiah", "authors": ["Frank Herbert"]}).json()
    assert body["title"] == "Dune Messiah"
    assert body["match_state"] == "matched" and body["selected_key"] == MESSIAH["key"]
    assert ("candidates", "Dune Messiah", "Frank Herbert") in shelf_search.calls


def test_choosing_a_candidate_and_removing_an_item(client, shelf_search):
    scan = ready_scan(client, shelf_search)
    dune = scan["items"][0]
    url = f"/scans/{scan['id']}/items/{dune['id']}"

    body = client.patch(url, json={"choose": True, "selected_key": MESSIAH["key"]}).json()
    assert body["selected_key"] == MESSIAH["key"] and body["match_state"] == "matched"

    body = client.patch(url, json={"choose": True, "selected_key": None}).json()
    assert body["selected_key"] is None and body["match_state"] == "not_found"

    assert client.patch(url, json={"choose": True, "selected_key": "/works/OL0W"}).status_code == 422
    assert client.patch(url, json={"removed": True}).json()["removed"] is True
    assert client.patch(f"/scans/{scan['id']}/items/999999", json={"removed": True}).status_code == 404


def test_review_needs_a_ready_scan(client):
    scan_id = upload(client).json()["id"]
    assert client.patch(f"/scans/{scan_id}/items/1", json={"removed": True}).status_code == 409
    assert client.post(f"/scans/{scan_id}/confirm", json={}).status_code == 409


# --- Confirm ----------------------------------------------------------------------------------


def test_confirming_adds_matched_books_to_the_shelf_and_deletes_the_photos(client, session, shelf_search, photo_storage):
    scan = ready_scan(client, shelf_search)
    assert photo_storage.blobs

    body = client.post(f"/scans/{scan['id']}/confirm", json={}).json()
    assert body == {"added": 2, "already_owned": 0, "custom": 0, "skipped": 1}
    assert count(session, BookshelfEntry) == 2
    assert count(session, Book) == 2
    assert count(session, CustomBook) == 0
    assert photo_storage.blobs == {}
    assert client.get(f"/scans/{scan['id']}").json()["confirmed_at"] is not None

    library = client.get("/library").json()
    assert sorted(b["book_name"] for b in library) == ["Dune", "The Hobbit"]
    dune = next(b for b in library if b["book_name"] == "Dune")
    assert dune["authors"] == ["Frank Herbert"] and dune["custom"] is False and dune["cover_url"].endswith("-M.jpg")

    # Confirming twice does not add the books twice.
    again = client.post(f"/scans/{scan['id']}/confirm", json={}).json()
    assert again["added"] == 0 and again["already_owned"] == 2
    assert count(session, BookshelfEntry) == 2


def test_unmatched_books_become_custom_entries_when_asked(client, session, shelf_search):
    scan = ready_scan(client, shelf_search)
    zine = scan["items"][2]
    body = client.post(f"/scans/{scan['id']}/confirm", json={"item_ids": [zine["id"]], "add_unmatched_as_custom": True}).json()
    assert body == {"added": 0, "already_owned": 0, "custom": 1, "skipped": 2}
    custom = session.exec(select(CustomBook)).one()
    assert custom.book_name == "Unknown Zine"
    library = client.get("/library").json()
    assert [(b["book_name"], b["custom"]) for b in library] == [("Unknown Zine", True)]


def test_removed_items_are_not_added(client, session, shelf_search):
    scan = ready_scan(client, shelf_search)
    dune = scan["items"][0]
    client.patch(f"/scans/{scan['id']}/items/{dune['id']}", json={"removed": True})
    body = client.post(f"/scans/{scan['id']}/confirm", json={}).json()
    assert body["added"] == 1 and body["skipped"] == 2
    assert [b["book_name"] for b in client.get("/library").json()] == ["The Hobbit"]


def test_a_book_already_on_the_shelf_is_reported_not_duplicated(client, session, user, shelf_search):
    scan = ready_scan(client, shelf_search)
    other = ready_scan(client, shelf_search)
    assert client.post(f"/scans/{scan['id']}/confirm", json={}).json()["added"] == 2
    assert client.post(f"/scans/{other['id']}/confirm", json={}).json() == {"added": 0, "already_owned": 2, "custom": 0, "skipped": 1}
    assert count(session, BookshelfEntry) == 2


# --- Waiting: queue position, readers online, progress ------------------------------------------


def test_queued_scans_know_their_place_in_line_and_whether_anyone_is_reading(client, session):
    first = upload(client).json()["id"]
    second = upload(client).json()["id"]
    assert client.get(f"/scans/{first}").json()["queue_position"] == 1
    body = client.get(f"/scans/{second}").json()
    assert body["queue_position"] == 2 and body["readers_online"] == 0

    worker.announce("w1", "fake/vision", slots=3, running=0)
    assert client.get(f"/scans/{second}").json()["readers_online"] == 1
    assert client.get("/health").json()["readers_online"] == 1

    # The one ahead gets taken: we move up.
    assert worker.claim("w1") == first
    assert client.get(f"/scans/{second}").json()["queue_position"] == 1
    assert client.get(f"/scans/{first}").json()["queue_position"] is None

    worker.retire("w1")
    assert client.get(f"/scans/{second}").json()["readers_online"] == 0


def test_silent_workers_are_not_counted(client, session):
    scan_id = upload(client).json()["id"]
    worker.announce("old", "fake/vision", slots=1, running=0)
    row = session.get(models.WorkerStatus, "old")
    row.last_seen_at = utcnow() - timedelta(minutes=2)
    session.add(row)
    session.commit()
    assert client.get(f"/scans/{scan_id}").json()["readers_online"] == 0
    # A live worker's announcement also forgets the long-dead one.
    worker.announce("new", "fake/vision", slots=1, running=1)
    row.last_seen_at = utcnow() - timedelta(minutes=10)
    session.add(row)
    session.commit()
    worker.announce("new", "fake/vision", slots=1, running=1)
    assert session.get(models.WorkerStatus, "old") is None


def test_progress_is_shown_while_processing_and_cleared_after(client, session, shelf_search):
    scan_id = upload(client).json()["id"]
    seen: list[str | None] = []

    class ChattyExtractor(FakeExtractor):
        async def extract(self, photos, on_round=None, on_progress=None):
            seen.append(client.get(f"/scans/{scan_id}").json()["progress"])
            await on_progress("Reading shelf 1 of 2")
            seen.append(client.get(f"/scans/{scan_id}").json()["progress"])
            return await super().extract(photos, on_round)

    worker.claim("w1")
    body = client.get(f"/scans/{scan_id}").json()
    assert body["progress"] == "Starting" and body["started_at"] is not None
    run_worker(scan_id, ChattyExtractor(SHELF))
    assert seen == ["Taking a first look at the shelf", "Reading shelf 1 of 2"]
    body = client.get(f"/scans/{scan_id}").json()
    assert body["status"] == "ready" and body["progress"] is None and body["queue_position"] is None


def test_a_progress_update_notices_a_cancel(client, session, photo_storage):
    scan_id = upload(client).json()["id"]
    worker.claim("w1")

    class CancelledMidway(FakeExtractor):
        async def extract(self, photos, on_round=None, on_progress=None):
            client.post(f"/scans/{scan_id}/cancel")
            await on_progress("Reading shelf 2")  # raises ScanCancelled through the service
            raise AssertionError("should not get here")

    run_worker(scan_id, CancelledMidway())
    assert session.get(Scan, scan_id).status == "cancelled"
    assert photo_storage.blobs == {}


def test_a_retry_reuses_the_models_answer_instead_of_paying_for_it_again(client, session, shelf_search, monkeypatch):
    from scans import matching as matching_module

    shelf_search.by_title["dune"] = [DUNE]
    scan_id = upload(client).json()["id"]

    # First attempt: the model answers, then matching blows up.
    def explode(book, session=None):
        raise RuntimeError("open library melted")

    monkeypatch.setattr(matching_module, "match", explode)
    assert worker.claim("w1") == scan_id
    first = FakeExtractor(SHELF)
    run_worker(scan_id, first)
    scan = session.get(Scan, scan_id)
    session.refresh(scan)
    assert scan.status == "queued" and first.runs == 1
    assert [b["title"] for b in scan.raw_output["books"]] == [b.title for b in SHELF]
    assert scan.stats["crop_calls"] == 2 and scan.stats["cost"] == 0.01

    # Second attempt: matching works again and the model is not called.
    monkeypatch.undo()
    shelf_search.by_title["dune"] = [DUNE]
    assert worker.claim("w1") == scan_id
    second = FakeExtractor(error=AssertionError("the model must not run again"))
    run_worker(scan_id, second)
    body = client.get(f"/scans/{scan_id}").json()
    assert body["status"] == "ready" and second.runs == 0
    assert [i["title"] for i in body["items"]] == [b.title for b in SHELF]
    assert body["meter"]["crop_calls"] == 2


# --- Expiry and deletion -----------------------------------------------------------------------


def age(session, scan_id, days, field="finished_at"):
    scan = session.get(Scan, scan_id)
    setattr(scan, field, utcnow() - timedelta(days=days))
    session.add(scan)
    session.commit()


def test_unconfirmed_scans_expire_after_the_review_window(client, session, shelf_search, photo_storage):
    from scans.service import run_maintenance

    old = ready_scan(client, shelf_search)["id"]
    fresh = ready_scan(client, shelf_search)["id"]
    confirmed = ready_scan(client, shelf_search)["id"]
    client.post(f"/scans/{confirmed}/confirm", json={})
    never_picked_up = upload(client).json()["id"]
    age(session, old, 8)
    age(session, confirmed, 8)
    age(session, never_picked_up, 8, field="created_at")
    assert len(photo_storage.blobs) == 3  # old, fresh, never_picked_up (confirm deleted its own)

    counts = run_maintenance(session)
    assert counts == {"expired": 2, "deleted": 0}
    assert client.get(f"/scans/{old}").json()["status"] == "expired"
    assert client.get(f"/scans/{old}").json()["items"] == []
    assert client.get(f"/scans/{never_picked_up}").json()["status"] == "expired"
    assert client.get(f"/scans/{fresh}").json()["status"] == "ready"
    assert client.get(f"/scans/{confirmed}").json()["status"] == "ready"
    assert len(photo_storage.blobs) == 1  # only the fresh scan still has its photo
    assert count(session, ScanItem) == 2 * len(SHELF)  # fresh and confirmed keep their books
    # Expired scans are not claimed by workers.
    assert worker.claim("w1") is None


def test_old_finished_rows_are_removed_and_the_search_cache_trimmed(client, session, shelf_search, monkeypatch):
    import books
    from scans.service import run_maintenance

    cancelled = upload(client).json()["id"]
    client.post(f"/scans/{cancelled}/cancel")
    age(session, cancelled, 31)
    recent = upload(client).json()["id"]
    client.post(f"/scans/{recent}/cancel")
    trimmed = []
    monkeypatch.setattr(books, "delete_expired_searches", lambda s: trimmed.append(True))

    counts = run_maintenance(session)
    assert counts == {"expired": 0, "deleted": 1}
    assert client.get(f"/scans/{cancelled}").status_code == 404
    assert client.get(f"/scans/{recent}").json()["status"] == "cancelled"
    assert trimmed == [True]


def test_deleting_a_scan_removes_its_photos_books_and_row(client, session, shelf_search, photo_storage):
    scan = ready_scan(client, shelf_search)
    assert photo_storage.blobs
    assert client.delete(f"/scans/{scan['id']}").status_code == 204
    assert client.get(f"/scans/{scan['id']}").status_code == 404
    assert photo_storage.blobs == {} and count(session, ScanItem) == 0
    assert client.get("/scans").json() == []


def test_deleting_a_confirmed_scan_keeps_the_books_on_the_shelf(client, session, shelf_search):
    scan = ready_scan(client, shelf_search)
    client.post(f"/scans/{scan['id']}/confirm", json={})
    assert client.delete(f"/scans/{scan['id']}").status_code == 204
    assert count(session, BookshelfEntry) == 2
    assert len(client.get("/library").json()) == 2


def test_a_running_scan_cannot_be_deleted_until_cancelled(client, session):
    scan_id = upload(client).json()["id"]
    worker.claim("w1")
    assert client.delete(f"/scans/{scan_id}").status_code == 409
    client.post(f"/scans/{scan_id}/cancel")
    assert client.delete(f"/scans/{scan_id}").status_code == 204


def test_deleting_someone_elses_scan_is_a_404(client, anon_client, session):
    scan_id = upload(client).json()["id"]
    other = models.User(email="other2@example.com")
    session.add(other)
    session.commit()
    from auth import tokens

    anon_client.headers["Authorization"] = f"Bearer {tokens.create_access_token(other.id)}"
    assert anon_client.delete(f"/scans/{scan_id}").status_code == 404


def test_confirming_a_full_shelf_takes_a_handful_of_statements(client, session, shelf_search):
    """Every statement is a round trip to the hosted database; a big shelf must not cost
    several per book. 87 books with 20 distinct authors: a handful of lookups, not hundreds."""
    from sqlalchemy import event

    import database

    books = []
    for i in range(87):
        key = f"/works/OLPERF{i}W"
        shelf_search.by_title[f"perf book {i}"] = [{"key": key, "title": f"Perf Book {i}", "author_key": [f"OLPERFA{i % 20}"], "author_name": [f"Author {i % 20}"], "first_publish_year": 2000}]
        books.append(ShelfBook(title=f"Perf Book {i}", authors=[f"Author {i % 20}"], confidence="high", shelf=1, position=i + 1))
    scan = ready_scan(client, shelf_search, books)
    assert all(i["match_state"] == "matched" for i in scan["items"])

    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", record)
    try:
        body = client.post(f"/scans/{scan['id']}/confirm", json={}).json()
    finally:
        event.remove(database.engine, "before_cursor_execute", record)
    assert body["added"] == 87
    assert count(session, BookshelfEntry) == 87 and count(session, Book) == 87 and count(session, Author) == 20
    # Postgres batches the inserts into a few multi-row statements (11 in total, measured on
    # Neon); SQLite inserts row by row, so count the lookups, which the old per-book code
    # issued three of for every book.
    selects = [st for st in statements if st.lstrip().upper().startswith("SELECT")]
    assert len(selects) <= 10, f"{len(selects)} SELECTs: {selects[:8]}"
    # Reading the shelf back, and listing scans, must not cost a query per row either.
    statements.clear()
    event.listen(database.engine, "before_cursor_execute", record)
    try:
        library = client.get("/library").json()
        summaries = client.get("/scans").json()
    finally:
        event.remove(database.engine, "before_cursor_execute", record)
    assert len(library) == 87 and sorted({a for b in library for a in b["authors"]}) == sorted({f"Author {i}" for i in range(20)})
    assert summaries[0]["item_count"] == 87
    selects = [st for st in statements if st.lstrip().upper().startswith("SELECT")]
    assert len(selects) <= 8, f"{len(selects)} SELECTs: {selects[:8]}"


def test_deleting_the_library_empties_the_shelf_but_keeps_shared_books(client, anon_client, session, shelf_search):
    scan = ready_scan(client, shelf_search)
    client.post(f"/scans/{scan['id']}/confirm", json={"add_unmatched_as_custom": True})
    assert len(client.get("/library").json()) == 3
    # Another user's shelf must be untouched.
    other = models.User(email="other3@example.com")
    session.add(other)
    session.commit()
    other_book = session.exec(select(Book)).first()
    session.add(BookshelfEntry(owner_id=other.id, book_id=other_book.id))
    session.commit()

    assert client.delete("/library").json() == {"removed": 3}
    assert client.get("/library").json() == []
    assert count(session, Book) == 2 and count(session, Author) == 2  # shared imports stay
    assert count(session, CustomBook) == 0
    assert count(session, BookshelfEntry) == 1  # the other user's
    # The scan's items no longer claim to be on the shelf, so it can be confirmed again.
    assert all(not i["added_to_shelf"] for i in client.get(f"/scans/{scan['id']}").json()["items"])
    assert client.post(f"/scans/{scan['id']}/confirm", json={}).json()["added"] == 2
    assert client.delete("/library").json() == {"removed": 2}
    assert client.delete("/library").json() == {"removed": 0}
