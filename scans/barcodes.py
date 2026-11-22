"""The "scan barcodes" flow: read the ISBN barcodes in uploaded photos with pyzbar, look each
ISBN up on Open Library and store the result as a ready scan for the user to review.

No model and no worker are involved, and the photos are not kept: decoding happens inside the
request, so the scan is `ready` as soon as it exists and the normal review/confirm flow applies."""

import logging
import uuid

from PIL import Image, ImageOps
from sqlmodel import Session

import images
from models import MatchState, Scan, ScanItem, ScanStatus, utcnow
from scans import matching

log = logging.getLogger(__name__)

# Barcodes decode fine at this size; larger photos only make zbar slower.
DECODE_MAX_EDGE = 3000
# Retried at smaller sizes because a very dense, sharp photo can defeat zbar at full size.
RETRY_EDGES = (1600, 1000)


class ReaderUnavailable(RuntimeError):
    """pyzbar or the zbar library it wraps is not installed on this server."""


def _zbar():
    try:
        from pyzbar.pyzbar import ZBarSymbol, decode
    except (ImportError, OSError) as e:
        raise ReaderUnavailable("Barcode reading is not available on this server") from e
    return decode, [ZBarSymbol.EAN13, ZBarSymbol.ISBN13, ZBarSymbol.ISBN10]


def valid_isbn13(code: str) -> bool:
    if len(code) != 13 or not code.isdigit() or code[:3] not in ("978", "979"):
        return False
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(code[:12]))
    return (10 - total % 10) % 10 == int(code[12])


def valid_isbn10(code: str) -> bool:
    if len(code) != 10 or not code[:9].isdigit() or not (code[9].isdigit() or code[9] in "Xx"):
        return False
    last = 10 if code[9] in "Xx" else int(code[9])
    return (sum(int(d) * (10 - i) for i, d in enumerate(code[:9])) + last) % 11 == 0


def is_isbn(code: str) -> bool:
    return valid_isbn13(code) or valid_isbn10(code)


def to_isbn13(code: str) -> str:
    """zbar reports a 978 barcode as its ISBN-10; store one canonical form so the same book
    read twice is recognised as one."""
    if len(code) == 13:
        return code
    body = "978" + code[:9]
    return body + str((10 - sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(body)) % 10) % 10)


def _variants(img: Image.Image):
    gray = ImageOps.grayscale(img)
    gray.thumbnail((DECODE_MAX_EDGE, DECODE_MAX_EDGE), Image.LANCZOS)
    yield gray
    yield ImageOps.autocontrast(gray)
    for edge in RETRY_EDGES:
        smaller = gray.copy()
        smaller.thumbnail((edge, edge), Image.LANCZOS)
        yield smaller


def read_isbns(data: bytes) -> list[str]:
    """Every distinct ISBN barcode in one photo, in the order first found. Raises
    images.BadImage for a file that is not a photo and ReaderUnavailable without zbar."""
    decode, symbols = _zbar()
    img = images.open_photo(data)
    found: list[str] = []
    for variant in _variants(img):
        for symbol in decode(variant, symbols=symbols):
            code = symbol.data.decode("ascii", errors="ignore").strip().upper()
            if not is_isbn(code):
                continue
            code = to_isbn13(code)
            if code not in found:
                found.append(code)
        # Stop at the first pass that reads anything; later passes only repeat it.
        if found:
            break
    return found


def lookup(session: Session, isbn: str) -> list[dict]:
    """Open Library works for an ISBN, best first; the first one is the exact hit."""
    docs = matching._lookup(session, f"scan:isbn={isbn}", lambda: matching.search_isbn(isbn))
    docs = [d for d in docs if d.get("key")][: matching.CANDIDATES]
    return [{**d, "score": 100} if i == 0 else d for i, d in enumerate(docs)]


def create_scan(session: Session, owner_id: uuid.UUID, scan_id: str, found: list[tuple[int, str]]) -> Scan:
    """A ready scan with one item per ISBN. `found` is (photo index, ISBN), already distinct."""
    now = utcnow()
    scan = Scan(
        id=scan_id,
        owner_id=owner_id,
        status=ScanStatus.READY.value,
        source="barcodes",
        photos=[],
        model="pyzbar",
        started_at=now,
        finished_at=now,
    )
    session.add(scan)
    for position, (photo_index, isbn) in enumerate(found, start=1):
        candidates = lookup(session, isbn)
        best = candidates[0] if candidates else None
        session.add(ScanItem(
            scan_id=scan_id,
            position=position,
            photo_index=photo_index,
            title=best.get("title", "") if best else f"ISBN {isbn}",
            authors=best.get("author_name", []) if best else [],
            raw_text=isbn,
            confidence="high",
            source="read",
            kind="face",
            isbn=isbn,
            candidates=candidates,
            selected_key=best["key"] if best else None,
            match_score=100 if best else None,
            match_state=MatchState.MATCHED.value if best else MatchState.NOT_FOUND.value,
        ))
    session.commit()
    session.refresh(scan)
    return scan
