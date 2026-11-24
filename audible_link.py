"""Linking a user's Audible account and importing its library.

Audible has no developer program. What it does have is the API its own apps use, which
signs users in with Amazon's OAuth 2.0 authorization-code flow (PKCE, scope
`device_auth_access`) and then registers the signed-in client as an Audible device. The
`audible` package implements that protocol; this module drives it:

1. `start_link` builds the Amazon sign-in URL for a fresh device serial and PKCE verifier
   and remembers both under a one-time `state`.
2. The app shows that URL. The user signs in on Amazon's own page (Bookbinding never sees
   the password). Amazon redirects to its own `/ap/maplanding` with the authorization code
   in the query string; the app hands that URL back.
3. `complete_link` exchanges the code: Amazon registers "Audible for iPhone" on the account
   (it appears in the user's Amazon device list) and returns access/refresh tokens and the
   device keys. They are stored encrypted on the user's row.
4. `import_library` fetches the library with those tokens and turns it into the same
   `Extraction` a shelf scan produces, so matching, review and confirm are unchanged.

Disconnecting deregisters the device at Amazon and deletes the row."""

from __future__ import annotations

import base64
import json
import logging
import time
import uuid
from datetime import timedelta
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import audible
from audible import login as audible_login
from audible import register as audible_register
from audible.localization import Locale
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlmodel import Session, delete, select

from models import AudibleAccount, AudibleLink, BookshelfEntry, Scan, ScanItem, utcnow
from reading_progress import apply_synced
from scans.extraction import ExtractionError
from scans.schema import Extraction, ShelfBook
from settings import settings

log = logging.getLogger(__name__)

# Audible marketplaces the sign-in URL can be built for (the `audible` package's locales).
COUNTRIES: dict[str, str] = {
    "us": "United States",
    "uk": "United Kingdom",
    "ca": "Canada",
    "au": "Australia",
    "de": "Germany",
    "fr": "France",
    "it": "Italy",
    "es": "Spain",
    "in": "India",
    "jp": "Japan",
    "br": "Brazil",
}

# A started sign-in must be finished within this long.
LINK_TTL = timedelta(minutes=30)

# Response groups asked of GET /1.0/library; without them items come back nearly empty.
LIBRARY_RESPONSE_GROUPS = "contributors,product_desc,product_attrs,product_extended_attrs,series,is_finished,percent_complete"
LIBRARY_PAGE_SIZE = 500

# Seams for tests: the two network calls to Amazon/Audible, replaceable with fakes.
register_device: Callable[..., dict[str, Any]] = audible_register.register
deregister_device: Callable[..., Any] = audible_register.deregister


