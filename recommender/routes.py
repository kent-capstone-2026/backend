"""Book picks for the home screen.

    GET    /recommendations                       the signed-in reader's picks, best first
    PUT    /recommendations/dismissed/{work_id}   "Not for me": never recommend this book again
    DELETE /recommendations/dismissed             forget every "Not for me"

A reader with enough catalog books on their shelf gets personal picks: their vector is fitted
from their events (signals.py) and every catalog book is scored against it (scoring.py). With
fewer books there is too little to go on, so they get the catalog's most-liked books instead.
Nothing is stored per reader; "Want to read" is the ordinary POST /library."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, delete, select

from auth.deps import CurrentUser
from database import get_session
from library import authors_by_book
from models import Book, DismissedPick
from open_library import cover_url
from recommender import model as trained
from recommender import scoring, signals
from settings import settings

router = APIRouter(prefix="/recommendations", tags=["recommendations"])

# Picks are worked out by work key, and a key the database doesn't have (a catalog that was
# never loaded there) is dropped at the end, so a few spares are ranked.
SPARES = 10


class ReasonOut(BaseModel):
    """The book of the reader's own that a pick is closest to."""

    open_library_key: str
    book_name: str
    # How the reader stands to that book: "loved" (rated it highly or pinned it), "shelf" (it is
    # in their library) or "rated" (they gave it middling stars without shelving it).
    kind: str


class PickOut(BaseModel):
    open_library_key: str
    book_name: str
    authors: list[str]
    first_publish_year: int | None
    cover_url: str | None
    # Predicted enjoyment, 0-100. Missing on the most-liked list, which is the same for everyone.
    match: int | None
    reason: ReasonOut | None


class PicksOut(BaseModel):
    # "personal": fitted to this reader. "popular": the most-liked books, because their shelf
    # doesn't have enough catalog books yet.
    mode: str
    picks: list[PickOut]


@router.get("")
def list_picks(user: CurrentUser, limit: int = Query(12, ge=1, le=50), session: Session = Depends(get_session)) -> PicksOut:
    model = trained.load()
    if model is None:
        return PicksOut(mode="popular", picks=[])
    history = signals.history(session, user.id)
    # Books the reader already has or has read: what there is to go on, and never a pick.
    own = [model.row[key] for key in history.shelf | history.rated if key in model.row]
    skip = set(own) | {model.row[key] for key in history.dismissed if key in model.row}

    enjoyment: dict[int, float] = {}
    reasons: dict[int, int] = {}
    personal = len(own) >= settings.recommender_min_books
    if personal:
        # The same reader on the same day gets the same guessed "no" books, so their picks
        # only move when their events do.
        seed = f"{user.id}:{datetime.now(timezone.utc).date()}"
        reader = scoring.fit_reader(model, history.events, seed, settings.recommender_passes, settings.recommender_rate, settings.recommender_fits)
        # Ranked by the reader's own taste, with the typical reader's partly taken out so the
        # list is not the same bestsellers for everyone; the match shown is still the
        # enjoyment their whole vector predicts.
        scores = scoring.blend(model, scoring.own_taste(reader, model.typical, settings.recommender_own_taste), settings.recommender_lean)
        rows = scoring.best_rows(scores, skip, limit + SPARES, model.authors)
        enjoyment = scoring.enjoyment(model, reader, rows)
        # A pick is explained by one of the reader's own books, but not one they disliked.
        reasons = scoring.closest(model, rows, [row for row in own if model.keys[row] not in history.disliked])
    else:
        rows = scoring.best_rows(model.likes, skip, limit + SPARES, model.authors)

    keys = {model.keys[row] for row in rows} | {model.keys[row] for row in reasons.values()}
    books = {b.open_library_key: b for b in session.exec(select(Book).where(Book.open_library_key.in_(keys))).all()}
    authors_of = authors_by_book(session, [b.id for b in books.values()])

    picks = []
    for row in rows:
        book = books.get(model.keys[row])
        if book is None:
            continue
        because = books.get(model.keys[reasons[row]]) if row in reasons else None
        picks.append(
            PickOut(
                open_library_key=book.open_library_key,
                book_name=book.book_name,
                authors=authors_of.get(book.id, []),
                first_publish_year=book.first_publish_year,
                cover_url=cover_url(book.cover_id) if book.cover_id else None,
                match=round(100 * enjoyment[row]) if personal else None,
                reason=ReasonOut(open_library_key=because.open_library_key, book_name=because.book_name, kind=kind_of(history, because.open_library_key)) if because else None,
            )
        )
    return PicksOut(mode="personal" if personal else "popular", picks=picks[:limit])


def kind_of(history: signals.History, key: str) -> str:
    if key in history.loved:
        return "loved"
    return "shelf" if key in history.shelf else "rated"


@router.put("/dismissed/{work_id}", status_code=204)
def dismiss(work_id: str, user: CurrentUser, session: Session = Depends(get_session)) -> Response:
    """Dismissing the same book twice is harmless."""
    book = session.exec(select(Book).where(Book.open_library_key == f"/works/{work_id}")).first()
    if book is None:
        raise HTTPException(404, "We don't have that book")
    if session.get(DismissedPick, (user.id, book.id)) is None:
        session.add(DismissedPick(user_id=user.id, book_id=book.id))
        try:
            session.commit()
        except IntegrityError:
            # A simultaneous request dismissed it first.
            session.rollback()
    return Response(status_code=204)


@router.delete("/dismissed", status_code=204)
def reset_dismissed(user: CurrentUser, session: Session = Depends(get_session)) -> Response:
    session.exec(delete(DismissedPick).where(DismissedPick.user_id == user.id))
    session.commit()
    return Response(status_code=204)
