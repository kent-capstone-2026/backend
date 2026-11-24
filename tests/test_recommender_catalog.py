"""The recommender's offline steps on tiny made-up files: reading Open Library's dumps,
tying Goodreads books to Open Library works, and loading a trained model into the database."""

import gzip
import json
import struct

import pytest
from sqlmodel import func, select

from models import Author, Book, BookVector, WorkAlias
from recommender import catalog, cli, dumps, goodreads, store

DUNE, DUNE_AUDIO, TATTOO = "0441013597", "9781427201430", "9780307454546"
KAFKA, KAFKA_PAPERBACK, MISFILED, UNRELEASED = "9781400079278", "0099458322", "9780000000088", "9780000000099"


def dump_line(kind: str, key: str, revision: int, record: dict) -> bytes:
    return "\t".join([f"/type/{kind}", key, str(revision), "2026-01-01T00:00:00", json.dumps(record)]).encode()


# --- Open Library's dumps ---------------------------------------------------------------------


def test_any_isbn_becomes_its_thirteen_digit_form():
    assert dumps.isbn13("0441013597") == "9780441013593"
    assert dumps.isbn13("0-441-01359-7") == "9780441013593"
    assert dumps.isbn13("978-0441013593") == "9780441013593"
    assert dumps.isbn13("080442957x") == "9780804429573"
    assert dumps.isbn13("B00B7NPRY8") is None and dumps.isbn13("") is None


def test_only_editions_with_a_wanted_isbn_are_kept():
    source = [
        dump_line("edition", "/books/OL1M", 3, {"title": "Dune", "isbn_10": [DUNE], "works": [{"key": "/works/OL1W"}], "languages": [{"key": "/languages/eng"}], "covers": [-1, 21]}),
        dump_line("edition", "/books/OL2M", 1, {"title": "Something else", "isbn_13": ["9780000000002"], "works": [{"key": "/works/OL9W"}]}),
        dump_line("edition", "/books/OL3M", 1, {"title": "No ISBN at all", "works": [{"key": "/works/OL8W"}]}),
        dump_line("edition", "/books/OL4M", 1, {"title": "An orphan", "isbn_13": [TATTOO]}),
    ]
    assert list(dumps.editions_with({dumps.isbn13(DUNE), TATTOO}, source)) == [("9780441013593", "/works/OL1W", "/books/OL1M", "eng", 21)]


def test_works_are_kept_by_key_or_by_title():
    source = [
        dump_line("work", "/works/OL1W", 50, {"title": "Dune", "authors": [{"author": {"key": "/authors/OL1A"}}, {"author": {"key": "/authors/OL1A"}}], "covers": [21]}),
        dump_line("work", "/works/OL3W", 9, {"title": "Night Sky with \"Exit\" Wounds", "authors": [{"author": "/authors/OL3A"}]}),
        dump_line("work", "/works/OL7W", 2, {"title": "Nobody asked for this"}),
    ]
    kept = list(dumps.works_with({"/works/OL1W"}, lambda title: title.startswith("Night Sky"), source))
    assert kept == [("/works/OL1W", 50, "Dune", "/authors/OL1A", 21), ("/works/OL3W", 9, 'Night Sky with "Exit" Wounds', "/authors/OL3A", 0)]


def test_authors_are_kept_by_key():
    source = [dump_line("author", "/authors/OL1A", 4, {"name": "Frank  Herbert"}), dump_line("author", "/authors/OL2A", 1, {"name": "Someone Else"})]
    assert list(dumps.authors_with({"/authors/OL1A"}, source)) == [("/authors/OL1A", "Frank Herbert")]


# --- the catalog ------------------------------------------------------------------------------


