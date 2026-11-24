"""The catalog: the books the model knows, as Open Library works.

The reading data names a book by a Goodreads work id; the app names it by an Open Library
work key ("/works/OL893415W"). `build` ties the two together without asking Open Library's
search API, which at one request a second would take days for half a million books:

  1. By ISBN. Most Goodreads editions carry an ISBN, and Open Library's editions dump says
     which work every ISBN belongs to. Each edition votes for a work; the work with the most
     votes wins.
  2. By title and author, for books with no usable ISBN (many are Kindle-only editions):
     the Open Library work with the same title by the same author.

Several Goodreads works can turn out to be one Open Library work; their readers are pooled.
A book that matches nothing is left out: the app could not show it.

The reverse happens too, and matters more. Open Library often has one book as several works,
duplicates nobody has merged, and a reader's shelf may hold any of them. So besides the one
work a book is shown as, the catalog lists every other work that passes the same tests
(`also`), and the model knows the book by all of those keys.

Everything here reads files written earlier (goodreads.slim, training/pack.py and
`python -m recommender.cli open-library`); nothing touches the network."""

import gzip
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from recommender import dumps, goodreads

HERE = Path(__file__).parent
OPEN_LIBRARY = HERE / "data" / "open_library"
CATALOG = HERE / "data" / "model" / "catalog.json.gz"

# A book needs this many readers in the data to be in the catalog. Fewer, and its vectors
# are mostly noise; more, and the long tail (poetry, small presses) drops out.
MIN_READERS = 30
# An ISBN names the book almost by itself, so with one the title only has to be plausible.
# Without one the match has to stand on title and author alone.
ISBN_SCORE, TITLE_SCORE = 60, 80
# Or nothing has to look alike at all, when this many of the book's ISBNs point at the same
# work: Open Library files "Kafka on the Shore" as 海辺のカフカ by 村上春樹.
ISBN_AGREE = 2
# When Open Library's title for a work is this unlike the English title readers know it by
# ("Män som hatar kvinnor"), the English one goes in the catalog.
ENGLISH_TITLE_BELOW = 50
# A duplicate record often has no author at all. It still counts as the same book when its
# title is this close to ours and long enough to be unlikely by chance.
BARE_SCORE, BARE_WORDS = 85, 4
# How many other Open Library keys a book can go by.
ALSO_KEPT = 12
# The data was collected in 2017 and holds books that were only announced then: thousands of
# readers shelved "The Winds of Winter" and almost nobody could rate it. A widely shelved
# book with no publication year that under this share of its readers rated is left out.
UNRELEASED_READERS, UNRELEASED_RATED = 500, 0.05
SERIES_NOTE = re.compile(r"\s*\([^()]*#[^()]*\)\s*$")
# The fields books.import_books reads, plus what training needs.
SOURCE = "UCSD Goodreads Book Graph (2017)"


@dataclass
class Public:
    """One Goodreads work, gathered from its editions."""

    work_id: str
    readers: int
    rated: int
    year: int | None = None
    # Titles, the most-rated edition's first; author names; and each ISBN-13 with the
    # ratings of the edition that carries it.
    titles: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    isbns: dict[str, int] = field(default_factory=dict)
    english: str = ""


