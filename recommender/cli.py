"""Commands for the recommender's offline data.

    python -m recommender.cli download                 fetch the public ratings (goodbooks-10k) into recommender/data/
    python -m recommender.cli match [--sample N]       match its books to Open Library works -> recommender/model/catalog.json.gz
    python -m recommender.cli load-catalog             import the matched books into the database (safe to rerun)

The ratings and the matching cache stay out of git (recommender/data/). The catalog is committed,
so nobody else has to run `download` or `match`; they only run `load-catalog` once per database."""

import argparse
import csv
import gzip
import json
import random
import re
import sys
import time
from datetime import date
from pathlib import Path

import httpx

HERE = Path(__file__).parent
DATA = HERE / "data"
CATALOG = HERE / "model" / "catalog.json.gz"
SOURCE = "https://raw.githubusercontent.com/zygmuntz/goodbooks-10k/master/"
FILES = ("ratings.csv", "books.csv")

# How many ISBNs go into one Open Library search. Each answer lists every ISBN of the works
# it found, which can be hundreds, so bigger batches make very large responses.
ISBN_BATCH = 20
# An ISBN names the book almost by itself, so the title only has to be plausible. Without an
# ISBN the match has to stand on title and author alone (scans.matching.MATCHED_AT).
ISBN_TITLE_SCORE = 60
# When Open Library's title for a work is this unlike the public data's English title, the
# English one goes in the catalog.
ENGLISH_TITLE_BELOW = 50
# The fields books.import_books reads. The rest of a search doc (above all its ISBN list) is dropped.
KEPT = ("key", "title", "author_key", "author_name", "cover_i", "first_publish_year")
LOAD_CHUNK = 500


# --- download ---------------------------------------------------------------------------------


def download() -> int:
    DATA.mkdir(exist_ok=True)
    for name in FILES:
        path = DATA / name
        if path.exists() and path.stat().st_size:
            print(f"{name}: already here ({path.stat().st_size / 1e6:.1f} MB)")
            continue
        with httpx.stream("GET", SOURCE + name, follow_redirects=True, timeout=60) as response:
            response.raise_for_status()
            with open(path, "wb") as out:
                for chunk in response.iter_bytes():
                    out.write(chunk)
        print(f"{name}: downloaded ({path.stat().st_size / 1e6:.1f} MB)")
    return 0


# --- match ------------------------------------------------------------------------------------


def isbn13(isbn10: str) -> str:
    digits = "978" + isbn10[:9]
    check = (10 - sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(digits)) % 10) % 10
    return digits + str(check)


def public_books() -> list[dict]:
    """The 10,000 books of the public data, cleaned up for matching."""
    path = DATA / "books.csv"
    if not path.exists():
        raise SystemExit("recommender/data/books.csv is missing; run `python -m recommender.cli download` first")
    books = []
    for row in csv.DictReader(open(path, newline="", encoding="utf-8")):
        # The file lost leading zeros on ISBN-10s, and its ISBN-13 column is rounded, so only the ISBN-10 is used.
        isbn = row["isbn"].strip().upper()
        isbn = isbn.zfill(10) if isbn else None
        books.append(
            dict(
                book_id=int(row["book_id"]),
                isbn=isbn if isbn and re.fullmatch(r"\d{9}[\dX]", isbn) else None,
                # "The Hunger Games (The Hunger Games, #1)" -> "The Hunger Games"
                title=re.sub(r"\s*\([^()]*#[^()]*\)\s*$", "", row["title"]).strip() or row["title"],
                original_title=row["original_title"].strip(),
                authors=[a.strip() for a in row["authors"].split(",") if a.strip()],
                ratings_count=int(row["ratings_count"] or 0),
            )
        )
    return books


def throttle_open_library() -> float:
    """Keep every search this process makes under Open Library's rate limit. Returns the gap in seconds."""
    import open_library
    from settings import settings

    gap = 1 / 3 if settings.open_library_contact else 1.0
    search, last = open_library._search, [0.0]

    def polite(params: dict) -> list[dict]:
        wait = last[0] + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            return search(params)
        finally:
            last[0] = time.monotonic()

    open_library._search = polite
    return gap


def best_doc(book: dict, docs: list[dict]) -> tuple[dict | None, int]:
    """The doc that fits a public book best, judged on its listed title and its original title."""
    from scans import matching
    from scans.schema import ShelfBook

    best, best_score = None, -1
    for doc in docs:
        for title in {book["title"], book["original_title"]} - {""}:
            score = matching.score_doc(ShelfBook(title=title, authors=book["authors"][:1]), doc)
            if score > best_score:
                best, best_score = doc, score
    return best, best_score


def by_isbn(batch: list[dict]) -> dict[int, dict]:
    """One search for a batch of ISBNs. Returns the work found for each book id that got one."""
    import open_library

    wanted = {form: b for b in batch for form in (b["isbn"], isbn13(b["isbn"]))}
    try:
        docs = open_library._search({"q": "isbn:(" + " OR ".join(wanted) + ")", "limit": 100})
    except httpx.HTTPError as e:
        print(f"   ISBN search failed ({e}); these fall through to the title search", file=sys.stderr)
        return {}
    candidates: dict[int, list[dict]] = {}
    for doc in docs:
        for form in set(doc.get("isbn") or []) & wanted.keys():
            candidates.setdefault(wanted[form]["book_id"], []).append(doc)
    found = {}
    for book in batch:
        doc, score = best_doc(book, candidates.get(book["book_id"], []))
        if doc is not None and score >= ISBN_TITLE_SCORE:
            found[book["book_id"]] = doc
    return found