def test_titles_and_names_are_compared_loosely():
    assert catalog.plain("Män som hatar kvinnor & Co.") == "man som hatar kvinnor and co"
    assert catalog.plain("A Room of One's Own") == catalog.plain("A room of ones own") == "a room of ones own"
    assert catalog.title_forms("The Great Fires: Poems, 1982-1992") == {"the great fires poems 1982 1992", "great fires poems 1982 1992", "the great fires", "great fires"}
    assert catalog.same_author(["Gilbert, Jack"], ["Jack Gilbert"]) and not catalog.same_author(["Jack Gilbert"], ["Linda Gregg"])
    assert not catalog.same_author([], ["Jack Gilbert"])


@pytest.fixture
def tiny_files(tmp_path, monkeypatch):
    """Six Goodreads works and what Open Library's dumps would say about them."""
    public, library = tmp_path / "goodreads", tmp_path / "open_library"
    public.mkdir()
    library.mkdir()
    monkeypatch.setattr(goodreads, "DATA", public)
    monkeypatch.setattr(catalog, "OPEN_LIBRARY", library)
    monkeypatch.setattr(catalog, "CATALOG", tmp_path / "model" / "catalog.json.gz")

    def table(path, rows):
        path.write_text("".join("\t".join(map(str, row)) + "\n" for row in rows))

    table(public / "counts.tsv", [("w1", 100, 60), ("w2", 50, 30), ("w3", 40, 20), ("w4", 5, 1), ("w5", 60, 10), ("w6", 30, 9), ("w7", 45, 30), ("w8", 35, 2), ("w9", 600, 3)])
    table(public / "works.tsv", [("w1", 1965, "Dune"), ("w2", 2005, "Män som hatar kvinnor"), ("w3", 2016, ""), ("w4", 1999, "Too few readers"), ("w5", 2001, "Nowhere to be found"), ("w6", "", "Dune"), ("w7", 2002, ""), ("w8", 2011, ""), ("w9", "", "The Winds of Winter")])
    table(public / "authors.tsv", [("a1", "Frank Herbert"), ("a2", "Stieg Larsson"), ("a3", "Ocean Vuong"), ("a5", "Nobody Known"), ("a7", "Haruki Murakami"), ("a8", "Jane Roe")])
    table(public / "editions.tsv", [
        ("e1", "w1", DUNE, "", "eng", 500, "Dune", "a1"),
        ("e2", "w1", "", "", "", 20, "Dune (40th Anniversary Edition)", "a1"),
        ("e3", "w2", "", TATTOO, "eng", 900, "The Girl with the Dragon Tattoo", "a2"),
        ("e4", "w3", "", "", "eng", 70, "Night Sky with Exit Wounds", "a3"),
        ("e5", "w4", "", "9780000000040", "eng", 3, "Too few readers", "a5"),
        ("e6", "w5", "", "", "eng", 9, "Nowhere to be found", "a5"),
        ("e7", "w6", "", DUNE_AUDIO, "eng", 40, "Dune", "a1"),
        ("e8", "w7", "", KAFKA, "eng", 300, "Kafka on the Shore", "a7"),
        ("e9", "w7", KAFKA_PAPERBACK, "", "eng", 200, "Kafka on the Shore", "a7"),
        ("e10", "w8", "", MISFILED, "eng", 30, "Some Novel", "a8"),
        ("e11", "w9", "", UNRELEASED, "eng", 3, "The Winds of Winter", "a1"),
    ])
    table(library / "editions.tsv", [
        (dumps.isbn13(DUNE), "/works/OL1W", "/books/OL1M", "eng", 0),
        (TATTOO, "/works/OL2W", "/books/OL2M", "eng", 77),
        (DUNE_AUDIO, "/works/OL1W", "/books/OL6M", "eng", 0),
        (KAFKA, "/works/OL8W", "/books/OL8M", "eng", 0),
        (dumps.isbn13(KAFKA_PAPERBACK), "/works/OL8W", "/books/OL9M", "eng", 0),
        (MISFILED, "/works/OL9W", "/books/OL10M", "per", 0),
        (UNRELEASED, "/works/OL10W", "/books/OL11M", "eng", 0),
    ])
    table(library / "works.tsv", [
        ("/works/OL1W", 50, "Dune", "/authors/OL1A,/authors/OL9A", 21),
        ("/works/OL2W", 30, "Män som hatar kvinnor", "/authors/OL2A", 0),
        ("/works/OL3W", 9, "Night sky with exit wounds", "/authors/OL3A", 33),
        ("/works/OL4W", 90, "Night Sky with Exit Wounds", "/authors/OL9A", 0),
        # Duplicate records: Dune a second time, and Night Sky once more with no author at all.
        ("/works/OL5W", 2, "Dune", "/authors/OL1A", 0),
        ("/works/OL6W", 1, "Night sky with exit wounds", "", 0),
        ("/works/OL7W", 1, "Dune", "", 0),
        # A translation filed under its original title and script, and a book one stray ISBN points at.
        ("/works/OL8W", 40, "海辺のカフカ", "/authors/OL8A", 88),
        ("/works/OL9W", 3, "Buzurg bānū-yi hastī", "/authors/OL9A", 0),
        ("/works/OL10W", 5, "The Winds of Winter", "/authors/OL1A", 0),
    ])
    table(library / "authors.tsv", [("/authors/OL1A", "Frank Herbert"), ("/authors/OL2A", "Stieg Larsson"), ("/authors/OL3A", "Ocean Vuong"), ("/authors/OL9A", "Someone Else"), ("/authors/OL8A", "村上春樹")])
    return tmp_path


