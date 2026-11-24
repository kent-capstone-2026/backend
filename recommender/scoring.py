"""How a reader's picks are worked out. Plain Python, no database.

Two outcomes are predicted for a book, both from one vector per reader:

    picks_up   would this reader read the book at all?
    enjoys     having read it, how much would they like it?

Each outcome has its own vector per book (a `Trained`), and a prediction is
sigmoid(dot(reader, book vector)).

The model knows hundreds of thousands of books, far too many to score on every request, so
picks are made in two stages:

  1. Candidates. Training stored, for every book, the books read by the most similar
     readers (its nearest neighbours). A reader's candidates are the neighbours of the books
     they already have: a few hundred to a few thousand books (`seeds`, `candidates`).
  2. Ranking. The reader's vector is fitted from their events and only the candidates are
     scored with it (`fit_reader`, `blend`).

A reader's vector is never stored. It is fitted on request with the same rule that trained
the book vectors, the books held still:

    error = prediction - truth
    reader -= rate * weight * error * book vector

Starting from zero, a few passes over the reader's events are enough; more passes make the
vector memorise those events and the picks get worse (measured on held-out readers).

One fit depends on which random books it happened to guess as "no", enough to change a third
of a top ten. So the reader's vector is the average of several fits with different guesses."""

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from operator import mul

PICKS_UP, ENJOYS = "picks_up", "enjoys"
# Stars as a graded "enjoyed it". Training and the app's own ratings use the same scale.
STARS = {5: 1.0, 4: 0.75, 3: 0.5, 2: 0.25, 1: 0.0}

Vector = Sequence[float]


@dataclass(frozen=True)
class Event:
    """One thing known about a reader and a book: which outcome it speaks to, what that
    outcome was (0 to 1) and how much it counts."""

    key: str
    outcome: str
    truth: float
    weight: float = 1.0


@dataclass(frozen=True)
class Trained:
    """What training learned about one book (store.py reads these from the database)."""

    row: int
    book_id: int
    author: str
    picks_up: Vector
    enjoys: Vector
    # Rows of the books read by the most similar readers, nearest first. Only fetched for the
    # reader's own books, where the candidates come from.
    neighbours: Sequence[int] = ()


def dot(a: Vector, b: Vector) -> float:
    return sum(map(mul, a, b))


def sigmoid(x: float) -> float:
    if x < -60:
        return 0.0
    return 1 / (1 + math.exp(-x))


def log_sigmoid(x: float) -> float:
    # log(sigmoid(x)) written so that a very negative x gives a large negative number, not -inf.
    return x - math.log1p(math.exp(x)) if x < 0 else -math.log1p(math.exp(-x))


# --- stage one: candidates ----------------------------------------------------------------------


def seeds(own: list[Trained], first: set[int], limit: int, rng: random.Random) -> list[Trained]:
    """The reader's books whose neighbours become candidates: all of them, or for a very long
    shelf `limit` of them, the ones in `first` (rows of the books they loved) before a random
    draw from the rest."""
    if len(own) <= limit:
        return own
    front = [book for book in own if book.row in first]
    rest = [book for book in own if book.row not in first]
    rng.shuffle(rest)
    return (front + rest)[:limit]


def candidates(seeds: list[Trained], skip: set[int], per_book: int) -> list[int]:
    """The rows worth scoring for this reader: the nearest `per_book` neighbours of each seed,
    without the rows in `skip` (books they already have or turned down)."""
    return sorted({row for book in seeds for row in book.neighbours[:per_book]} - skip)


# --- stage two: the reader's vector and the ranking --------------------------------------------


