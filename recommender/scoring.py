"""How a reader's picks are worked out. Plain Python, no database.

Two outcomes are predicted for every catalog book, both from one vector per reader:

    picks_up   would this reader read the book at all?
    enjoys     having read it, how much would they like it?

Each outcome has its own table of book vectors (model.py), and a prediction is
sigmoid(dot(reader, book vector)).

A reader's vector is never stored. It is fitted on request from their events, with the same
rule that trained the book vectors, the books held still:

    error = prediction - truth
    reader -= rate * weight * error * book vector

Starting from zero, a few passes over the reader's events are enough; more passes make the
vector memorise those events and the picks get worse (measured on held-out readers).

One fit depends on which random books it happened to guess as "no", enough to change a third
of a top ten. So the reader's vector is the average of several fits with different guesses."""

import math
import random
from dataclasses import dataclass
from operator import mul

from recommender.model import Model

PICKS_UP, ENJOYS = "picks_up", "enjoys"
# Stars as a graded "enjoyed it". Training and the app's own ratings use the same scale.
STARS = {5: 1.0, 4: 0.75, 3: 0.5, 2: 0.25, 1: 0.0}


@dataclass(frozen=True)
class Event:
    """One thing known about a reader and a book: which outcome it speaks to, what that
    outcome was (0 to 1) and how much it counts."""

    key: str
    outcome: str
    truth: float
    weight: float = 1.0


def dot(a, b) -> float:
    return sum(map(mul, a, b))


def sigmoid(x: float) -> float:
    if x < -60:
        return 0.0
    return 1 / (1 + math.exp(-x))


def log_sigmoid(x: float) -> float:
    # log(sigmoid(x)) written so that a very negative x gives a large negative number, not -inf.
    return x - math.log1p(math.exp(x)) if x < 0 else -math.log1p(math.exp(-x))


def fit_reader(model: Model, events: list[Event], seed: str, passes: int = 5, rate: float = 0.03, fits: int = 1) -> list[float]:
    """The reader's vector: the average of `fits` fits, each with its own random guesses.
    `seed` makes the guesses repeatable, so the same events on the same day give the same picks."""
    known = [e for e in events if e.key in model.row]
    if not known:
        return [0.0] * model.dims
    vectors = [fit_once(model, known, random.Random(f"{seed}:{n}"), passes, rate) for n in range(fits)]
    return [sum(values) / fits for values in zip(*vectors)]


def fit_once(model: Model, known: list[Event], rng: random.Random, passes: int, rate: float) -> list[float]:
    """One fit from the reader's events, every book vector held still.

    Each time a book the reader picked up is visited, one random book is also visited as a
    guessed "no", exactly as in training: without those, nothing would tell the vector what the
    reader did not choose."""
    tables = {PICKS_UP: model.picks_up, ENJOYS: model.enjoys}
    known = list(known)
    reader = [0.0] * model.dims

    def step(vector, truth: float, weight: float) -> None:
        change = rate * weight * (sigmoid(dot(reader, vector)) - truth)
        for d, value in enumerate(vector):
            reader[d] -= change * value

    for _ in range(passes):
        rng.shuffle(known)
        for event in known:
            step(tables[event.outcome][model.row[event.key]], event.truth, event.weight)
            if event.outcome == PICKS_UP and event.truth == 1.0:
                step(model.picks_up[rng.randrange(len(model.keys))], 0.0, 1.0)
    return reader


def own_taste(reader: list[float], typical: list[float], share: float) -> list[float]:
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


def blend(model: Model, reader: list[float], lean: float) -> list[float]:
    """Every book's ranking score: picks_up ** lean * enjoys, in logs. A small `lean` ranks
    by what the reader would love; a large one by what they would plausibly pick up."""
    return [lean * log_sigmoid(dot(reader, picks_up)) + log_sigmoid(dot(reader, enjoys)) for picks_up, enjoys in zip(model.picks_up, model.enjoys)]


def enjoyment(model: Model, reader: list[float], rows: list[int]) -> dict[int, float]:
    """The predicted enjoyment (0 to 1) of the books in `rows`."""
    return {row: sigmoid(dot(reader, model.enjoys[row])) for row in rows}


def best_rows(scores: list[float], skip: set[int], limit: int, authors: list[str] | None = None, per_author: int = 2) -> list[int]:
    """The highest-scoring rows, leaving out `skip`. With `authors` (one per row), no author
    gets more than `per_author` places, so one long series cannot fill the list."""
    order = sorted((row for row in range(len(scores)) if row not in skip), key=scores.__getitem__, reverse=True)
    if authors is None:
        return order[:limit]
    chosen, taken = [], {}
    for row in order:
        if taken.get(authors[row], 0) < per_author:
            taken[authors[row]] = taken.get(authors[row], 0) + 1
            chosen.append(row)
            if len(chosen) == limit:
                break
    return chosen


def closest(model: Model, rows: list[int], among: list[int]) -> dict[int, int]:
    """For each of `rows`, the row in `among` whose book is read by the most similar readers:
    the reason shown beside a pick. Similarity is the angle between picks_up vectors, so the
    vectors in `among` are scaled to length 1 once and each pick then needs one dot each."""
    units = []
    for other in among:
        vector = model.picks_up[other]
        length = math.sqrt(dot(vector, vector))
        if length:
            units.append((other, [v / length for v in vector]))
    if not units:
        return {}
    return {row: max(units, key=lambda unit: dot(model.picks_up[row], unit[1]))[0] for row in rows}
