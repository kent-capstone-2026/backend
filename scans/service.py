"""The scan job itself: photos down from storage, the model reads them, Open Library is
asked about every book, the results are written back. Runs inside the worker.

Everything that touches the database or blob storage is synchronous and goes through
asyncio.to_thread, so the worker's event loop stays free for the model calls."""

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlmodel import Session, delete, select

import images
import storage
from database import engine
from models import BookshelfEntry, CustomBook, MatchState, Scan, ScanItem, ScanStatus, utcnow
from reading_progress import apply_synced
from scans import matching
from scans.extraction import Extractor, Photo, RoundInfo
from scans.schema import Extraction, ShelfBook
from settings import settings

log = logging.getLogger(__name__)


class ScanCancelled(Exception):
    """The user cancelled the scan while it was running."""


def as_utc(value: datetime) -> datetime:
    """A timestamp that comes back without a zone was stored as UTC."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# --- Loading --------------------------------------------------------------------------------


def load_photos(records: list[dict]) -> list[Photo]:
    photos = []
    for index, record in enumerate(records):
        original = storage.get_photo(record["pathname"])
        view = images.model_view(original)
        photos.append(Photo(index=index, original=original, view=view.data, view_width=view.width, view_height=view.height))
    return photos


# --- Progress -------------------------------------------------------------------------------


def heartbeat(scan_id: str, stats: dict | None = None) -> None:
    """Record that the job is alive, and notice a cancel. Called after every model round."""
    with Session(engine) as session:
        scan = session.get(Scan, scan_id)
        if scan is None or scan.status == ScanStatus.CANCELLED.value:
            raise ScanCancelled(scan_id)
        scan.heartbeat_at = utcnow()
        if stats:
            scan.stats = {**(scan.stats or {}), **stats}
        session.add(scan)
        session.commit()


def set_progress(scan_id: str, message: str | None) -> None:
    """Show the user what the worker is doing. Counts as a heartbeat; notices a cancel."""
    with Session(engine) as session:
        scan = session.get(Scan, scan_id)
        if scan is None or scan.status == ScanStatus.CANCELLED.value:
            raise ScanCancelled(scan_id)
        scan.progress = message
        scan.heartbeat_at = utcnow()
        session.add(scan)
        session.commit()


# --- Results --------------------------------------------------------------------------------


def _order(book: ShelfBook) -> tuple:
    return (book.out_of_frame, book.photo_index, book.shelf if book.shelf is not None else 10**6, book.position)


def save_extraction(scan_id: str, extraction: Extraction, stats: dict) -> None:
    """Keep the model's answer the moment it arrives. It is the expensive part of a scan:
    if anything after it fails and the scan is retried, the retry starts from here."""
    with Session(engine) as session:
        scan = session.get(Scan, scan_id)
        if scan is None or scan.status == ScanStatus.CANCELLED.value:
            raise ScanCancelled(scan_id)
        scan.raw_output = extraction.model_dump(mode="json")
        scan.stats = {**(scan.stats or {}), **stats}
        session.add(scan)
        session.commit()


def saved_extraction(scan: Scan) -> tuple[Extraction, dict] | None:
    """The model's answer from an earlier attempt at this scan, if it got that far."""
    if not scan.raw_output or "books" not in scan.raw_output:
        return None
    try:
        return Extraction.model_validate(scan.raw_output), dict(scan.stats or {})
    except ValueError:
        return None


def write_results(scan_id: str, extraction: Extraction, stats: dict) -> None:
    """Match every book and store the items; the scan becomes `ready`."""
    with Session(engine) as session:
        scan = session.get(Scan, scan_id)
        if scan is None or scan.status == ScanStatus.CANCELLED.value:
            raise ScanCancelled(scan_id)
        # A retried scan starts over: drop whatever an earlier attempt wrote.
        session.exec(delete(ScanItem).where(ScanItem.scan_id == scan_id))

        books = sorted(extraction.books, key=_order)
        for position, book in enumerate(books, start=1):
            if position == 1 or position % 5 == 0:
                scan.progress = f"Looking up book {position} of {len(books)} on Open Library"
                session.add(scan)
                session.commit()
            found = matching.match(book, session)
            session.add(ScanItem(
                scan_id=scan_id,
                position=position,
                photo_index=book.photo_index,
                shelf=book.shelf,
                title=book.title,
                authors=book.authors,
                raw_text=book.raw_text,
                confidence=book.confidence,
                source=book.source,
                kind=book.kind,
                isbn=book.isbn,
                notes=book.notes,
                out_of_frame=book.out_of_frame,
                external_id=book.external_id,
                progress_percent=book.progress_percent,
                finished=book.finished,
                candidates=found.candidates,
                selected_key=found.selected_key,
                match_score=found.score,
                match_state=found.state,
            ))

        scan.raw_output = extraction.model_dump(mode="json")
        scan.stats = {**(scan.stats or {}), **stats}
        scan.status = ScanStatus.READY.value
        scan.progress = None
        scan.error = None
        scan.finished_at = utcnow()
        session.add(scan)
        session.commit()


