# The recommender's catalog and training

To run the app with picks you need one folder, `recommender/data/model/`, and one command:

```sh
just recommender-load        # the catalog's books and the trained model, into the local database
```

The folder is not in git: it is about 200 MB, and it is derived from data that may not be
redistributed. Get it from whoever trained the model, or build it with the steps below. Without
it the app still runs; the home screen just has no picks.

## What the model is

Two outcomes share each reader's vector, and every catalog book has one vector per outcome:

| Outcome | Question | Trained on |
|---|---|---|
| `picks_up` | Would this reader read the book at all? | Every book a reader shelved (truth 1) against one random other book each time (truth 0) |
| `enjoys` | Having read it, how much did they like it? | The stars on rated books: 5 → 1.0, 4 → 0.75, 3 → 0.5, 2 → 0.25, 1 → 0.0 |

Everything moves by one rule, the same one `recommender/scoring.py` uses at request time:

```
error = sigmoid(dot(reader, book vector)) - truth
reader      -= rate * weight * error * book vector
book vector -= rate * weight * error * reader
```

Training also stores, for every book, its nearest neighbours: the books whose `picks_up`
vectors point most nearly the same way, which means the books read by the most similar
readers. A request uses them to choose what to score at all (see "Candidates" below).

## The data

The [UCSD Goodreads Book Graph](https://mengtingwan.github.io/data/goodreads): 876,000 readers'
public shelves, 229 million "reader shelved this book" rows, almost half with stars. Two things
follow from where it comes from:

- **It ends in 2017.** A book published later is not in it, so the model can neither recommend
  it nor learn anything from finding it on a shelf.
- **It is for academic use only and may not be redistributed.** Nothing from it is committed.

Goodreads counts editions and has its own ids; the app names a book by its Open Library work.
`recommender/catalog.py` ties the two together offline, with Open Library's bulk files: by ISBN
where an edition has one, by title and author otherwise. A book needs 30 readers in the data to
be in the catalog (`catalog.MIN_READERS`), and a book that matches no Open Library work is left
out, because the app could not show it.

Open Library also has many books more than once: duplicate works nobody has merged, any of
which may be the one on a reader's shelf. The catalog shows each book as one work and lists
the other works that pass the same tests under `also`; the database keeps them in `workalias`,
so the model recognises the book by any of its keys.

## Building it from nothing

```sh
just recommender-catalog     # hours: 6.6 GB downloaded, then 17.5 GB read off the network
just train-recommender       # about 20 minutes on a GPU
just recommender-load
```

`recommender-catalog` is four steps, each of which skips what is already done:

| Step | What it does | Writes (under `recommender/data/`) |
|---|---|---|
| `python -m recommender.cli download` | Fetches the public data and slims its book list | `goodreads/*.json.gz`, `*.csv`, `works.tsv`, `editions.tsv`, `authors.tsv` |
| `python -m recommender.training.pack` | Folds editions into works, counts readers per book | `goodreads/reader.npy`, `work.npy`, `stars.npy`, `counts.tsv` |
| `python -m recommender.cli open-library` | Reads Open Library's editions, works and authors dumps and keeps the lines about our books | `open_library/editions.tsv`, `works.tsv`, `authors.tsv` |
| `python -m recommender.cli match` | Ties each book to an Open Library work | `model/catalog.json.gz` |

The editions dump is 12.6 GB compressed and is never saved: it is unpacked as it arrives and
only the lines whose ISBN we are looking for are kept. To read a dump from disk instead, save it
as `recommender/data/open_library/ol_dump_<editions|works|authors>.txt.gz`.

`pack` and `train` need numpy and PyTorch, which are deliberately not backend dependencies. The
just tasks borrow them from nixpkgs (`python313Packages.torchWithRocm`, which runs on an AMD
GPU). Without Nix, use any environment that has `torch` and `numpy` and run the two modules from
`backend/`; training falls back to the CPU, where it takes hours.

Training writes `model/vectors.bin`, `neighbours.bin` and `model.json`, and saves its score
tables to `recommender/training/last_run.txt`, which is committed.

## Reading the score tables

A random 10% of every reader's books is held out of training; scores are measured on a sample of
3,000 readers.

- **shelved outranks unshelved**: a held-out book ranks above a book the reader never shelved.
- **likes found in top 10**: the share of held-out 4-5 star books that appear in the reader's top 10.
- **like outranks dislike**: a held-out 4-5 star book ranks above a held-out 1-2 star book. This
  is the one about taste: both are books the reader chose to read.
- **top 10 that are bestsellers**: how much of a reader's top 10 comes from the 100 most-liked books.
- **different books shown**: how many different books appear in anyone's top 10.

`picks_up` alone is good at the first and poor at the third; `enjoys` alone is the reverse, and
cannot choose what to show by itself. The blend the API ranks by is `picks_up ** lean * enjoys`,
with `lean` from `RECOMMENDER_LEAN` (0.5 by default).

### Readers fitted from zero

Nobody's vector is stored. The API fits it on request from the reader's events, with the books
held still, so the second table scores the same readers that way. `RECOMMENDER_PASSES` and
`RECOMMENDER_RATE` belong to that fit: more passes or a higher rate make a vector memorise the
reader's own books and the picks get worse. One fit also depends on which random books it guessed
as "no", so the API averages `RECOMMENDER_FITS` of them (8 by default).

### The typical reader's taste

Every reader's vector points partly the way the average reader's does: toward the books nearly
everyone reads and likes. For a short shelf that part swamps the rest, and the top picks are the
same bestsellers for everybody. Before ranking, the API takes a share of the reader's shadow on
the typical reader out of their vector (`scoring.own_taste`, `RECOMMENDER_OWN_TASTE`, 0.5 by
default). The match percentage still comes from the whole vector. The table shows the trade: a
larger share gives more varied, more personal lists and fewer exact hits, because bestsellers
really are what many readers go on to like.

### Candidates

The catalog is far too large to score on every request, so a pick is made in two stages:

1. **Candidates**: the nearest neighbours of each of the reader's books (`RECOMMENDER_NEIGHBOURS`
   per book, 30 by default; training stores 50).
2. **Ranking**: only those are scored with the reader's vector.

The third table compares scoring every book with scoring only candidates. "Shelved outranks
unshelved" drops, because a book that is nobody's neighbour can no longer be ranked at all. What
a reader actually sees is their top 10, and there the candidates win: fewer neighbours keep the
list closer to the shelf. The fourth table is the same question for a reader known by only eight
books, which is what a new account looks like.

### The API's own code

The last table fits some of the same readers with `scoring.fit_reader`, the code the API runs,
and scores them beside this file's batched version. The two must agree; if they drift apart,
serving and training no longer do the same thing.

## Changing things

| To change | Edit | Then |
|---|---|---|
| How ranking leans, how much typical taste is removed, how many neighbours, how a reader is fitted | `RECOMMENDER_*` settings (`settings.py`, `.env.example`) | Nothing: they apply at request time |
| What a signal from the app means (shelf, finished, stars, "Not for me") | `SIGNALS` in `recommender/signals.py` | Nothing, unless the star scale changes |
| The star scale, the size of a vector, passes, the rule itself | `scoring.STARS`, constants at the top of `train.py` | `just train-recommender`, `just recommender-load` |
| Which books the model knows | `catalog.MIN_READERS` | `python -m recommender.cli match`, then train and load. After lowering it, first delete `recommender/data/open_library/works.tsv` and `authors.tsv` and run `open-library` again: those two tables only hold what the current books needed |