def test_goodreads_books_are_tied_to_open_library_works(tiny_files):
    assert catalog.wanted_isbns() == {dumps.isbn13(DUNE), TATTOO, "9780000000040", DUNE_AUDIO, KAFKA, dumps.isbn13(KAFKA_PAPERBACK), MISFILED, UNRELEASED}
    stats = catalog.build()
    assert (stats["considered"], stats["by_isbn"], stats["by_title"], stats["books"], stats["also"]) == (7, 4, 1, 4, 2)
    # One ISBN pointing at a work with another title by another author proves nothing.
    assert stats["examples_missed"] == ["Nowhere to be found (Nobody Known; 60 readers)", "Some Novel (Jane Roe; 35 readers)"]
    data = catalog.read()
    dune, tattoo, kafka, night = data["books"]
    # Two ISBNs agreeing is proof enough, though neither the title nor the author looks alike;
    # both are then written the way readers know them.
    assert (kafka["key"], kafka["title"], kafka["author_key"], kafka["author_name"], kafka["cover_i"]) == ("/works/OL8W", "Kafka on the Shore", ["OL8A"], ["Haruki Murakami"], 88)
    # Shelved by hundreds, rated by almost nobody, no year: announced but never published when the data was collected.
    assert "The Winds of Winter" not in [book["title"] for book in data["books"]]
    # Two Goodreads works that are one Open Library work: one catalog book, their readers pooled.
    # Open Library also credits a translator; only the author the public data names is kept.
    # The second "Dune" record by the same author is another key for it; the one without an
    # author is not, because a one-word title proves nothing.
    assert dune == dict(key="/works/OL1W", title="Dune", author_key=["OL1A"], author_name=["Frank Herbert"], also=["/works/OL5W"], works=["w1", "w6"], readers=130, cover_i=21, first_publish_year=1965)
    # Found by ISBN; Open Library's Swedish title gives way to the one readers know, and the cover comes from the edition.
    assert (tattoo["key"], tattoo["title"], tattoo["cover_i"], tattoo["readers"]) == ("/works/OL2W", "The Girl with the Dragon Tattoo", 77, 50)
    # No ISBN: found by title, and only the work by the same author counts.
    # The record with the same long title and no author is taken to be a duplicate of it.
    assert (night["key"], night["author_name"], night["works"], night["also"]) == ("/works/OL3W", ["Ocean Vuong"], ["w3"], ["/works/OL6W"])
    # Open Library's lower-case title gives way to the one on the cover.
    assert night["title"] == "Night Sky with Exit Wounds"


