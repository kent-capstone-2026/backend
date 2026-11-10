"""The trained book vectors, read once per process from recommender/model/.

Every catalog book has two vectors, one per outcome (scoring.py explains them). Books are
named by their Open Library work key ("/works/OL123W"), which is the same in every database,
so nothing here depends on a database's own book ids.

Two files, written by recommender/training/train.py:
    vectors.json   the work keys in row order, each book's first author, how many public
                   readers liked each book, the typical reader's vector, and how many numbers
                   a vector has
    vectors.bin    the numbers: the picks_up table, then the enjoys table, row after row, as
                   little-endian half floats"""

import json
import struct
from array import array
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

FOLDER = Path(__file__).parent / "model"


@dataclass(frozen=True)
class Model:
    keys: list[str]
    # One row per key, in the same order.
    picks_up: list[array]
    enjoys: list[array]
    # How many public readers gave each book 4 or 5 stars: the "most liked" fallback.
    likes: list[int]
    # Each book's first author (an Open Library author key), so a list of picks can be kept
    # from filling up with one author's series.
    authors: list[str] = field(default_factory=list)
    # The average of the trained readers' vectors (scoring.own_taste uses it).
    typical: list[float] = field(default_factory=list)
    row: dict[str, int] = field(default_factory=dict)

    @property
    def dims(self) -> int:
        return len(self.picks_up[0]) if self.picks_up else 0


def build(keys: list[str], picks_up: list, enjoys: list, likes: list[int], authors: list[str] | None = None, typical: list[float] | None = None) -> Model:
    """A model from plain lists; tests use this to make a small one. Without `authors`, every
    book counts as its own author; without `typical`, there is no typical reader to allow for."""
    rows = lambda table: [array("f", r) for r in table]
    dims = len(picks_up[0]) if picks_up else 0
    return Model(list(keys), rows(picks_up), rows(enjoys), list(likes), list(authors or keys), list(typical or [0.0] * dims), {key: i for i, key in enumerate(keys)})


@lru_cache(maxsize=1)
def load() -> Model | None:
    """The committed model, or None on a checkout that has no model files yet."""
    described, numbers = FOLDER / "vectors.json", FOLDER / "vectors.bin"
    if not described.exists() or not numbers.exists():
        return None
    meta = json.loads(described.read_text())
    count, dims = len(meta["keys"]), meta["dims"]
    flat = struct.unpack(f"<{2 * count * dims}e", numbers.read_bytes())
    table = lambda start: [flat[start + i * dims : start + (i + 1) * dims] for i in range(count)]
    return build(meta["keys"], table(0), table(count * dims), meta["likes"], meta.get("authors"), meta.get("typical"))
