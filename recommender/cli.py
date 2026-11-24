"""Commands for the recommender's offline data, in the order they are run.

    python -m recommender.cli download        fetch the public reading data (6.6 GB) and slim its book list
    python -m recommender.training.pack       count readers per book and pack who-shelved-what   (needs numpy)
    python -m recommender.cli open-library    find those books in Open Library's bulk files (hours; nothing big is kept)
    python -m recommender.cli match           tie each book to an Open Library work -> data/model/catalog.json.gz
    python -m recommender.training.train      train the book vectors -> data/model/                (needs PyTorch)
    python -m recommender.cli load            put the catalog and the trained model into the database

Everything is written under recommender/data/, which git ignores: the reading data may not
be redistributed, and the model is too large for git. Only `load` touches a database (the one
DATABASE_URL names), and it is the only step anyone needs who has been handed data/model/.
recommender/training/README.md walks through all of it."""

import argparse
import json
import sys
import time
from array import array

from recommender import catalog, dumps, goodreads

LOAD_CHUNK = 500
MODEL_FILES = ("catalog.json.gz", "model.json", "vectors.bin", "neighbours.bin")


def download() -> int:
    goodreads.download()
    goodreads.slim()
    return 0


# --- open-library -----------------------------------------------------------------------------


def progress(size: int):
    began = time.time()

    def report(offset: int) -> None:
        took = time.time() - began
        print(f"   {offset / 1e9:5.2f} of {size / 1e9:.1f} GB, about {(size - offset) / (offset / took) / 60:.0f} min left", flush=True)

    return report


def dump_lines(kind: str):
    """A dump's lines: from data/open_library/ol_dump_<kind>.txt.gz when someone saved it there, else off the network."""
    saved = catalog.OPEN_LIBRARY / f"ol_dump_{kind}.txt.gz"
    if saved.exists():
        print(f"{kind}: reading {saved.name}", flush=True)
        return dumps.local_lines(saved)
    url, size = dumps.resolve(kind)
    print(f"{kind}: streaming {url} ({size / 1e9:.1f} GB)", flush=True)
    return dumps.lines(url, size, progress(size))


def write(name: str, rows) -> int:
    """Write rows to data/open_library/<name>, under a temporary name until all of them are in."""
    part = catalog.OPEN_LIBRARY / (name + ".part")
    count = 0
    with open(part, "w") as out:
        for row in rows:
            out.write("\t".join(map(str, row)) + "\n")
            count += 1
    part.replace(catalog.OPEN_LIBRARY / name)
    return count


def open_library() -> int:
    """Three passes over Open Library's dumps, each keeping a small table. A table that is
    already there is not made again, so an interrupted run picks up at the next one."""
    catalog.OPEN_LIBRARY.mkdir(parents=True, exist_ok=True)
    if not (catalog.OPEN_LIBRARY / "editions.tsv").exists():
        wanted = catalog.wanted_isbns()
        print(f"looking for {len(wanted):,} ISBNs", flush=True)
        print(f"editions.tsv: {write('editions.tsv', dumps.editions_with(wanted, dump_lines('editions'))):,} editions found")

    public = catalog.public_works()
    if not (catalog.OPEN_LIBRARY / "works.tsv").exists():
        # The works the ISBNs point at, and every work with the title of one of our books: the
        # match for a book no ISBN found, and the duplicates of every book.
        votes, _, _ = catalog.isbn_votes(public)
        keys = {key for candidates in votes.values() for key in sorted(candidates, key=candidates.get, reverse=True)[:4]}
        titles = {form for work in public.values() for title in work.titles[:6] for form in catalog.title_forms(title)}
        print(f"looking for {len(keys):,} works by key and {len(titles):,} titles", flush=True)
        wanted_title = lambda title: not titles.isdisjoint(catalog.title_forms(title))
        print(f"works.tsv: {write('works.tsv', dumps.works_with(keys, wanted_title, dump_lines('works'))):,} works kept")

    if not (catalog.OPEN_LIBRARY / "authors.tsv").exists():
        with open(catalog.OPEN_LIBRARY / "works.tsv") as source:
            keys = {author for line in source for author in line.rstrip("\n").split("\t")[3].split(",") if author}
        print(f"looking for {len(keys):,} authors", flush=True)
        print(f"authors.tsv: {write('authors.tsv', dumps.authors_with(keys, dump_lines('authors'))):,} authors kept")
    return 0


# --- match ------------------------------------------------------------------------------------