async def process_scan(scan_id: str, extractor: Extractor) -> None:
    """Run one claimed scan to completion. Raises ScanCancelled if the user cancelled."""
    started = time.monotonic()
    with Session(engine) as session:
        scan = session.get(Scan, scan_id)
        if scan is None:
            raise ScanCancelled(scan_id)
        records = list(scan.photos)
        source = scan.source
        owner_id = scan.owner_id
        earlier = saved_extraction(scan)
        if earlier is None:
            scan.model = extractor.model if source == "photos" else source
            session.add(scan)
            session.commit()

    if earlier is not None:
        # A previous attempt already paid for the model; only the matching is redone.
        extraction, stats = earlier
        log.info("scan %s: reusing the model's answer from attempt %s", scan_id, stats.get("attempt"))
    elif source == "audible":
        # No photos and no model: the user's Audible library is the list of books.
        from audible_link import import_library  # late import; audible_link imports this package

        await asyncio.to_thread(set_progress, scan_id, "Fetching your Audible library")
        extraction, stats = await asyncio.to_thread(import_library, owner_id)
        stats["seconds"] = round(time.monotonic() - started, 1)
        await asyncio.to_thread(save_extraction, scan_id, extraction, stats)
    else:
        await asyncio.to_thread(set_progress, scan_id, "Loading your photos")
        photos = await asyncio.to_thread(load_photos, records)
        await asyncio.to_thread(set_progress, scan_id, "Taking a first look at the shelf")

        async def on_round(info: RoundInfo) -> None:
            await asyncio.to_thread(heartbeat, scan_id, {**info.as_stats(), "seconds": round(time.monotonic() - started, 1)})

        async def on_progress(message: str) -> None:
            await asyncio.to_thread(set_progress, scan_id, message)

        extraction, stats = await extractor.extract(photos, on_round, on_progress)
        stats["seconds"] = round(time.monotonic() - started, 1)
        stats["model"] = extractor.model
        await asyncio.to_thread(save_extraction, scan_id, extraction, stats)

    await asyncio.to_thread(write_results, scan_id, extraction, stats)
    log.info("scan %s ready: %d books in %ss (%d rounds, %d crops)", scan_id, len(extraction.books), stats["seconds"], stats["rounds"], stats["crop_calls"])


# --- Photos ---------------------------------------------------------------------------------


def discard_photos(scan_id: str) -> None:
    """Delete the scan's photos from storage; safe to call more than once."""
    with Session(engine) as session:
        scan = session.get(Scan, scan_id)
        if scan is None:
            return
        if _delete_photo_files(scan):
            session.add(scan)
            session.commit()


def _delete_photo_files(scan: Scan) -> bool:
    """Remove the scan's photos from storage. False if storage refused (the caller then
    leaves the pathnames in place so a later pass can try again)."""
    pathnames = [p["pathname"] for p in scan.photos if p.get("pathname")]
    if not pathnames:
        return True
    try:
        storage.delete_photos(pathnames)
    except Exception:
        log.exception("could not delete photos of scan %s", scan.id)
        return False
    scan.photos = [{k: v for k, v in p.items() if k not in ("pathname", "url")} for p in scan.photos]
    return True


def delete_scan(session: Session, scan: Scan) -> bool:
    """Remove a scan entirely: photos, extracted books and the row. Books already added to
    the shelf stay; only the scan's own records go. False if the photos could not be deleted."""
    if not _delete_photo_files(scan):
        return False
    session.exec(delete(ScanItem).where(ScanItem.scan_id == scan.id))
    session.delete(scan)
    session.commit()
    return True


def expire_scan(session: Session, scan: Scan) -> bool:
    """A review nobody finished: drop its photos and books, keep a row that says so."""
    if not _delete_photo_files(scan):
        return False
    session.exec(delete(ScanItem).where(ScanItem.scan_id == scan.id))
    scan.status = ScanStatus.EXPIRED.value
    scan.progress = None
    scan.finished_at = utcnow()
    session.add(scan)
    session.commit()
    return True


FINISHED_STATUSES = (ScanStatus.FAILED.value, ScanStatus.CANCELLED.value, ScanStatus.EXPIRED.value)


def run_maintenance(session: Session) -> dict[str, int]:
    """Housekeeping the worker runs every hour. Unconfirmed scans older than the review
    window are expired, finished rows older than the history window are deleted, and the
    Open Library search cache is trimmed."""
    from books import delete_expired_searches  # local import: books.py is also imported by main.py

    now = utcnow()
    review_cutoff = now - timedelta(days=settings.scan_review_ttl_days)
    history_cutoff = now - timedelta(days=settings.scan_history_ttl_days)
    counts = {"expired": 0, "deleted": 0}

    waiting = session.exec(select(Scan).where(Scan.status.in_((ScanStatus.READY.value, ScanStatus.QUEUED.value)), Scan.confirmed_at.is_(None))).all()
    for scan in waiting:
        ended = scan.finished_at or scan.created_at
        if as_utc(ended) < review_cutoff and expire_scan(session, scan):
            counts["expired"] += 1

    finished = session.exec(select(Scan).where(Scan.status.in_(FINISHED_STATUSES))).all()
    for scan in finished:
        ended = scan.finished_at or scan.created_at
        if as_utc(ended) < history_cutoff and delete_scan(session, scan):
            counts["deleted"] += 1

    delete_expired_searches(session)
    return counts


