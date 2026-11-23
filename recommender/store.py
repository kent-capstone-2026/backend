"""The trained model, as it sits in the database.

    TrainedModel   one row: what the model is, the typical reader, the most-liked books
    BookVector     one row per trained book: two vectors and its nearest neighbours
    WorkAlias      the other Open Library keys a trained book goes by

Training writes files (recommender/data/model/); `python -m recommender.cli load` copies them
into these tables. A request never reads the whole model, only the few hundred to few
thousand rows it needs, so the catalog can be as large as the database allows.

A vector is stored as bytes: 2-byte floats for the books (half the size, and precise enough
for a ranking), 4-byte floats for the typical reader."""

import struct
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import union_all
from sqlmodel import Session, delete, select

from models import Book, BookVector, TrainedModel, WorkAlias
from recommender.scoring import Trained


@dataclass(frozen=True)
class Loaded:
    """The TrainedModel row, unpacked."""

    made: str
    dims: int
    books: int
    neighbours: int
    typical: tuple[float, ...]
    popular: list[int]


def pack(vector, kind: str = "e") -> bytes:
    """A vector as bytes: kind "e" is 2-byte floats, "f" 4-byte ones."""
    return struct.pack(f"<{len(vector)}{kind}", *vector)


def unpack(data: bytes, kind: str = "e") -> tuple[float, ...]:
    return struct.unpack(f"<{len(data) // struct.calcsize(kind)}{kind}", data)


def loaded(session: Session) -> Loaded | None:
    """The model in this database, or None when none has been loaded."""
    row = session.get(TrainedModel, 1)
    if row is None:
        return None
    return Loaded(row.made, row.dims, row.books, row.neighbours, unpack(row.typical, "f"), list(row.popular))


def by_key(session: Session, keys: set[str]) -> dict[str, Trained]:
    """The trained books among these work keys, with their neighbours. A key can be the one
    the book is shown under or any other key it goes by (WorkAlias); either way the answer
    is filed under the key that was asked for."""
    if not keys:
        return {}
    columns = (BookVector.row, BookVector.book_id, BookVector.author, BookVector.picks_up, BookVector.enjoys, BookVector.neighbours)
    found = session.exec(
        union_all(
            select(Book.open_library_key, *columns).join(BookVector, BookVector.book_id == Book.id).where(Book.open_library_key.in_(keys)),
            select(WorkAlias.open_library_key, *columns).join(BookVector, BookVector.row == WorkAlias.row).where(WorkAlias.open_library_key.in_(keys)),
        )
    ).all()
    return {key: Trained(row, book_id, author, unpack(picks_up), unpack(enjoys), tuple(neighbours)) for key, row, book_id, author, picks_up, enjoys, neighbours in found}


def by_row(session: Session, rows: set[int]) -> dict[int, Trained]:
    """The trained books with these row numbers, without their neighbours."""
    if not rows:
        return {}
    found = session.exec(select(BookVector.row, BookVector.book_id, BookVector.author, BookVector.picks_up, BookVector.enjoys).where(BookVector.row.in_(rows))).all()
    return {row: Trained(row, book_id, author, unpack(picks_up), unpack(enjoys)) for row, book_id, author, picks_up, enjoys in found}


def authors_by_row(session: Session, rows: list[int]) -> dict[int, tuple[int, str]]:
    """(book id, author) for these rows: all the most-liked list needs."""
    if not rows:
        return {}
    found = session.exec(select(BookVector.row, BookVector.book_id, BookVector.author).where(BookVector.row.in_(rows))).all()
    return {row: (book_id, author) for row, book_id, author in found}


def replace(session: Session, made: str, source: str, dims: int, typical, popular: list[int], rows: Iterable[tuple[int, int, str, bytes, bytes, list[int]]], aliases: Iterable[tuple[str, int]] = ()) -> int:
    """Swap the stored model for a new one, in the caller's transaction. `rows` are
    (row, book id, author, picks_up bytes, enjoys bytes, neighbour rows) and `aliases` are
    (another work key, row). Returns how many books went in.

    The old rows are deleted, not truncated: a truncate would make every request for picks
    wait until the new model is in, where a delete lets them go on reading the old one until
    the caller commits. The price is that the tables keep the old rows' space until Postgres
    vacuums them, so right after a reload they are up to twice their size."""
    for table in (WorkAlias, BookVector, TrainedModel):
        session.exec(delete(table))
    session.flush()
    count, neighbours = 0, 0
    # COPY is Postgres's bulk path: one statement for every row, where INSERTs would be thousands.
    cursor = session.connection().connection.cursor()
    with cursor.copy('COPY bookvector ("row", book_id, author, picks_up, enjoys, neighbours) FROM STDIN') as copy:
        for row in rows:
            copy.write_row(row)
            count += 1
            neighbours = max(neighbours, len(row[5]))
    with cursor.copy('COPY workalias (open_library_key, "row") FROM STDIN') as copy:
        for alias in aliases:
            copy.write_row(alias)
    session.add(TrainedModel(id=1, made=made, source=source, dims=dims, books=count, neighbours=neighbours, typical=pack(typical, "f"), popular=popular))
    session.flush()
    return count