def match() -> int:
    stats = catalog.build()
    matched = stats["by_isbn"] + stats["by_title"]
    print(f"{stats['considered']:,} books have at least {catalog.MIN_READERS} readers")
    print(f"matched {matched:,} ({100 * matched / stats['considered']:.1f}%): {stats['by_isbn']:,} by ISBN, {stats['by_title']:,} by title and author")
    print(f"they are {stats['books']:,} Open Library works, holding {100 * stats['readers_kept'] / stats['readers_all']:.1f}% of the readers, and go by {stats['also']:,} other keys as well")
    print("the most-read books left out:", "; ".join(stats["examples_missed"]))
    print(f"written to {catalog.CATALOG} ({catalog.CATALOG.stat().st_size / 1e6:.1f} MB)")
    return 0


# --- load -------------------------------------------------------------------------------------


def read_model() -> tuple[dict, list[dict], bytes, bytes]:
    """The trained model's files: its description, the catalog's books, and the two tables as bytes."""
    folder = catalog.CATALOG.parent
    missing = [name for name in MODEL_FILES if not (folder / name).exists()]
    if missing:
        raise SystemExit(f"recommender/data/model/ is missing {', '.join(missing)}. Get the folder from whoever trained the model, or see recommender/training/README.md.")
    meta = json.loads((folder / "model.json").read_text())
    data = catalog.read()
    if meta["books"] != len(data["books"]) or meta["catalog_made"] != data["made"]:
        raise SystemExit("data/model/model.json was trained on a different catalog than data/model/catalog.json.gz; train again.")
    return meta, data["books"], (folder / "vectors.bin").read_bytes(), (folder / "neighbours.bin").read_bytes()


def model_rows(meta: dict, docs: list[dict], ids: dict[str, int], vectors: bytes, neighbours: bytes):
    """One BookVector row per catalog book. vectors.bin is every book's picks_up vector and
    then every book's enjoys vector, 2-byte floats; neighbours.bin is `neighbours` 4-byte row
    numbers per book."""
    count, width, near_width = meta["books"], 2 * meta["dims"], 4 * meta["neighbours"]
    if len(vectors) != 2 * count * width or len(neighbours) != count * near_width:
        raise SystemExit("data/model/vectors.bin or neighbours.bin is not the size model.json describes; train again.")
    for row, doc in enumerate(docs):
        near = array("i")
        near.frombytes(neighbours[row * near_width : (row + 1) * near_width])
        author = (doc.get("author_key") or [doc["key"]])[0]
        yield row, ids[doc["key"]], author, vectors[row * width : (row + 1) * width], vectors[(count + row) * width : (count + row + 1) * width], near.tolist()


def load() -> int:
    """Put every catalog book in the database (so a pick always has a book page to open), then
    swap in the trained model. books.import_books skips books that are already there, and
    the model is replaced in one transaction, so running this again is harmless."""
    from sqlmodel import Session, func, select

    import books
    from database import engine
    from models import Book
    from recommender import store

    meta, docs, vectors, neighbours = read_model()
    print(f"database: {engine.url.render_as_string(hide_password=True)}", flush=True)
    with Session(engine) as session:
        before = session.exec(select(func.count()).select_from(Book)).one()
        for start in range(0, len(docs), LOAD_CHUNK):
            books.import_books(session, docs[start : start + LOAD_CHUNK])
            session.commit()
            if (start // LOAD_CHUNK) % 100 == 99:
                print(f"   books: {start + LOAD_CHUNK:,} of {len(docs):,}", flush=True)
        after = session.exec(select(func.count()).select_from(Book)).one()
        print(f"{len(docs):,} catalog books; {after - before:,} were new, the database now has {after:,}", flush=True)
        ids = dict(session.exec(select(Book.open_library_key, Book.id).where(Book.open_library_key.is_not(None))).all())
        # The other Open Library keys each book goes by; a key that is a catalog book itself never is one.
        shown = {doc["key"] for doc in docs}
        aliases = {key: row for row, doc in enumerate(docs) for key in doc.get("also", ()) if key not in shown}
        count = store.replace(session, meta["made"], meta["source"], meta["dims"], meta["typical"], meta["popular"], model_rows(meta, docs, ids, vectors, neighbours), aliases.items())
        session.commit()
    print(f"model of {meta['made']} loaded: {count:,} books ({len(aliases):,} other keys), {meta['dims']} numbers per vector, {meta['neighbours']} neighbours each")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("download", help="fetch the public reading data and slim its book list")
    commands.add_parser("open-library", help="find the books in Open Library's bulk files")
    commands.add_parser("match", help="tie each book to an Open Library work and write the catalog")
    commands.add_parser("load", help="put the catalog and the trained model into the database")
    args = parser.parse_args()
    return {"download": download, "open-library": open_library, "match": match, "load": load}[args.command]()


if __name__ == "__main__":
    sys.exit(main())