# --- Review and confirm (called from the API) -------------------------------------------------


def rematch_item(session: Session, item: ScanItem) -> None:
    """Search Open Library again after the reviewer edited the title or authors."""
    book = ShelfBook(title=item.title, authors=item.authors, isbn=item.isbn)
    found = matching.match(book, session)
    item.candidates = found.candidates
    item.selected_key = found.selected_key
    item.match_score = found.score
    item.match_state = found.state


def select_candidate(item: ScanItem, key: str | None) -> bool:
    """Choose one of the item's candidates (or none). False if the key is not a candidate."""
    if key is None:
        item.selected_key = None
        item.match_state = MatchState.NOT_FOUND.value
        return True
    doc = next((d for d in item.candidates if d.get("key") == key), None)
    if doc is None:
        return False
    item.selected_key = key
    item.match_score = doc.get("score")
    item.match_state = MatchState.MATCHED.value
    return True


def carry_progress(scan: Scan, item: ScanItem, entry: BookshelfEntry) -> None:
    """A digital-library import knows how far the reader got; photos of a shelf don't."""
    if item.finished or item.progress_percent:
        apply_synced(entry, item.progress_percent, item.finished, scan.source)


def confirm_scan(session: Session, scan: Scan, item_ids: list[int] | None, add_unmatched_as_custom: bool) -> dict:
    """Add the reviewed books to the owner's shelf. Matched items become Book rows (imported
    from their chosen candidate) and unmatched ones CustomBook rows when asked.

    Done in a handful of multi-row statements and one commit: with a hosted database every
    statement is a network round trip, and adding a full shelf one book at a time takes
    close to a minute."""
    from books import import_books  # local import: books.py is also imported by main.py

    counts = {"added": 0, "already_owned": 0, "custom": 0, "skipped": 0}
    items = session.exec(select(ScanItem).where(ScanItem.scan_id == scan.id).order_by(ScanItem.position)).all()

    # Sort the items: which get a Book from Open Library, which become custom entries.
    matched: list[tuple[ScanItem, dict]] = []
    custom_items: list[ScanItem] = []
    for item in items:
        if item.removed or (item_ids is not None and item.id not in item_ids):
            counts["skipped"] += 1
        elif item.bookshelf_entry_id is not None:
            counts["already_owned"] += 1
        elif item.selected_key:
            doc = next((d for d in item.candidates if d.get("key") == item.selected_key), None)
            if doc is None:
                counts["skipped"] += 1
            else:
                matched.append((item, {k: v for k, v in doc.items() if k != "score"}))
        elif add_unmatched_as_custom:
            custom_items.append(item)
        else:
            counts["skipped"] += 1

    # Books: import every chosen candidate at once, then see which are already on the shelf.
    books = import_books(session, [doc for _, doc in matched])
    owned: dict[int, BookshelfEntry] = {}
    if books:
        rows = session.exec(select(BookshelfEntry).where(BookshelfEntry.owner_id == scan.owner_id, BookshelfEntry.book_id.in_([b.id for b in books.values()]))).all()
        owned = {e.book_id: e for e in rows}
    new_entries: list[tuple[ScanItem, BookshelfEntry]] = []
    seen_books: set[int] = set()
    for item, doc in matched:
        book = books[doc["key"]]
        if book.id in owned:
            counts["already_owned"] += 1
            item.bookshelf_entry_id = owned[book.id].id
            carry_progress(scan, item, owned[book.id])
        elif book.id in seen_books:
            # The same work twice in one scan (two copies): one shelf entry.
            counts["already_owned"] += 1
        else:
            seen_books.add(book.id)
            new_entries.append((item, BookshelfEntry(owner_id=scan.owner_id, book_id=book.id)))
            counts["added"] += 1

    # Custom books for the unmatched items, when asked.
    customs = [(item, CustomBook(book_name=item.title, author=", ".join(item.authors), created_by_id=scan.owner_id)) for item in custom_items]
    if customs:
        session.add_all([c for _, c in customs])
        session.flush()
        for item, custom in customs:
            new_entries.append((item, BookshelfEntry(owner_id=scan.owner_id, custom_book_id=custom.id)))
            counts["custom"] += 1

    for item, entry in new_entries:
        carry_progress(scan, item, entry)
    if new_entries:
        session.add_all([e for _, e in new_entries])
        session.flush()  # one multi-row INSERT ... RETURNING
        for item, entry in new_entries:
            item.bookshelf_entry_id = entry.id
    # Point the items at their entries; the ORM sends these updates as one batch.
    for item, _ in matched:
        session.add(item)
    for item in custom_items:
        session.add(item)

    scan.confirmed_at = utcnow()
    session.add(scan)
    session.commit()
    return counts


def stale_before() -> datetime:
    return utcnow() - timedelta(seconds=settings.scan_stale_seconds)