def fit_reader(events: list[Event], books: dict[str, Trained], guesses: list[Vector], dims: int, seed: str, passes: int = 5, rate: float = 0.03, fits: int = 1) -> list[float]:
    """The reader's vector: the average of `fits` fits, each with its own random guesses.

    `books` holds the trained books the events are about, by work key; an event about a book
    the model does not know is skipped. `guesses` are the picks_up vectors of some random
    books, to be used as guessed "no"s. `seed` makes the guessing repeatable, so the same
    events on the same day give the same picks."""
    known = [(event, books[event.key]) for event in events if event.key in books]
    if not known:
        return [0.0] * dims
    vectors = [fit_once(known, guesses, dims, random.Random(f"{seed}:{n}"), passes, rate) for n in range(fits)]
    return [sum(values) / fits for values in zip(*vectors)]


def fit_once(known: list[tuple[Event, Trained]], guesses: list[Vector], dims: int, rng: random.Random, passes: int, rate: float) -> list[float]:
    """One fit from the reader's events, every book vector held still.

    Each time a book the reader picked up is visited, one random book is also visited as a
    guessed "no", exactly as in training: without those, nothing would tell the vector what the
    reader did not choose."""
    known = list(known)
    reader = [0.0] * dims

    def step(vector: Vector, truth: float, weight: float) -> None:
        change = rate * weight * (sigmoid(dot(reader, vector)) - truth)
        for d, value in enumerate(vector):
            reader[d] -= change * value

    for _ in range(passes):
        rng.shuffle(known)
        for event, book in known:
            step(book.picks_up if event.outcome == PICKS_UP else book.enjoys, event.truth, event.weight)
            if event.outcome == PICKS_UP and event.truth == 1.0 and guesses:
                step(rng.choice(guesses), 0.0, 1.0)
    return reader


def own_taste(reader: list[float], typical: Vector, share: float) -> list[float]:
    """The reader's vector with `share` of its shadow on the typical reader taken out.

    Every reader's vector points partly the way the typical reader's does, toward the books
    nearly everyone reads and likes, and for a short shelf that part swamps the rest: the top
    picks are the same bestsellers for everybody. Projecting it out leaves how this reader
    differs from the typical one. 0 leaves the vector alone; 1 removes the shadow entirely."""
    length = dot(typical, typical)
    if not share or not length:
        return reader
    along = share * dot(reader, typical) / length
    return [value - along * t for value, t in zip(reader, typical)]


def blend(reader: Vector, books: list[Trained], lean: float) -> list[float]:
    """Each book's ranking score: picks_up ** lean * enjoys, in logs. A small `lean` ranks
    by what the reader would love; a large one by what they would plausibly pick up."""
    return [lean * log_sigmoid(dot(reader, book.picks_up)) + log_sigmoid(dot(reader, book.enjoys)) for book in books]


def enjoyment(reader: Vector, book: Trained) -> float:
    """The predicted enjoyment of one book, 0 to 1."""
    return sigmoid(dot(reader, book.enjoys))


def best(scores: list[float], limit: int, authors: list[str] | None = None, per_author: int = 2) -> list[int]:
    """The positions of the highest scores, best first. With `authors` (one per score), no
    author gets more than `per_author` places, so one long series cannot fill the list."""
    order = sorted(range(len(scores)), key=scores.__getitem__, reverse=True)
    if authors is None:
        return order[:limit]
    chosen, taken = [], {}
    for position in order:
        if taken.get(authors[position], 0) < per_author:
            taken[authors[position]] = taken.get(authors[position], 0) + 1
            chosen.append(position)
            if len(chosen) == limit:
                break
    return chosen


def closest(picks: list[Trained], among: list[Trained]) -> dict[int, Trained]:
    """For each pick (by row), the book in `among` read by the most similar readers: the reason
    shown beside it. Similarity is the angle between picks_up vectors, so the vectors in
    `among` are scaled to length 1 once and each pick then needs one dot each."""
    units = []
    for other in among:
        length = math.sqrt(dot(other.picks_up, other.picks_up))
        if length:
            units.append((other, [v / length for v in other.picks_up]))
    if not units:
        return {}
    return {pick.row: max(units, key=lambda unit: dot(pick.picks_up, unit[1]))[0] for pick in picks}
