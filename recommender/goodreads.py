"""The public reading data the book vectors are trained on.

The UCSD Goodreads Book Graph: 2.36 million editions, 876,000 readers and 229 million
"reader shelved this book" rows (almost half with a star rating), collected from public
shelves in late 2017. It is for academic use only and must not be redistributed, so nothing
from it is committed: the files go to recommender/data/goodreads/, which git ignores.
https://mengtingwan.github.io/data/goodreads

Two things to know about it:
  - It ends in 2017. A book published later is simply not in it.
  - It counts editions. "Dune" is dozens of editions with separate ids; `works.tsv` and the
    work id on every edition say which editions are the same book."""

import gzip
import json
from pathlib import Path

from recommender import dumps

DATA = Path(__file__).parent / "data" / "goodreads"
SOURCE = "https://mcauleylab.ucsd.edu/public_datasets/gdrive/goodreads/"
# The book list (editions, works, authors), then who shelved what, with its two id tables.
FILES = ("goodreads_book_works.json.gz", "goodreads_book_authors.json.gz", "goodreads_books.json.gz", "book_id_map.csv", "goodreads_interactions.csv")


def download() -> None:
    """Fetch the raw files (6.6 GB). Files already complete are left alone."""
    DATA.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        dumps.save(SOURCE + name, DATA / name)
        print(f"{name}: {(DATA / name).stat().st_size / 1e9:.2f} GB", flush=True)


def clean(text: str) -> str:
    return " ".join(text.split())


def slim() -> None:
    """Cut the book list down to the columns anything here reads, as three small tables:

        works.tsv      work id, year first published, original title
        authors.tsv    author id, name
        editions.tsv   edition id, work id, ISBN-10, ISBN-13, language, ratings, title, author ids
    """
    with gzip.open(DATA / "goodreads_book_works.json.gz", "rt") as source, open(DATA / "works.tsv", "w") as out:
        for line in source:
            work = json.loads(line)
            out.write("\t".join([work["work_id"], work["original_publication_year"], clean(work["original_title"])]) + "\n")
    with gzip.open(DATA / "goodreads_book_authors.json.gz", "rt") as source, open(DATA / "authors.tsv", "w") as out:
        for line in source:
            author = json.loads(line)
            out.write(author["author_id"] + "\t" + clean(author["name"]) + "\n")
    count = 0
    with gzip.open(DATA / "goodreads_books.json.gz", "rt") as source, open(DATA / "editions.tsv", "w") as out:
        for line in source:
            book = json.loads(line)
            # Translators, illustrators and the like have a role; the writers have none.
            writers = [a["author_id"] for a in book["authors"] if not a["role"]] or [a["author_id"] for a in book["authors"]]
            fields = [book["book_id"], book["work_id"], book["isbn"], book["isbn13"], book["language_code"], book["ratings_count"] or "0", book["title_without_series"] or book["title"], ",".join(writers)]
            out.write("\t".join(clean(field).replace(" ", "") if n in (2, 3) else clean(field) for n, field in enumerate(fields)) + "\n")
            count += 1
            if count % 500_000 == 0:
                print(f"   {count:,} editions", flush=True)
    print(f"book list: {count:,} editions", flush=True)


def editions():
    """Every edition as (edition id, work id, ISBN-10, ISBN-13, language, ratings, title, author ids)."""
    with open(DATA / "editions.tsv") as source:
        for line in source:
            fields = line.rstrip("\n").split("\t")
            if len(fields) == 8 and fields[1]:
                yield fields


def readers_per_work() -> dict[str, tuple[int, int]]:
    """For each work, how many readers shelved it and how many of them rated it
    (counts.tsv, written by training/pack.py)."""
    with open(DATA / "counts.tsv") as source:
        return {work_id: (int(shelved), int(rated)) for work_id, shelved, rated in (line.split("\t") for line in source)}
