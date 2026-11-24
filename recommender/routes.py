"""Book picks for the home screen.

    GET    /recommendations                       the signed-in reader's picks, best first
    PUT    /recommendations/dismissed/{work_id}   "Not for me": never recommend this book again
    DELETE /recommendations/dismissed             forget every "Not for me"

A reader with enough books the model knows gets personal picks, in two stages (scoring.py):
the neighbours of their own books are gathered as candidates, then their vector is fitted from
their events (signals.py) and the candidates are ranked with it. With fewer known books there
is too little to go on, so they get the most-liked books instead.

Nothing is stored per reader; "Want to read" is the ordinary POST /library."""

import random
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, delete, or_, select

from auth.deps import CurrentUser
from database import get_session
from library import authors_by_book
from models import Book, DismissedPick
from open_library import cover_url
from recommender import scoring, signals, store
from settings import settings

router = APIRouter(prefix="/recommendations", tags=["recommendations"])

# How far down the most-liked list to look for books the reader doesn't have yet.
POPULAR_LOOK = 150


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
    # "personal": fitted to this reader. "popular": the most-liked books, because the model
    # doesn't know enough of their books yet.
    mode: str
    picks: list[PickOut]
    # How many books the reader has (on their shelf or rated), how many of those the trained
    # model knows, and how many it must know before picks are personal. The app uses these to
    # say why a list is the popular one: a short shelf, or a long one we have no data for.
    own: int = 0
    known: int = 0
    needed: int = 0


@router.get("")
def list_picks(user: CurrentUser, limit: int = Query(12, ge=1, le=50), session: Session = Depends(get_session)) -> PicksOut:
    model = store.loaded(session)
    if model is None:
        return PicksOut(mode="popular", picks=[])
    history = signals.history(session, user.id)
    have = history.shelf | history.rated
    # Everything the model knows about the books in the reader's history.
    books = store.by_key(session, have | history.dismissed)
    # A shelf can hold the same book twice, under two of its Open Library keys.
    own = list({books[key].row: books[key] for key in sorted(have) if key in books}.values())
    skip = {book.row for book in books.values()}

    enjoyment: dict[int, float] = {}
    reasons: dict[int, scoring.Trained] = {}
    personal = len(own) >= settings.recommender_min_books
    if personal:
        # The same reader on the same day gets the same random draws, so their picks only
        # move when their events do.
        seed = f"{user.id}:{datetime.now(timezone.utc).date()}"
        rng = random.Random(seed)
        # Stage one: the neighbours of the reader's books, except the books they disliked.
        disliked = {books[key].row for key in history.disliked if key in books}
        liked = [book for book in own if book.row not in disliked]
        seeds = scoring.seeds(liked, {books[key].row for key in history.loved if key in books}, settings.recommender_seeds, rng)
        wanted = scoring.candidates(seeds, skip, settings.recommender_neighbours)
        guessed = rng.sample(range(model.books), min(settings.recommender_guesses, model.books))
        fetched = store.by_row(session, set(wanted) | set(guessed))
        candidates = [fetched[row] for row in wanted if row in fetched]
        # Stage two: fit the reader's vector, then rank the candidates by their own taste, with
        # the typical reader's partly taken out so the list is not the same bestsellers for
        # everyone. The match shown is still the enjoyment their whole vector predicts.
        guesses = [fetched[row].picks_up for row in guessed if row in fetched]
        # Fitted from the seeds and from everything the reader said no to, so a shelf of
        # thousands costs no more than a shelf of `recommender_seeds`.
        seeded = {book.row for book in seeds}
        used = {key for key, book in books.items() if book.row in seeded} | history.disliked | history.dismissed
        events = [event for event in history.events if event.key in used]
        reader = scoring.fit_reader(events, books, guesses, model.dims, seed, settings.recommender_passes, settings.recommender_rate, settings.recommender_fits)
        scores = scoring.blend(scoring.own_taste(reader, model.typical, settings.recommender_own_taste), candidates, settings.recommender_lean)
        chosen = [candidates[position] for position in scoring.best(scores, limit, [book.author for book in candidates])]
        enjoyment = {book.row: scoring.enjoyment(reader, book) for book in chosen}
        # A pick is explained by one of the reader's own books, but not one they disliked.
        reasons = scoring.closest(chosen, seeds)
        picked = [(book.row, book.book_id) for book in chosen]
    else:
        ahead = [row for row in model.popular if row not in skip][:POPULAR_LOOK]
        listed = store.authors_by_row(session, ahead)
        ahead = [row for row in ahead if row in listed]
        order = scoring.best([-float(position) for position in range(len(ahead))], limit, [listed[row][1] for row in ahead])
        picked = [(ahead[position], listed[ahead[position]][0]) for position in order]

    # A reason is shown as the reader's own copy of the book: the key that is on their shelf.
    mine = {book.row: key for key, book in sorted(books.items(), reverse=True) if key in have}
    because_of = {row: mine[reason.row] for row, reason in reasons.items()}
    found = session.exec(select(Book).where(or_(Book.id.in_({book_id for _, book_id in picked}), Book.open_library_key.in_(set(because_of.values()))))).all()
    shown, by_key = {b.id: b for b in found}, {b.open_library_key: b for b in found}
    authors_of = authors_by_book(session, [book_id for _, book_id in picked])

    picks = []
    for row, book_id in picked:
        book = shown.get(book_id)
        if book is None:
            continue
        because = by_key.get(because_of[row]) if row in because_of else None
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
    return PicksOut(mode="personal" if personal else "popular", picks=picks, own=len(have), known=len(own), needed=settings.recommender_min_books)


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
