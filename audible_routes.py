"""Connect an Audible account and import its library as a scan.

    GET    /audible/countries       the marketplaces a sign-in can be started for
    GET    /audible/account         the linked account, or null
    POST   /audible/link/start      {country_code} -> {state, login_url}
    POST   /audible/link/complete   {state, redirect_url} -> the linked account
    DELETE /audible/account         deregister at Amazon and forget the tokens
    POST   /audible/import          queue a scan whose books come from the Audible library
    POST   /audible/sync            update how far through each imported audiobook the reader is

The import is an ordinary scan row with source "audible" and no photos; the worker fetches
the library instead of calling the vision model, and the review/confirm flow is unchanged."""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

import audible_link
from auth.deps import CurrentUser
from database import get_session
from models import AudibleAccount, Scan, ScanStatus
from scans.routes import ScanOut, scan_out

router = APIRouter(prefix="/audible", tags=["audible"])


class CountryOut(BaseModel):
    code: str
    name: str


class AccountOut(BaseModel):
    country_code: str
    country: str
    customer_name: str | None
    linked_at: datetime
    last_import_at: datetime | None


class StartIn(BaseModel):
    country_code: str = "us"


class StartOut(BaseModel):
    state: str
    login_url: str
    # Seconds the sign-in stays valid for.
    expires_in: int


class CompleteIn(BaseModel):
    state: str
    # The address Amazon redirected to after sign-in (…/ap/maplanding?openid.oa2.authorization_code=…),
    # or just the code itself.
    redirect_url: str


def linked_account(session: Session, user_id: uuid.UUID) -> AudibleAccount | None:
    return session.exec(select(AudibleAccount).where(AudibleAccount.user_id == user_id)).first()


def _out(account: AudibleAccount) -> AccountOut:
    return AccountOut(**audible_link.account_out(account))


@router.get("/countries")
def countries() -> list[CountryOut]:
    return [CountryOut(code=code, name=name) for code, name in audible_link.COUNTRIES.items()]


@router.get("/account")
def get_account(user: CurrentUser, session: Session = Depends(get_session)) -> AccountOut | None:
    account = linked_account(session, user.id)
    return _out(account) if account else None


@router.post("/link/start")
def start(body: StartIn, user: CurrentUser, session: Session = Depends(get_session)) -> StartOut:
    try:
        state, login_url = audible_link.start_link(session, user.id, body.country_code)
    except audible_link.LinkError as e:
        raise HTTPException(e.status, str(e))
    return StartOut(state=state, login_url=login_url, expires_in=int(audible_link.LINK_TTL.total_seconds()))


@router.post("/link/complete")
def complete(body: CompleteIn, user: CurrentUser, session: Session = Depends(get_session)) -> AccountOut:
    try:
        account = audible_link.complete_link(session, user.id, body.state, body.redirect_url)
    except audible_link.LinkError as e:
        raise HTTPException(e.status, str(e))
    return _out(account)


@router.delete("/account", status_code=204)
def disconnect(user: CurrentUser, session: Session = Depends(get_session)) -> None:
    account = linked_account(session, user.id)
    if account is None:
        raise HTTPException(404, "No Audible account is connected")
    audible_link.unlink(session, account)


@router.post("/import", status_code=202)
def start_import(user: CurrentUser, session: Session = Depends(get_session)) -> ScanOut:
    if linked_account(session, user.id) is None:
        raise HTTPException(409, "Connect an Audible account first")
    running = session.exec(
        select(Scan).where(Scan.owner_id == user.id, Scan.source == "audible", Scan.status.in_([ScanStatus.QUEUED.value, ScanStatus.PROCESSING.value]))  # type: ignore[attr-defined]
    ).first()
    if running is not None:
        return scan_out(session, running)
    scan = Scan(id=uuid.uuid4().hex, owner_id=user.id, source="audible", photos=[], model="audible")
    session.add(scan)
    session.commit()
    session.refresh(scan)
    return scan_out(session, scan)


class SyncOut(BaseModel):
    # Shelf entries whose progress changed, and how many shelf entries came from Audible.
    updated: int
    linked: int


@router.post("/sync")
def sync(user: CurrentUser, session: Session = Depends(get_session)) -> SyncOut:
    """Update how far through each imported audiobook the reader is."""
    account = linked_account(session, user.id)
    if account is None:
        raise HTTPException(409, "Connect an Audible account first")
    try:
        return SyncOut(**audible_link.sync_progress(session, account))
    except Exception as e:  # noqa: BLE001
        audible_link.log.warning("Audible progress sync failed for user %s: %s", user.id, e)
        raise HTTPException(502, "Audible did not hand over the library. Try again, or disconnect and connect the account again.") from e