class LinkError(Exception):
    """Something the user can act on: the sign-in expired, the URL had no code, Amazon said no."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --- Encryption at rest -------------------------------------------------------------------------


def _fernet() -> Fernet:
    """Tokens are encrypted with a key derived from AUTH_SECRET, so a database copy alone
    cannot read anyone's Audible account."""
    if not settings.auth_secret:
        raise RuntimeError("AUTH_SECRET is not set; it is needed to protect Audible tokens")
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"bookbinder audible authentication").derive(settings.auth_secret.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_auth(data: dict[str, Any]) -> str:
    return _fernet().encrypt(json.dumps(data).encode()).decode()


def decrypt_auth(blob: str) -> dict[str, Any]:
    try:
        return json.loads(_fernet().decrypt(blob.encode()))
    except InvalidToken as e:
        raise RuntimeError("stored Audible tokens cannot be decrypted (AUTH_SECRET changed?)") from e


# --- Linking ------------------------------------------------------------------------------------


def start_link(session: Session, user_id: uuid.UUID, country_code: str) -> tuple[str, str]:
    """Build the Amazon sign-in URL. Returns (state, login_url); the app must bring the
    redirect URL back with the same state."""
    country_code = country_code.lower()
    if country_code not in COUNTRIES:
        raise LinkError(f"Unknown Audible marketplace {country_code!r}", 422)
    locale = Locale(country_code)
    verifier = audible_login.create_code_verifier()
    login_url, serial = audible_login.build_oauth_url(locale.country_code, locale.domain, locale.market_place_id, verifier)
    # One pending sign-in per user: starting again replaces the old one. Sign-ins nobody
    # finished are swept here too, so the table never grows past the last half hour.
    session.exec(delete(AudibleLink).where(AudibleLink.user_id == user_id))
    session.exec(delete(AudibleLink).where(AudibleLink.created_at < utcnow() - LINK_TTL))
    state = uuid.uuid4().hex
    session.add(AudibleLink(state=state, user_id=user_id, country_code=country_code, device_serial=serial, code_verifier=verifier.decode()))
    session.commit()
    return state, login_url


def code_from_redirect(redirect_url: str) -> str:
    """The authorization code Amazon put in the maplanding URL. A bare code is accepted too."""
    text = redirect_url.strip()
    if not text:
        raise LinkError("Paste the address Amazon sent you to after signing in", 422)
    if "://" not in text and "?" not in text:
        return text  # the user pasted just the code
    query = parse_qs(urlparse(text).query)
    codes = query.get("openid.oa2.authorization_code")
    if not codes or not codes[0]:
        raise LinkError("That address has no sign-in code in it. Copy the whole address after signing in.", 422)
    return codes[0]


def complete_link(session: Session, user_id: uuid.UUID, state: str, redirect_url: str) -> AudibleAccount:
    """Exchange the code from Amazon's redirect for device tokens and store them."""
    link = session.get(AudibleLink, state)
    if link is None or link.user_id != user_id:
        raise LinkError("This sign-in was not started here. Start again.", 404)
    started = link.created_at if link.created_at.tzinfo else link.created_at.replace(tzinfo=utcnow().tzinfo)
    if utcnow() - started > LINK_TTL:
        session.delete(link)
        session.commit()
        raise LinkError("This sign-in took too long and expired. Start again.", 410)
    code = code_from_redirect(redirect_url)
    locale = Locale(link.country_code)
    try:
        data = register_device(code, link.code_verifier.encode(), locale.domain, link.device_serial)
    except Exception as e:  # the package raises a bare Exception with Amazon's JSON
        log.warning("Audible registration failed for user %s: %s", user_id, e)
        raise LinkError("Amazon did not accept the sign-in. Start again and sign in once more.", 502) from e

    auth = audible.Authenticator.from_dict(dict(data), locale=link.country_code)
    customer = data.get("customer_info") or {}
    name = customer.get("name") or customer.get("given_name")

    existing = session.exec(select(AudibleAccount).where(AudibleAccount.user_id == user_id)).first()
    if existing is not None:
        _deregister_quietly(existing)
        session.delete(existing)
        session.flush()
    account = AudibleAccount(
        user_id=user_id,
        country_code=link.country_code,
        device_serial=link.device_serial,
        customer_name=name,
        auth_blob=encrypt_auth(auth.to_dict()),
    )
    session.add(account)
    session.delete(link)
    session.commit()
    session.refresh(account)
    return account


def unlink(session: Session, account: AudibleAccount) -> None:
    """Forget the account and, if Amazon can be reached, remove the device registration."""
    _deregister_quietly(account)
    session.delete(account)
    session.commit()


def _deregister_quietly(account: AudibleAccount) -> None:
    try:
        auth = load_authenticator(account)
        auth.refresh_access_token()
        deregister_device(auth.access_token, auth.locale.domain, False, bool(auth.with_username))
    except Exception as e:  # noqa: BLE001  (best effort: the user can also remove it on Amazon)
        log.warning("could not deregister the Audible device for user %s: %s", account.user_id, e)


def load_authenticator(account: AudibleAccount) -> audible.Authenticator:
    return audible.Authenticator.from_dict(decrypt_auth(account.auth_blob), locale=account.country_code)


def account_out(account: AudibleAccount | None) -> dict[str, Any] | None:
    if account is None:
        return None
    return {
        "country_code": account.country_code,
        "country": COUNTRIES.get(account.country_code, account.country_code),
        "customer_name": account.customer_name,
        "linked_at": account.linked_at,
        "last_import_at": account.last_import_at,
    }


# --- The library ------------------------------------------------------------------------------


def fetch_items(auth: audible.Authenticator) -> list[dict[str, Any]]:
    """Every item in the library, newest purchase first. Replaced by a fake in tests."""
    client = audible.Client(auth)
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        body = client.get("1.0/library", num_results=LIBRARY_PAGE_SIZE, page=page, response_groups=LIBRARY_RESPONSE_GROUPS, sort_by="-PurchaseDate")
        batch = list(body.get("items") or [])
        items.extend(batch)
        if len(batch) < LIBRARY_PAGE_SIZE:
            return items
        page += 1


def is_book(item: dict[str, Any]) -> bool:
    """Audiobooks only: podcasts, periodicals and the parts of a multi-part book are skipped."""
    delivery = str(item.get("content_delivery_type") or "")
    return delivery.endswith("Book") or (not delivery and bool(item.get("title")))


def progress_of(item: dict[str, Any]) -> tuple[int | None, bool]:
    """(percent listened, finished) from a library item. Both are optional in Audible's
    answers and undocumented, so anything missing or odd counts as no progress."""
    finished = bool(item.get("is_finished"))
    try:
        percent = round(float(item.get("percent_complete") or 0))
    except (TypeError, ValueError):
        percent = 0
    return (min(max(percent, 0), 100) or None), finished


def to_book(item: dict[str, Any], position: int) -> ShelfBook:
    title = (item.get("title") or "").strip()
    subtitle = (item.get("subtitle") or "").strip()
    authors = [a.get("name", "").strip() for a in item.get("authors") or [] if a.get("name")]
    narrators = [n.get("name", "").strip() for n in item.get("narrators") or [] if n.get("name")]
    notes = ["Audible"]
    if narrators:
        notes.append("narrated by " + ", ".join(narrators[:2]))
    percent, finished = progress_of(item)
    if finished:
        notes.append("finished")
    elif percent:
        notes.append(f"{percent}% listened")
    return ShelfBook(
        title=title,
        authors=authors,
        raw_text=" ".join(part for part in (title, subtitle, *authors) if part),
        confidence="high",
        source="read",
        kind=None,
        photo_index=0,
        shelf=None,
        position=position,
        isbn=item.get("isbn"),
        notes="; ".join(notes),
        external_id=item.get("asin"),
        progress_percent=percent,
        finished=finished,
    )


def to_extraction(items: list[dict[str, Any]]) -> Extraction:
    books = [to_book(item, i) for i, item in enumerate((it for it in items if is_book(it) and it.get("title")), start=1)]
    skipped = len(items) - len(books)
    note = f"Imported from Audible: {len(books)} audiobooks"
    if skipped:
        note += f"; {skipped} podcasts, periodicals or parts skipped"
    return Extraction(books=books, photo_notes=note)


def import_library(user_id: uuid.UUID) -> tuple[Extraction, dict[str, Any]]:
    """The worker's reading stage for an Audible scan: fetch the library instead of running
    the vision model. Raises ExtractionError when the account is gone or Audible refuses."""
    from database import engine  # late import: the worker and the API share this module

    started = time.monotonic()
    with Session(engine) as session:
        account = session.exec(select(AudibleAccount).where(AudibleAccount.user_id == user_id)).first()
        if account is None:
            raise ExtractionError("Your Audible account is no longer connected. Connect it again and import once more.", retryable=False)
        auth = load_authenticator(account)
        try:
            items = fetch_items(auth)
        except Exception as e:  # noqa: BLE001
            log.warning("Audible library fetch failed for user %s: %s", user_id, e)
            raise ExtractionError("Audible did not hand over the library. If this keeps happening, disconnect and connect the account again.") from e
        # The fetch may have refreshed the access token; keep the newest tokens.
        account.auth_blob = encrypt_auth(auth.to_dict())
        account.last_import_at = utcnow()
        session.add(account)
        session.commit()
    extraction = to_extraction(items)
    stats = {"source": "audible", "rounds": 0, "crop_calls": 0, "items": len(items), "books": len(extraction.books), "seconds": round(time.monotonic() - started, 1)}
    return extraction, stats


# --- Progress sync -----------------------------------------------------------------------------


def sync_progress(session: Session, account: AudibleAccount) -> dict[str, int]:
    """Bring the shelf entries imported from this account up to date with how far the reader
    has listened. Only entries already on the shelf are touched (import again to add new
    books), only forwards, and never ones whose progress the reader set themselves (see
    reading_progress.py). Raises whatever the fetch raises."""
    auth = load_authenticator(account)
    items = fetch_items(auth)
    # The fetch may have refreshed the access token; keep the newest tokens.
    account.auth_blob = encrypt_auth(auth.to_dict())
    session.add(account)

    progress = {item["asin"]: progress_of(item) for item in items if item.get("asin")}
    rows = session.exec(
        select(ScanItem.external_id, BookshelfEntry)
        .join(BookshelfEntry, BookshelfEntry.id == ScanItem.bookshelf_entry_id)
        .join(Scan, Scan.id == ScanItem.scan_id)
        .where(Scan.owner_id == account.user_id, Scan.source == "audible", ScanItem.external_id.in_(list(progress)))
    ).all() if progress else []
    entries: dict[int, tuple[BookshelfEntry, str]] = {}
    for asin, entry in rows:
        # The same book imported twice is still one shelf entry.
        entries.setdefault(entry.id, (entry, asin))
    updated = 0
    for entry, asin in entries.values():
        percent, finished = progress[asin]
        if apply_synced(entry, percent, finished, "audible"):
            session.add(entry)
            updated += 1
    session.commit()
    return {"updated": updated, "linked": len(entries)}
