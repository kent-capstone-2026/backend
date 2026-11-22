"""The scan API: upload photos, poll, review, confirm.

    POST   /scans                      photos in, a queued scan out (202)
    POST   /scans/barcode              barcode photos in, a ready scan out (201)
    GET    /scans                      the user's recent scans
    GET    /scans/{id}                 status, items and candidates; polled by the app
    POST   /scans/{id}/cancel          queued or processing -> cancelled
    PATCH  /scans/{id}/items/{item}    edit text (re-searches), pick a candidate, remove
    POST   /scans/{id}/confirm         add the reviewed books to the shelf

The API never runs the model; worker.py does. Auth is enforced by the middleware."""

import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import Session, select

import images
import storage
from auth.deps import CurrentUser
from database import get_session
from models import Scan, ScanItem, ScanStatus, WorkerStatus
from open_library import cover_url
from scans import barcodes, service
from settings import settings

log = logging.getLogger(__name__)
router = APIRouter(prefix="/scans", tags=["scans"])

OPEN_STATUSES = {ScanStatus.QUEUED.value, ScanStatus.PROCESSING.value}
# A worker announces itself every 10 s; silence this long means it is gone.
READER_TIMEOUT_SECONDS = 30


class CandidateOut(BaseModel):
    open_library_key: str
    book_name: str
    authors: list[str]
    first_publish_year: int | None
    cover_url: str | None
    score: int | None


class ScanItemOut(BaseModel):
    id: int
    position: int
    photo_index: int
    shelf: int | None
    title: str
    authors: list[str]
    raw_text: str | None
    confidence: str
    source: str
    kind: str | None
    isbn: str | None
    notes: str | None
    out_of_frame: bool
    match_state: str
    match_score: int | None
    selected_key: str | None
    candidates: list[CandidateOut]
    removed: bool
    added_to_shelf: bool


class PhotoOut(BaseModel):
    width: int
    height: int


class MeterOut(BaseModel):
    """What the app may show while a scan runs. Deliberately not the scan's full `stats`:
    cost, cumulative token counts and the model name stay on the server."""

    rounds: int
    crop_calls: int
    # Tokens in the conversation the model read in its latest round.
    context_tokens: int
    seconds: float


def meter_out(stats: dict | None) -> MeterOut | None:
    if not stats or not stats.get("rounds"):
        return None  # nothing to meter: no model ran (an Audible import, or not started)
    return MeterOut(
        rounds=int(stats.get("rounds") or 0),
        crop_calls=int(stats.get("crop_calls") or 0),
        context_tokens=int(stats.get("context_tokens") or 0),
        seconds=float(stats.get("seconds") or 0),
    )


class ScanOut(BaseModel):
    id: str
    status: str
    # "photos" (a shelf read by the vision model) or "audible" (an imported library).
    source: str
    photos: list[PhotoOut]
    error: str | None
    # What the worker is doing right now, while processing.
    progress: str | None
    # 1 = next to be read; only while queued.
    queue_position: int | None
    # Worker processes alive right now; 0 means nothing will move until one starts.
    readers_online: int
    meter: MeterOut | None
    created_at: datetime
    # When the current attempt began; the app shows a live clock from it while processing.
    started_at: datetime | None
    finished_at: datetime | None
    confirmed_at: datetime | None
    items: list[ScanItemOut]


class ScanSummaryOut(BaseModel):
    id: str
    status: str
    source: str
    photo_count: int
    item_count: int
    created_at: datetime
    confirmed_at: datetime | None


class ItemPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    authors: list[str] | None = None
    # Present (even as null) to choose a candidate; absent to leave the choice alone.
    selected_key: str | None = None
    choose: bool = False
    removed: bool | None = None


class ConfirmRequest(BaseModel):
    # Items to add; everything not removed when omitted.
    item_ids: list[int] | None = None
    # Also add books without an Open Library match as custom entries.
    add_unmatched_as_custom: bool = False


class ConfirmOut(BaseModel):
    added: int
    already_owned: int
    custom: int
    skipped: int


def candidate_out(doc: dict) -> CandidateOut:
    return CandidateOut(
        open_library_key=doc["key"],
        book_name=doc.get("title", ""),
        authors=doc.get("author_name", []),
        first_publish_year=doc.get("first_publish_year"),
        cover_url=cover_url(doc["cover_i"]) if doc.get("cover_i") else None,
        score=doc.get("score"),
    )


def item_out(item: ScanItem) -> ScanItemOut:
    return ScanItemOut(
        id=item.id,
        position=item.position,
        photo_index=item.photo_index,
        shelf=item.shelf,
        title=item.title,
        authors=item.authors,
        raw_text=item.raw_text,
        confidence=item.confidence,
        source=item.source,
        kind=item.kind,
        isbn=item.isbn,
        notes=item.notes,
        out_of_frame=item.out_of_frame,
        match_state=item.match_state,
        match_score=item.match_score,
        selected_key=item.selected_key,
        candidates=[candidate_out(d) for d in item.candidates if d.get("key")],
        removed=item.removed,
        added_to_shelf=item.bookshelf_entry_id is not None,
    )


