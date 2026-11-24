"""What the app knows about a reader, turned into events the recommender learns from.

SIGNALS is the whole policy: each kind of signal names the outcome it speaks to, what that
outcome was (0 to 1) and how much it counts. A new kind of signal is one more row here and
one more branch in `rows_for`.

The star values and both outcomes are what the book vectors were trained on (public ratings).
The other rows have no public data behind them yet, so their numbers are hand-set."""

import uuid
from dataclasses import dataclass, field

from sqlalchemy import String, cast, literal, union_all
from sqlmodel import Session, select

from models import Book, BookshelfEntry, DismissedPick, Favourite, Post, ReadingProgress, Review
from recommender.scoring import ENJOYS, PICKS_UP, STARS, Event

# signal -> [(outcome, truth, weight)]. Listed weakest evidence first: when two signals speak
# to the same outcome for the same book, the later row wins (a rating beats "finished it").
SIGNALS: dict[str, list[tuple[str, float, float]]] = {
    "not_for_me": [(PICKS_UP, 0.0, 1.0)],
    "on_shelf": [(PICKS_UP, 1.0, 1.0)],
    "finished": [(ENJOYS, 0.75, 0.5)],
    "favourite": [(ENJOYS, 1.0, 1.0)],
    **{f"rated_{stars}": [(PICKS_UP, 1.0, 1.0), (ENJOYS, truth, 1.0)] for stars, truth in sorted(STARS.items())},
}
# From this much stated enjoyment up a book counts as one the reader loved (4-5 stars, or
# pinned); below the second number, as one they disliked (1-2 stars).
LOVED_AT, DISLIKED_BELOW = 0.75, 0.5


@dataclass
class History:
    events: list[Event] = field(default_factory=list)
    # Work keys: the books on the reader's shelf, the ones they gave stars, the picks they
    # turned down, and the books they rated highly or pinned / rated poorly.
    shelf: set[str] = field(default_factory=set)
    rated: set[str] = field(default_factory=set)
    dismissed: set[str] = field(default_factory=set)
    loved: set[str] = field(default_factory=set)
    disliked: set[str] = field(default_factory=set)


def rows_for(session: Session, user_id: uuid.UUID) -> list[tuple[str, str | None, str]]:
    """Everything recorded about one reader, as (source, work key, value), in one query."""
    key = Book.open_library_key
    shelf = select(literal("shelf"), key, cast(BookshelfEntry.reading_progress, String)).join(BookshelfEntry, BookshelfEntry.book_id == Book.id)
    return session.exec(
        union_all(
            shelf.where(BookshelfEntry.owner_id == user_id),
            select(literal("favourite"), key, literal(""))
            .join(BookshelfEntry, BookshelfEntry.book_id == Book.id)
            .join(Favourite, Favourite.entry_id == BookshelfEntry.id)
            .where(BookshelfEntry.owner_id == user_id),
            # Stars given in a community post about the book, then stars given on its page.
            select(literal("post"), key, cast(Post.rating, String)).join(Post, Post.book_id == Book.id).where(Post.author_id == user_id, Post.rating.is_not(None)),
            select(literal("review"), key, cast(Review.rating, String)).join(Review, Review.book_id == Book.id).where(Review.user_id == user_id),
            select(literal("dismissed"), key, literal("")).join(DismissedPick, DismissedPick.book_id == Book.id).where(DismissedPick.user_id == user_id),
        )
    ).all()


def history_from(rows: list[tuple[str, str | None, str]]) -> History:
    """Rows from `rows_for`, as a reader's events."""
    signals: list[tuple[str, str]] = []
    out = History()
    for source, key, value in rows:
        if key is None:
            continue
        if source == "shelf":
            out.shelf.add(key)
            signals.append((key, "on_shelf"))
            if value == ReadingProgress.DONE.name:
                signals.append((key, "finished"))
        elif source == "favourite":
            signals.append((key, "favourite"))
        elif source in ("post", "review"):
            out.rated.add(key)
            signals.append((key, f"rated_{value}"))
        elif source == "dismissed":
            out.dismissed.add(key)
            signals.append((key, "not_for_me"))

    strength = {name: index for index, name in enumerate(SIGNALS)}
    chosen: dict[tuple[str, str], Event] = {}
    for key, name in sorted(signals, key=lambda s: strength[s[1]]):
        for outcome, truth, weight in SIGNALS[name]:
            chosen[(key, outcome)] = Event(key, outcome, truth, weight)
    out.events = list(chosen.values())
    out.loved = {e.key for e in out.events if e.outcome == ENJOYS and e.truth >= LOVED_AT and e.weight >= 1.0}
    out.disliked = {e.key for e in out.events if e.outcome == ENJOYS and e.truth < DISLIKED_BELOW}
    return out


def history(session: Session, user_id: uuid.UUID) -> History:
    return history_from(rows_for(session, user_id))