def by_title(book: dict) -> dict | None:
    """The title-and-author search the shelf scanner uses, accepted only when it is sure."""
    from models import MatchState
    from scans import matching
    from scans.schema import ShelfBook

    for title in dict.fromkeys([book["title"], book["original_title"]]):
        if not title:
            continue
        result = matching.match(ShelfBook(title=title, authors=book["authors"][:1], confidence="high"))
        if result.state == MatchState.MATCHED.value:
            return next(d for d in result.candidates if d["key"] == result.selected_key)
    return None


def match(sample: int | None) -> int:
    books = public_books()
    if sample:
        books = random.Random(0).sample(books, sample)
    gap = throttle_open_library()
    cache_path = DATA / "match_cache.json"
    # book id -> {"doc": {...} | None, "via": "isbn" | "title" | None, "done": bool}; "done" is
    # false while a book has only been through the ISBN search.
    cache: dict[str, dict] = json.loads(cache_path.read_text()) if cache_path.exists() else {}

    def save() -> None:
        cache_path.write_text(json.dumps(cache))

    def keep(doc: dict) -> dict:
        return {k: doc[k] for k in KEPT if doc.get(k) is not None}

    todo = [b for b in books if str(b["book_id"]) not in cache and b["isbn"]]
    print(f"{len(books)} books; {len(todo)} to look up by ISBN, about {len(todo) / ISBN_BATCH * gap / 60:.0f} min", flush=True)
    for start in range(0, len(todo), ISBN_BATCH):
        batch = todo[start : start + ISBN_BATCH]
        found = by_isbn(batch)
        for b in batch:
            doc = found.get(b["book_id"])
            cache[str(b["book_id"])] = dict(doc=keep(doc) if doc else None, via="isbn" if doc else None, done=doc is not None)
        if (start // ISBN_BATCH) % 25 == 24:
            save()
            print(f"   ISBN: {start + len(batch)}/{len(todo)}", flush=True)
    save()

    todo = [b for b in books if not cache.get(str(b["book_id"]), {}).get("done")]
    print(f"{len(todo)} left for the title search, up to {len(todo) * 3 * gap / 60:.0f} min", flush=True)
    for n, b in enumerate(todo, 1):
        doc = by_title(b)
        cache[str(b["book_id"])] = dict(doc=keep(doc) if doc else None, via="title" if doc else None, done=True)
        if n % 50 == 0:
            save()
            print(f"   title: {n}/{len(todo)}", flush=True)
    save()

    rows = [(b, cache[str(b["book_id"])]) for b in books]
    via_isbn = sum(1 for _, c in rows if c["via"] == "isbn")
    via_title = sum(1 for _, c in rows if c["via"] == "title")
    print(f"\nmatched {via_isbn + via_title}/{len(rows)} ({100 * (via_isbn + via_title) / len(rows):.1f}%): {via_isbn} by ISBN, {via_title} by title and author")
    missed = [b for b, c in rows if c["doc"] is None]
    print("examples not matched:", "; ".join(f"{b['title']} ({', '.join(b['authors'][:1])})" for b in missed[:8]))
    if sample:
        print("(sample run: nothing written; the results are cached for the full run)")
        return 0

    # Several public editions can be the same Open Library work: keep one entry per work, and
    # remember every public id it stands for so their ratings can be pooled in training.
    from scans import matching

    works: dict[str, dict] = {}
    for b, c in sorted(rows, key=lambda row: -row[0]["ratings_count"]):
        if c["doc"] is None:
            continue
        doc = dict(c["doc"])
        # Open Library titles a work in its original language ("Män som hatar kvinnor"); the
        # public data has the English title readers know it by.
        if matching.title_similarity(b["title"], doc.get("title", "")) < ENGLISH_TITLE_BELOW:
            doc["title"] = b["title"]
        work = works.setdefault(doc["key"], dict(doc, book_ids=[], ratings_count=0))
        work["book_ids"].append(b["book_id"])
        work["ratings_count"] += b["ratings_count"]
    CATALOG.parent.mkdir(exist_ok=True)
    with gzip.open(CATALOG, "wt", encoding="utf-8") as out:
        json.dump(dict(source="goodbooks-10k", made=date.today().isoformat(), books=list(works.values())), out, ensure_ascii=False, separators=(",", ":"))
    print(f"{len(works)} works written to {CATALOG.relative_to(HERE.parent)} ({via_isbn + via_title - len(works)} editions merged, {CATALOG.stat().st_size / 1e6:.1f} MB)")
    return 0


# --- load-catalog -----------------------------------------------------------------------------


def read_catalog() -> list[dict]:
    with gzip.open(CATALOG, "rt", encoding="utf-8") as f:
        return json.load(f)["books"]


def load_catalog() -> int:
    """Put every catalog book in the database, so a pick always has a book page to open.
    books.import_books skips books that are already there, so running this again is harmless."""
    from sqlmodel import Session, func, select

    import books
    from database import engine
    from models import Book

    docs = read_catalog()
    with Session(engine) as session:
        before = session.exec(select(func.count()).select_from(Book)).one()
        for start in range(0, len(docs), LOAD_CHUNK):
            books.import_books(session, docs[start : start + LOAD_CHUNK])
            session.commit()
        after = session.exec(select(func.count()).select_from(Book)).one()
    print(f"{len(docs)} catalog books; {after - before} were new, the database now has {after}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("download", help="fetch the public ratings")
    matcher = commands.add_parser("match", help="match the public books to Open Library works")
    matcher.add_argument("--sample", type=int, help="try this many random books and print the hit rate, without writing the catalog")
    commands.add_parser("load-catalog", help="import the catalog's books into the database")
    args = parser.parse_args()
    if args.command == "download":
        return download()
    if args.command == "match":
        return match(args.sample)
    return load_catalog()


if __name__ == "__main__":
    sys.exit(main())