def readers_online(session: Session) -> int:
    cutoff = service.utcnow().timestamp() - READER_TIMEOUT_SECONDS
    return sum(1 for w in session.exec(select(WorkerStatus)).all() if service.as_utc(w.last_seen_at).timestamp() >= cutoff)


def queue_position(session: Session, scan: Scan) -> int | None:
    if scan.status != ScanStatus.QUEUED.value:
        return None
    ahead = session.exec(select(Scan.id).where(Scan.status == ScanStatus.QUEUED.value, Scan.created_at < scan.created_at)).all()
    return len(ahead) + 1


def scan_out(session: Session, scan: Scan) -> ScanOut:
    items = session.exec(select(ScanItem).where(ScanItem.scan_id == scan.id).order_by(ScanItem.position)).all()
    return ScanOut(
        id=scan.id,
        status=scan.status,
        source=scan.source,
        photos=[PhotoOut(width=p.get("width", 0), height=p.get("height", 0)) for p in scan.photos],
        error=scan.error,
        progress=scan.progress if scan.status == ScanStatus.PROCESSING.value else None,
        queue_position=queue_position(session, scan),
        readers_online=readers_online(session) if scan.status in OPEN_STATUSES else 0,
        meter=meter_out(scan.stats),
        created_at=scan.created_at,
        started_at=scan.started_at,
        finished_at=scan.finished_at,
        confirmed_at=scan.confirmed_at,
        items=[item_out(i) for i in items],
    )


def owned_scan(session: Session, scan_id: str, user_id: uuid.UUID) -> Scan:
    scan = session.get(Scan, scan_id)
    if scan is None or scan.owner_id != user_id:
        raise HTTPException(404, "Scan not found")
    return scan


@router.post("", status_code=202)
def create_scan(user: CurrentUser, photos: list[UploadFile] = File(...), session: Session = Depends(get_session)) -> ScanOut:
    if not photos:
        raise HTTPException(422, "Add at least one photo")
    if len(photos) > settings.scan_max_photos:
        raise HTTPException(422, f"At most {settings.scan_max_photos} photos per scan")
    if not storage.configured():
        raise HTTPException(503, "Photo storage is not configured")

    limit = settings.scan_max_upload_mb * 1024 * 1024
    scan_id = uuid.uuid4().hex
    stored: list[dict] = []
    try:
        for index, upload in enumerate(photos):
            if upload.content_type not in images.ACCEPTED_CONTENT_TYPES:
                raise HTTPException(415, "Photos must be JPEG, PNG, WebP or HEIC")
            data = upload.file.read(limit + 1)
            if len(data) > limit:
                raise HTTPException(413, f"Each photo must be under {settings.scan_max_upload_mb} MB")
            try:
                photo = images.normalize_upload(data)
            except images.BadImage as e:
                raise HTTPException(422, str(e))
            pathname = f"scans/{user.id}/{scan_id}/{index}.jpg"
            url = storage.put_photo(pathname, photo.data)
            stored.append({"pathname": pathname, "url": url, "width": photo.width, "height": photo.height})
    except Exception:
        # Don't leave half a scan's photos behind.
        if stored:
            try:
                storage.delete_photos([p["pathname"] for p in stored])
            except Exception:
                log.exception("could not clean up photos of aborted scan %s", scan_id)
        raise

    scan = Scan(id=scan_id, owner_id=user.id, photos=stored)
    session.add(scan)
    session.commit()
    session.refresh(scan)
    return scan_out(session, scan)


@router.post("/barcode", status_code=201)
def create_barcode_scan(user: CurrentUser, photos: list[UploadFile] = File(...), session: Session = Depends(get_session)) -> ScanOut:
    """Read the ISBN barcodes in the photos right now; the scan comes back `ready` for review.
    Nothing is stored but the books found: no photo storage or worker is needed."""
    if not photos:
        raise HTTPException(422, "Add at least one photo")
    if len(photos) > settings.scan_max_photos:
        raise HTTPException(422, f"At most {settings.scan_max_photos} photos per scan")

    limit = settings.scan_max_upload_mb * 1024 * 1024
    found: list[tuple[int, str]] = []
    seen: set[str] = set()
    for index, upload in enumerate(photos):
        if upload.content_type not in images.ACCEPTED_CONTENT_TYPES:
            raise HTTPException(415, "Photos must be JPEG, PNG, WebP or HEIC")
        data = upload.file.read(limit + 1)
        if len(data) > limit:
            raise HTTPException(413, f"Each photo must be under {settings.scan_max_upload_mb} MB")
        try:
            isbns = barcodes.read_isbns(data)
        except images.BadImage as e:
            raise HTTPException(422, str(e))
        except barcodes.ReaderUnavailable as e:
            raise HTTPException(503, str(e))
        for isbn in isbns:
            if isbn not in seen:
                seen.add(isbn)
                found.append((index, isbn))

    if not found:
        raise HTTPException(422, "No book barcodes were found. Fill the frame with the barcode on the back cover and try again.")
    scan = barcodes.create_scan(session, user.id, uuid.uuid4().hex, found)
    return scan_out(session, scan)


