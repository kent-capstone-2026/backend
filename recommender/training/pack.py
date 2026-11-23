"""Pack the public data's 229 million "reader shelved this book" rows into flat arrays.

    python -m recommender.training.pack      (from backend/, in an environment with numpy)

goodreads_interactions.csv is 4.3 GB of text, one row per reader and edition:

    user_id, book_id, is_read, rating, is_reviewed

Editions of the same book are folded into one work here, because a reader's taste is about
the book and not the printing. Written to recommender/data/goodreads/:

    reader.npy     reader number, one per row
    work.npy       work number (a line of work_ids.txt)
    stars.npy      0 = shelved without a rating, 1-5 = stars
    work_ids.txt   the Goodreads work id of each work number
    counts.tsv     work id, how many readers shelved it, how many rated it"""

import io
import sys

import numpy as np

from recommender import goodreads

CHUNK = 256 << 20


def main() -> int:
    data = goodreads.DATA
    work_of_edition = {int(edition): int(work) for edition, work, *_ in goodreads.editions()}
    # The CSV numbers editions in its own way; book_id_map.csv translates. -1: an edition with no work.
    numbering = np.loadtxt(data / "book_id_map.csv", delimiter=",", skiprows=1, dtype=np.int64)
    work_number: dict[int, int] = {}
    to_work = np.full(int(numbering[:, 0].max()) + 1, -1, dtype=np.int32)
    for csv_id, edition in numbering:
        work = work_of_edition.get(int(edition))
        if work is not None:
            to_work[csv_id] = work_number.setdefault(work, len(work_number))
    print(f"{len(numbering):,} editions are {len(work_number):,} works", flush=True)

    readers, works, stars = [], [], []

    def take(block: bytes) -> None:
        table = np.loadtxt(io.BytesIO(block), delimiter=",", dtype=np.int32, ndmin=2)
        readers.append(table[:, 0].copy())
        works.append(to_work[table[:, 1]])
        stars.append(table[:, 3].astype(np.int8))

    with open(data / "goodreads_interactions.csv", "rb") as source:
        source.readline()
        left = b""
        while block := source.read(CHUNK):
            # Parse up to the last whole line; the cut-off line waits for the next block.
            block = left + block
            cut = block.rfind(b"\n") + 1
            left = block[cut:]
            take(block[:cut])
            print(f"   {sum(map(len, readers)):,} rows", flush=True)
        if left.strip():
            take(left)

    reader, work, stars = (np.concatenate(part) for part in (readers, works, stars))
    keep = work >= 0
    reader, work, stars = reader[keep], work[keep], stars[keep]
    print(f"{len(reader):,} rows kept; {(stars > 0).sum():,} with stars; {reader.max() + 1:,} readers", flush=True)

    np.save(data / "reader.npy", reader)
    np.save(data / "work.npy", work)
    np.save(data / "stars.npy", stars)
    ids = sorted(work_number, key=work_number.get)
    (data / "work_ids.txt").write_text("\n".join(map(str, ids)) + "\n")
    shelved = np.bincount(work, minlength=len(ids))
    rated = np.bincount(work[stars > 0], minlength=len(ids))
    with open(data / "counts.tsv", "w") as out:
        for work_id, a, b in zip(ids, shelved, rated):
            out.write(f"{work_id}\t{a}\t{b}\n")
    for least in (10, 30, 50, 100, 200):
        chosen = shelved >= least
        print(f"   books with at least {least:3d} readers: {chosen.sum():9,}, holding {100 * shelved[chosen].sum() / shelved.sum():.1f}% of the rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