# --- loading a trained model ------------------------------------------------------------------


@pytest.fixture
def model_files(tmp_path, monkeypatch):
    """A catalog of three books and a model trained on it, as training would write them."""
    folder = tmp_path / "model"
    folder.mkdir()
    monkeypatch.setattr(catalog, "CATALOG", folder / "catalog.json.gz")
    docs = [dict(key=f"/works/OLCAT{n}W", title=f"Catalog {n}", author_key=[f"OLCAT{n}A"], author_name=[f"Author {n}"], cover_i=n, first_publish_year=1990 + n, works=[str(n)], readers=n) for n in range(1, 4)]
    docs[2].pop("author_key"), docs[2].pop("author_name")
    # Book 1 goes by a second key; book 2 claims a key that is a catalog book itself, which never counts.
    docs[0]["also"], docs[1]["also"] = ["/works/OLCATDUPLICATE"], ["/works/OLCAT3W"]
    with gzip.open(folder / "catalog.json.gz", "wt") as out:
        json.dump(dict(source="tests", made="2026-01-01", books=docs), out)
    picks_up = [[1.0, 0.0], [0.5, 0.5], [0.0, 1.0]]
    enjoys = [[2.0, 0.0], [1.5, 1.5], [0.0, 2.0]]
    (folder / "vectors.bin").write_bytes(b"".join(struct.pack("<2e", *vector) for vector in picks_up + enjoys))
    (folder / "neighbours.bin").write_bytes(struct.pack("<6i", 1, 2, 0, 2, 1, 0))
    meta = dict(made="2026-02-02", source="tests", catalog_made="2026-01-01", dims=2, books=3, neighbours=2, typical=[0.25, 0.75], popular=[2, 0, 1])
    (folder / "model.json").write_text(json.dumps(meta))
    return folder


def test_loading_puts_the_catalog_and_the_model_in_the_database(session, model_files, monkeypatch, capsys):
    monkeypatch.setattr(cli, "LOAD_CHUNK", 2)
    assert cli.load() == 0
    assert session.exec(select(func.count()).select_from(Book)).one() == 3 and session.exec(select(func.count()).select_from(Author)).one() == 2
    loaded = store.loaded(session)
    assert (loaded.made, loaded.dims, loaded.books, loaded.neighbours, loaded.typical, loaded.popular) == ("2026-02-02", 2, 3, 2, (0.25, 0.75), [2, 0, 1])
    books = store.by_key(session, {"/works/OLCAT1W", "/works/OLCAT3W"})
    first, third = books["/works/OLCAT1W"], books["/works/OLCAT3W"]
    assert (first.row, first.author, first.picks_up, first.enjoys, first.neighbours) == (0, "OLCAT1A", (1.0, 0.0), (2.0, 0.0), (1, 2))
    # A book with no author is its own author, so it can never crowd out anyone else's.
    assert (third.row, third.author, third.enjoys, third.neighbours) == (2, "/works/OLCAT3W", (0.0, 2.0), (1, 0))
    assert store.by_key(session, {"/works/OLCATDUPLICATE"})["/works/OLCATDUPLICATE"].row == 0
    assert session.exec(select(func.count()).select_from(WorkAlias)).one() == 1
    # Running it again changes nothing.
    assert cli.load() == 0
    assert session.exec(select(func.count()).select_from(Book)).one() == 3 and session.exec(select(func.count()).select_from(BookVector)).one() == 3
    assert "0 were new" in capsys.readouterr().out


def test_a_model_trained_on_another_catalog_is_refused(model_files):
    meta = json.loads((model_files / "model.json").read_text())
    (model_files / "model.json").write_text(json.dumps(dict(meta, catalog_made="2025-12-31")))
    with pytest.raises(SystemExit, match="different catalog"):
        cli.load()
    (model_files / "vectors.bin").unlink()
    with pytest.raises(SystemExit, match="missing vectors.bin"):
        cli.load()