@router.get("")
def list_scans(user: CurrentUser, session: Session = Depends(get_session)) -> list[ScanSummaryOut]:
    scans = session.exec(select(Scan).where(Scan.owner_id == user.id).order_by(Scan.created_at.desc()).limit(20)).all()
    counts: dict[str, int] = {}
    if scans:
        # One grouped count instead of a query per scan.
        rows = session.exec(select(ScanItem.scan_id, func.count()).where(ScanItem.scan_id.in_([s.id for s in scans])).group_by(ScanItem.scan_id)).all()
        counts = {scan_id: n for scan_id, n in rows}
    return [
        ScanSummaryOut(id=scan.id, status=scan.status, source=scan.source, photo_count=len(scan.photos), item_count=counts.get(scan.id, 0), created_at=scan.created_at, confirmed_at=scan.confirmed_at)
        for scan in scans
    ]


@router.get("/{scan_id}")
def get_scan(scan_id: str, user: CurrentUser, session: Session = Depends(get_session)) -> ScanOut:
    return scan_out(session, owned_scan(session, scan_id, user.id))


@router.post("/{scan_id}/cancel")
def cancel_scan(scan_id: str, user: CurrentUser, session: Session = Depends(get_session)) -> ScanOut:
    scan = owned_scan(session, scan_id, user.id)
    if scan.status in OPEN_STATUSES:
        was_queued = scan.status == ScanStatus.QUEUED.value
        scan.status = ScanStatus.CANCELLED.value
        scan.finished_at = service.utcnow()
        session.add(scan)
        session.commit()
        # A queued scan has no worker looking after it, so its photos go now; a running one
        # is cleaned up by the worker when it notices the cancel.
        if was_queued:
            service.discard_photos(scan.id)
            session.refresh(scan)
    return scan_out(session, scan)


@router.delete("/{scan_id}", status_code=204)
def delete_scan(scan_id: str, user: CurrentUser, session: Session = Depends(get_session)) -> None:
    """Throw a scan away: its photos, the books it found and the row itself. Books already
    added to the shelf are untouched. A running scan must be cancelled first."""
    scan = owned_scan(session, scan_id, user.id)
    if scan.status == ScanStatus.PROCESSING.value:
        raise HTTPException(409, "Cancel the scan before deleting it")
    if not service.delete_scan(session, scan):
        raise HTTPException(503, "Could not delete the photos; try again")


@router.patch("/{scan_id}/items/{item_id}")
def update_item(scan_id: str, item_id: int, body: ItemPatch, user: CurrentUser, session: Session = Depends(get_session)) -> ScanItemOut:
    scan = owned_scan(session, scan_id, user.id)
    if scan.status != ScanStatus.READY.value:
        raise HTTPException(409, "This scan is not ready for review")
    item = session.get(ScanItem, item_id)
    if item is None or item.scan_id != scan.id:
        raise HTTPException(404, "Item not found")
    if item.bookshelf_entry_id is not None:
        raise HTTPException(409, "This book is already on your shelf")

    if body.removed is not None:
        item.removed = body.removed

    edited = False
    if body.title is not None and body.title.strip() != item.title:
        item.title = body.title.strip()
        edited = True
    if body.authors is not None:
        authors = [a.strip() for a in body.authors if a.strip()]
        if authors != item.authors:
            item.authors = authors
            edited = True
    if edited:
        # Text changed: the old candidates no longer apply, search again.
        service.rematch_item(session, item)
    elif body.choose:
        if not service.select_candidate(item, body.selected_key):
            raise HTTPException(422, "That book is not one of the candidates")

    session.add(item)
    session.commit()
    session.refresh(item)
    return item_out(item)


@router.post("/{scan_id}/confirm")
def confirm_scan(scan_id: str, body: ConfirmRequest, user: CurrentUser, session: Session = Depends(get_session)) -> ConfirmOut:
    scan = owned_scan(session, scan_id, user.id)
    if scan.status != ScanStatus.READY.value:
        raise HTTPException(409, "This scan is not ready for review")
    counts = service.confirm_scan(session, scan, body.item_ids, body.add_unmatched_as_custom)
    # The photos were only kept for the review.
    service.discard_photos(scan.id)
    return ConfirmOut(**counts)
