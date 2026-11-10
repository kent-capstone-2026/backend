# Training the recommender's book vectors

Nobody needs to do this to run the app: the trained model is committed in `recommender/model/`.
This is for retraining it.

## What gets trained

Two outcomes share each reader's vector, and every catalog book has one vector per outcome:

| Outcome | Question | Trained on |
|---|---|---|
| `picks_up` | Would this reader read the book at all? | Every book a reader rated (truth 1) against one random other book each time (truth 0) |
| `enjoys` | Having read it, how much did they like it? | The stars on rated books: 5 → 1.0, 4 → 0.75, 3 → 0.5, 2 → 0.25, 1 → 0.0 |

Everything moves by one rule, the same one `recommender/scoring.py` uses at request time:

```
error = sigmoid(dot(reader, book vector)) - truth
reader      -= rate * weight * error * book vector
book vector -= rate * weight * error * reader
```

The data is goodbooks-10k: about six million ratings of ten thousand popular books, in time
order. It is not committed; `recommender/data/` is in `.gitignore`.

## Running it

```sh
python -m recommender.cli download      # the ratings, 75 MB, into recommender/data/
python -m recommender.cli match         # only when the catalog should be rebuilt: an hour of Open Library lookups
just train-recommender                  # a few minutes on a GPU
```

`just train-recommender` borrows PyTorch from nixpkgs (`python313Packages.torchWithRocm`, which
runs on an AMD GPU), because PyTorch is deliberately not a backend dependency. Without Nix, use
any environment that has `torch` and `numpy` and run `python -m recommender.training.train` from
`backend/`; it falls back to the CPU.

It writes `recommender/model/vectors.bin` and `vectors.json`, and saves its score table to
`recommender/training/last_run.txt`. Commit all three. Then run `just test`: one test checks the
model files against the catalog.

## Reading the score table

Scores are measured on each reader's last 10% of ratings, which training never sees:

- **like outranks unread**: a later 4-5 star book ranks above a book the reader never rated.
- **likes found in top 10**: the share of later 4-5 star books that appear in the reader's top 10.
- **like outranks dislike**: a later 4-5 star book ranks above a later 1-2 star book. This is the
  one about taste: both books are ones the reader chose to read.

`picks_up` alone is good at the first and poor at the last; `enjoys` alone is the reverse, and
cannot choose what to show by itself. The blend the API ranks by is `picks_up ** lean * enjoys`,
with `lean` from `RECOMMENDER_LEAN` (0.5 by default).

The second block is about new readers: people who were not in training, fitted afterwards with
the books frozen. The "scoring.fit_reader" line runs the API's own code, and must score at least as
well as the line above it. `RECOMMENDER_PASSES` and `RECOMMENDER_RATE` were chosen there: more
passes or a higher rate make a reader's vector memorise their own ratings and the picks get worse.

One fit depends on which random books it guessed as "no": two fits of the same reader shared only
about 60-70% of their top ten. The API therefore averages `RECOMMENDER_FITS` fits (8 by default),
which costs a few milliseconds each and brings that to about 90%.

## The typical reader's taste

Every reader's vector points partly the way the average reader's does: toward the books nearly
everyone reads and likes. For a short shelf that part swamps the rest, and the top picks are the
same bestsellers for everybody. Before ranking, the API therefore takes a share of the reader's
shadow on the typical reader out of their vector (`scoring.own_taste`, `RECOMMENDER_OWN_TASTE`,
0.5 by default). The match percentage still comes from the whole vector.

The third block of the score table shows the trade for shares from 0 to 1, with two extra columns:

- **top 10 that are bestsellers**: how much of a reader's top 10 comes from the 100 most-liked books.
- **different books shown**: how many different books appear in anyone's top 10.

A larger share gives more varied, more personal lists. Up to about 0.5 the taste score rises
slightly and the other scores barely move; past it they fall, because bestsellers really are what
many readers go on to like. The same table is printed for new readers fitted from all their
ratings and from only their first 8 or 20, since short shelves are where it matters most.

## Changing things

| To change | Edit |
|---|---|
| What a signal in the app counts for | `SIGNALS` in `recommender/signals.py` |
| The star scale | `STARS` in `recommender/scoring.py`, then retrain |
| Vector size, rate, passes | The constants at the top of `train.py`, then retrain |
| A new outcome | A third table in `train.py` and `model.py`, a prediction in `scoring.blend`, and rows in `SIGNALS` |