def plain(text: str) -> str:
    """A title or name reduced to lowercase letters, digits and single spaces."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower().replace("&", " and ").replace("'", "")
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", text).split())


def title_forms(text: str) -> set[str]:
    """The plain title, with and without its subtitle, series note or leading article."""
    forms = {plain(text), plain(re.split(r"[:(\[]", text)[0])}
    forms |= {re.sub(r"^(the|a|an) ", "", form) for form in forms}
    return {form for form in forms if form}


def name_words(names: list[str]) -> set[str]:
    return {word for name in names for word in plain(name).split() if len(word) >= 3}


def same_author(ours: list[str], theirs: list[str]) -> bool:
    """Do two author lists share a name word? Loose on purpose ("Gilbert, Jack" is Jack Gilbert);
    it only ever confirms a match the title or an ISBN already suggests."""
    return bool(name_words(ours) & name_words(theirs))


def public_works(min_readers: int = MIN_READERS) -> dict[str, Public]:
    """The Goodreads works with enough readers, each with its titles, authors and ISBNs."""
    works = {work_id: Public(work_id, readers, rated) for work_id, (readers, rated) in goodreads.readers_per_work().items() if readers >= min_readers}
    with open(goodreads.DATA / "works.tsv") as source:
        for line in source:
            work_id, year, title = line.rstrip("\n").split("\t")
            if work_id in works:
                works[work_id].year = int(year) if year.lstrip("-").isdigit() and 0 < int(year) <= 2018 else None
                works[work_id].titles = [title] if title else []
    names = dict(line.rstrip("\n").split("\t", 1) for line in open(goodreads.DATA / "authors.tsv"))
    top: dict[str, int] = {}
    for _, work_id, isbn10, isbn13, language, ratings, title, writers in goodreads.editions():
        work = works.get(work_id)
        if work is None:
            continue
        ratings = int(ratings)
        for raw in (isbn10, isbn13):
            isbn = dumps.isbn13(raw) if raw else None
            if isbn:
                work.isbns[isbn] = max(work.isbns.get(isbn, 0), ratings + 1)
        if title and title not in work.titles:
            work.titles.append(title)
        # The title readers know the book by: its most-rated edition that is not marked as another language.
        if title and language[:2] in ("", "en") and ratings >= top.get(work_id, -1):
            top[work_id] = ratings
            work.english = title
        for author in writers.split(","):
            name = names.get(author)
            if name and name not in work.authors:
                work.authors.append(name)
    for work in works.values():
        # "The Three-Body Problem (Remembrance of Earth's Past, #1)" -> "The Three-Body Problem"
        english = work.english or (work.titles[0] if work.titles else "")
        work.english = SERIES_NOTE.sub("", english) or english
    return {work_id: work for work_id, work in works.items() if work.titles and not unreleased(work)}


def unreleased(work: Public) -> bool:
    return work.year is None and work.readers >= UNRELEASED_READERS and work.rated < UNRELEASED_RATED * work.readers


def wanted_isbns() -> set[str]:
    """Every ISBN in the Goodreads book list, as ISBN-13: what to look for in the editions dump."""
    found = set()
    for _, _, isbn10, isbn13, *_ in goodreads.editions():
        for raw in (isbn10, isbn13):
            isbn = dumps.isbn13(raw) if raw else None
            if isbn:
                found.add(isbn)
    return found


def isbn_votes(works: dict[str, Public]) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]], dict[str, int]]:
    """From the editions found in Open Library's dump, for each Goodreads work: the votes each
    Open Library work got (an ISBN votes with its edition's ratings) and how many ISBNs
    voted for it. Also a cover id seen on an edition of each Open Library work."""
    owner = {isbn: work.work_id for work in works.values() for isbn in work.isbns}
    votes: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    agree: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    covers: dict[str, int] = {}
    seen = set()
    with open(OPEN_LIBRARY / "editions.tsv") as source:
        for line in source:
            isbn, key, _, _, cover = line.rstrip("\n").split("\t")
            work_id = owner.get(isbn)
            if work_id is not None and (isbn, key) not in seen:
                seen.add((isbn, key))
                votes[work_id][key] += works[work_id].isbns[isbn]
                agree[work_id][key] += 1
                if cover != "0":
                    covers.setdefault(key, int(cover))
    return votes, agree, covers


def read_open_library() -> tuple[dict[str, tuple[int, str, list[str], int]], dict[str, str]]:
    """The Open Library works and author names kept by `cli open-library`:
    work key -> (revision, title, author keys, cover id), and author key -> name."""
    works = {}
    with open(OPEN_LIBRARY / "works.tsv") as source:
        for line in source:
            key, revision, title, authors, cover = line.rstrip("\n").split("\t")
            works[key] = (int(revision), title, authors.split(",") if authors else [], int(cover))
    names = dict(line.rstrip("\n").split("\t", 1) for line in open(OPEN_LIBRARY / "authors.tsv"))
    return works, names


def build(min_readers: int = MIN_READERS) -> dict:
    """Match every Goodreads work with enough readers to an Open Library work and write the catalog."""
    from scans import matching
    from scans.schema import ShelfBook

    public = public_works(min_readers)
    votes, agree, edition_cover = isbn_votes(public)
    library, names = read_open_library()
    by_title: dict[str, list[str]] = defaultdict(list)
    for key, (_, title, _, _) in library.items():
        for form in title_forms(title):
            by_title[form].append(key)

    def author_names(key: str) -> list[str]:
        return [names[a] for a in library[key][2] if a in names]

    words_of: dict[str, set[str]] = {}

    def by_same_author(work_words: set[str], key: str, only: str | None = None) -> bool:
        """same_author for an Open Library work (or just one of its authors), with each
        author's name words worked out only once."""
        for author in library[key][2] if only is None else [only]:
            if author not in words_of:
                words_of[author] = name_words([names[author]]) if author in names else set()
            if work_words & words_of[author]:
                return True
        return False

    def fits(work: Public, key: str) -> int:
        """0-100: how well an Open Library work fits a Goodreads one, on its best title."""
        doc = dict(title=library[key][1], author_name=author_names(key))
        return max(matching.score_doc(ShelfBook(title=title, authors=work.authors[:1]), doc) for title in work.titles[:6])

    # For every Goodreads work, the Open Library works that are this book: the first is the
    # one it is shown as, the rest are duplicates of it.
    same: dict[str, list[str]] = {}
    how: dict[str, str] = {}
    for work in public.values():
        # 1. The works its ISBNs point at, most votes first, when several ISBNs agree or
        #    Open Library's record is plausibly this book.
        mine = name_words(work.authors)
        ranked = sorted(votes.get(work.work_id, {}).items(), key=lambda kv: -kv[1])
        agreed = agree.get(work.work_id, {})
        by_isbn = [key for key, _ in ranked[:4] if key in library and (agreed[key] >= ISBN_AGREE or by_same_author(mine, key) or fits(work, key) >= ISBN_SCORE)]
        # 2. The works with its title by its author: the best fit first, then the most edited
        #    record (duplicates of a well-known book are barely touched).
        titled = {key for title in work.titles[:6] for form in title_forms(title) for key in by_title.get(form, ())} - set(by_isbn)
        scored = [(fits(work, key), library[key][0], key) for key in titled if by_same_author(mine, key)]
        by_name = [key for score, _, key in sorted(scored, reverse=True) if score >= TITLE_SCORE]
        # 3. Records with that title and no author at all: never what the book is shown as.
        bare = [key for key in titled if not library[key][2] and len(plain(library[key][1]).split()) >= BARE_WORDS and fits(work, key) >= BARE_SCORE]
        if by_isbn or by_name:
            same[work.work_id] = by_isbn + by_name + bare
            how[work.work_id] = "isbn" if by_isbn else "title"

    books: dict[str, dict] = {}
    for work in sorted(public.values(), key=lambda work: -work.readers):
        if work.work_id not in same:
            continue
        key = same[work.work_id][0]
        book = books.get(key)
        if book is None:
            _, title, authors, cover = library[key]
            authors = [a for a in authors if a in names]
            # Open Library lists translators and narrators as authors too. When the public data
            # knows who wrote the book, only they are kept.
            wrote = [a for a in authors if by_same_author(name_words(work.authors), key, only=a)]
            authors = wrote or authors
            shown = [names[a] for a in authors]
            # Open Library titles a work in its original language ("Män som hatar kvinnor") and
            # often in a catalogue's lower case ("Night sky with exit wounds"). When its title is
            # nothing like the English one, or the same but for such details, the English one is shown.
            if matching.title_similarity(work.english, title) < ENGLISH_TITLE_BELOW or title_forms(work.english) & title_forms(title):
                title = work.english
            # The same for a first author written in another script.
            if shown and not plain(shown[0]) and work.authors:
                shown[0] = work.authors[0]
            # The search API, which the rest of the app imports books from, writes an author's key without its "/authors/".
            book = books[key] = dict(key=key, title=title, author_key=[a.rsplit("/", 1)[-1] for a in authors], author_name=shown, also=[], works=[], readers=0)
            if cover or key in edition_cover:
                book["cover_i"] = cover or edition_cover[key]
            if work.year:
                book["first_publish_year"] = work.year
        book["works"].append(work.work_id)
        book["readers"] += work.readers
    # A duplicate goes to the most-read book that claims it, and never if it is a book in its own right.
    taken = set(books)
    for book in books.values():
        for work_id in book["works"]:
            for key in same[work_id][1:]:
                if key not in taken and len(book["also"]) < ALSO_KEPT:
                    book["also"].append(key)
                    taken.add(key)

    via = list(how.values())
    stats = dict(considered=len(public), by_isbn=via.count("isbn"), by_title=via.count("title"), books=len(books), also=sum(len(b["also"]) for b in books.values()),
                 readers_kept=sum(b["readers"] for b in books.values()), readers_all=sum(w.readers for w in public.values()))
    CATALOG.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(CATALOG, "wt", encoding="utf-8") as out:
        json.dump(dict(source=SOURCE, made=date.today().isoformat(), min_readers=min_readers, stats=stats, books=list(books.values())), out, ensure_ascii=False, separators=(",", ":"))
    missed = [work for work in sorted(public.values(), key=lambda work: -work.readers) if work.work_id not in same]
    stats["examples_missed"] = [f"{work.english} ({', '.join(work.authors[:1])}; {work.readers:,} readers)" for work in missed[:10]]
    return stats


def read() -> dict:
    """The catalog: {"source", "made", "books": [...]}. A book's place in the list is its row in the model."""
    with gzip.open(CATALOG, "rt", encoding="utf-8") as source:
        return json.load(source)
