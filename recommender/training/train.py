"""Train the recommender's book vectors from the public reading data and write the model files.

    python -m recommender.training.train      (from backend/, in an environment with PyTorch and numpy)

Needs recommender/data/goodreads/ (cli download, training/pack.py) and the catalog (cli match).
PyTorch is not a backend dependency; README.md beside this file says how to get it.

What it learns, with one rule for everything (the same rule scoring.py uses at request time):

    error = sigmoid(dot(reader, book vector)) - truth
    reader      -= rate * weight * error * book vector
    book vector -= rate * weight * error * reader

Two outcomes share each reader's vector, and every book has one vector per outcome:

    picks_up   truth 1 for every book a reader shelved, 0 for one random other book each time
    enjoys     truth from the stars (5 -> 1.0 ... 1 -> 0.0), on rated books only

Three runs:
  1. A random 10% of every reader's books is held out (half to choose how many passes to
     train, half to score). The score tables are printed, among them how much is lost or
     won by scoring only a reader's candidates instead of every book.
  2. Some of the same readers are fitted again by scoring.fit_reader, the code the API runs.
     It must agree with this file's.
  3. Everything is trained on all the data and written to recommender/data/model/."""

import json
import random
import sys
import time
from datetime import date
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from recommender import catalog, goodreads, scoring
from recommender.scoring import STARS

HERE = Path(__file__).resolve().parent.parent
MODEL = catalog.CATALOG.parent

DIMS, RATE, MAX_PASSES = 64, 0.03, 12
# Events are learned from in batches (every vector in a batch moves at once), and a pass is
# cut into shards so 200 million rows never sit on the graphics card together.
BATCH, SHARD = 8192, 4_000_000
# How new readers are fitted at request time (settings.recommender_passes, _rate, _fits and _guesses).
READER_PASSES, READER_RATE, READER_FITS, GUESSES = 5, 0.03, 8, 256
# How the API ranks (settings.recommender_lean, _own_taste and _neighbours).
LEAN, OWN_TASTE, NEIGHBOURS_USED = 0.5, 0.5, 30
SHARES = (0.0, 0.25, 0.5, 0.75)
# Stored per book: more than the API uses, so the setting can be raised without retraining.
NEIGHBOURS_KEPT = 50
# How long the most-liked list is, and how many readers the score tables are measured on.
POPULAR, SCORED, SCORED_BY_API, FEW = 500, 3000, 200, 8
dev = "cuda" if torch.cuda.is_available() else "cpu"
GRADED = torch.tensor([0.0] + [STARS[s] for s in range(1, 6)], device=dev)   # index = stars; 0 is never looked up
began = time.time()


def log(*parts):
    print(f"[{time.time() - began:5.0f}s]", *parts, flush=True)


# ---------------------------------------------------------------- data


def load_pairs():
    """Every (reader, catalog row, stars) the public data has, one per reader and book, sorted by reader."""
    data = catalog.read()
    numbers = {work_id: number for number, work_id in enumerate((goodreads.DATA / "work_ids.txt").read_text().split())}
    row_of = np.full(len(numbers), -1, dtype=np.int32)
    for row, book in enumerate(data["books"]):
        for work_id in book["works"]:
            row_of[numbers[work_id]] = row
    n_books = len(data["books"])
    book = row_of[np.load(goodreads.DATA / "work.npy")]
    keep = book >= 0
    log(f"{len(book):,} rows in the public data; {keep.mean():.1%} are for the {n_books:,} catalog books")
    # Two editions (or two Goodreads works) of one book shelved by the same reader fold into
    # one row, keeping the higher rating: the stars ride in the low bits of the sort key.
    key = (np.load(goodreads.DATA / "reader.npy")[keep].astype(np.int64) * n_books + book[keep]) * 8 + np.load(goodreads.DATA / "stars.npy")[keep]
    del book, keep
    key.sort()
    key = key[np.concatenate([(key[1:] >> 3) != (key[:-1] >> 3), [True]])]
    stars = (key & 7).astype(np.int8)
    key >>= 3
    return data, (key // n_books).astype(np.int32), (key % n_books).astype(np.int32), stars


class Data:
    """The pairs, with a random 10% of each reader's held out, and a sample of readers to score on."""

    def __init__(self, reader, book, stars, n_books):
        self.reader, self.book, self.stars, self.n_books = reader, book, stars, n_books
        self.n_readers = int(reader.max()) + 1
        rng = np.random.default_rng(0)
        draw = rng.random(len(reader), dtype=np.float32)
        self.part = np.where(draw < 0.9, 0, np.where(draw < 0.95, 1, 2)).astype(np.int8)       # 0 learn, 1 choose passes, 2 score
        self.ptr = np.searchsorted(reader, np.arange(self.n_readers + 1))
        sizes = np.diff(self.ptr)
        has_like = np.bincount(reader[(self.part == 2) & (stars >= 4)], minlength=self.n_readers) > 0
        pool = np.flatnonzero((sizes >= 20) & (sizes <= 3000) & has_like)
        self.sample = np.sort(rng.choice(pool, size=min(SCORED, len(pool)), replace=False))
        # FEW random books of each sampled reader, for "what if this were all we knew of them".
        self.few = np.zeros(len(reader), dtype=bool)
        for r in self.sample:
            mine = np.flatnonzero(self.part[self.ptr[r]:self.ptr[r + 1]] == 0)
            self.few[self.ptr[r] + rng.choice(mine, size=min(FEW, len(mine)), replace=False)] = True

    def tensors(self, mask):
        return tuple(torch.from_numpy(x[mask]) for x in (self.reader, self.book, self.stars))

    def of_sample(self, mask):
        """The masked pairs of the sampled readers, the readers renumbered 0..len(sample)."""
        mine = np.isin(self.reader, self.sample) & mask
        return torch.from_numpy(np.searchsorted(self.sample, self.reader[mine]).astype(np.int32)), torch.from_numpy(self.book[mine]), torch.from_numpy(self.stars[mine])

    def chunk(self, readers):
        """Everything known about a few readers: (position in `readers`, book, part, stars, is one of the few)."""
        spans = [(self.ptr[r], self.ptr[r + 1]) for r in readers]
        rows = np.concatenate([np.full(hi - lo, i) for i, (lo, hi) in enumerate(spans)])
        idx = np.concatenate([np.arange(lo, hi) for lo, hi in spans])
        return (torch.from_numpy(rows).to(dev), torch.from_numpy(self.book[idx]).to(dev).long(), torch.from_numpy(self.part[idx]).to(dev),
                torch.from_numpy(self.stars[idx]).to(dev).long(), torch.from_numpy(self.few[idx]).to(dev))


# ---------------------------------------------------------------- the rule, in batches


@torch.no_grad()
def one_pass(U, B, reader, book, stars, n_books, rate, frozen=False, batch=BATCH):
    """Once over every pair, in random order. With `frozen`, only the readers move."""
    order = torch.randperm(len(reader))
    for a in range(0, len(order), SHARD):
        idx = order[a:a + SHARD]
        r, b, s = reader[idx].to(dev).long(), book[idx].to(dev).long(), stars[idx].to(dev).long()
        rated = s > 0
        guess = torch.randint(n_books, (len(r),), device=dev)                    # one guessed "no" per shelved book
        # A book's picks_up vector is row [book] of the table and its enjoys vector is row [n_books + book].
        who = torch.cat([r, r[rated], r])
        which = torch.cat([b, b[rated] + n_books, guess])
        truth = torch.cat([torch.ones(len(r), device=dev), GRADED[s[rated]], torch.zeros(len(r), device=dev)])
        mixed = torch.randperm(len(who), device=dev)
        for start in range(0, len(who), batch):
            i = mixed[start:start + batch]
            u, v = who[i], which[i]
            uv, bv = U[u], B[v]
            change = (rate * (torch.sigmoid((uv * bv).sum(1)) - truth[i]))[:, None]
            U.index_add_(0, u, -change * bv)
            if not frozen:
                B.index_add_(0, v, -change * uv)


def fresh(n_readers, n_books):
    return (0.1 * torch.randn(n_readers, DIMS)).to(dev), (0.1 * torch.randn(2 * n_books, DIMS)).to(dev)


def fit_frozen(B, pairs, n_readers, n_books):
    """Readers fitted from zero with the books held still: what the API does, in batches."""
    U = torch.zeros(n_readers, DIMS, device=dev)
    for _ in range(READER_PASSES):
        one_pass(U, B, *pairs, n_books, READER_RATE, frozen=True, batch=2048)
    return U


def own_taste(U, typical, share):
    """scoring.own_taste for many readers at once."""
    unit = typical / typical.norm()
    return U - share * (U @ unit)[:, None] * unit


def blend(U, B, n_books):
    return LEAN * F.logsigmoid(U @ B[:n_books].T) + F.logsigmoid(U @ B[n_books:].T)


@torch.no_grad()
def nearest(B, n_books, keep):
    """For every book, the `keep` books whose picks_up vectors point most nearly the same way."""
    unit = F.normalize(B[:n_books], dim=1)
    out = torch.zeros(n_books, keep, dtype=torch.int32, device=dev)
    for a in range(0, n_books, 1024):
        sims = unit[a:a + 1024] @ unit.T
        sims[torch.arange(len(sims), device=dev), torch.arange(a, a + len(sims), device=dev)] = -2     # not itself
        out[a:a + 1024] = sims.topk(keep, dim=1).indices.int()
    return out


# ---------------------------------------------------------------- scoring on held-out books


@torch.no_grad()
def score(data: Data, rank, which=2, bestsellers=None, near=None, per_book=0, first=None, size=192):
    """Averaged over the sampled readers, on their held-out books:
    shelved  a held-out book outranks a book the reader never shelved
    top10    share of held-out likes (4-5 stars) that appear in the reader's top 10
    taste    a held-out like outranks a held-out 1-2 star book
    generic  share of the reader's top 10 that are bestsellers
    spread   how many different books appear in anyone's top 10
    `rank(start, readers)` gives every book's score for those readers. With `near`, only the
    `per_book` nearest neighbours of the reader's own books can be ranked at all. `first`
    scores only that many of the sampled readers."""
    n = data.n_books
    sample = data.sample[:first] if first else data.sample
    tot = dict(shelved=0.0, n_shelved=0, top10=0.0, n=0, taste=0.0, n_taste=0, generic=0.0)
    shown = torch.zeros(n, dtype=torch.bool, device=dev)
    for a in range(0, len(sample), size):
        who = sample[a:a + size]
        rows, cols, part, st, _ = data.chunk(who)
        c = len(who)
        sc = rank(a, torch.from_numpy(who).to(dev)).float()
        if near is not None:
            allowed = torch.zeros(c, n, dtype=torch.bool, device=dev)
            mine = part == 0
            allowed[rows[mine][:, None].expand(-1, per_book), near[cols[mine], :per_book].long()] = True
            sc = sc.masked_fill(~allowed, float("-inf"))
        known = torch.zeros(c, n, dtype=torch.bool, device=dev)
        known[rows, cols] = True
        held = part == which
        hrow, hcol, hst = rows[held], cols[held], st[held]
        width = max(1, int(torch.bincount(hrow, minlength=c).max()))
        pos = torch.arange(len(hrow), device=dev) - torch.searchsorted(hrow, torch.arange(c, device=dev))[hrow]
        items = torch.zeros(c, width, dtype=torch.long, device=dev)
        hstars = torch.full((c, width), -1, dtype=torch.long, device=dev)
        items[hrow, pos], hstars[hrow, pos] = hcol, hst
        valid, like, low = hstars >= 0, hstars >= 4, (hstars >= 1) & (hstars <= 2)
        got = sc.gather(1, items)
        srt = sc.masked_fill(known, float("inf")).sort(dim=1).values
        below = (torch.searchsorted(srt, got.contiguous()) + torch.searchsorted(srt, got.contiguous(), right=True)) / 2
        frac = below / (~known).sum(1, keepdim=True)
        n_like, n_valid = like.sum(1), valid.sum(1)
        tot["shelved"] += float(((frac * valid).sum(1) / n_valid.clamp(min=1))[n_valid > 0].sum()); tot["n_shelved"] += int((n_valid > 0).sum())
        seen = known.clone()
        seen[hrow, hcol] = False                                   # the held-out books may be recommended
        top = sc.masked_fill(seen, float("-inf")).topk(10, dim=1).indices
        has = n_like > 0
        found = ((top[:, :, None] == items[:, None, :]) & like[:, None, :]).any(1).sum(1) / n_like.clamp(min=1)
        tot["top10"] += float(found[has].sum()); tot["n"] += int(has.sum())
        if bestsellers is not None:
            tot["generic"] += float(bestsellers[top[has]].float().mean(1).sum())
        shown[top[has].flatten()] = True
        pairs = like[:, :, None] & low[:, None, :]
        n_pairs = pairs.sum((1, 2))
        ok = n_pairs > 0
        wins = (got[:, :, None] > got[:, None, :]).float() + 0.5 * (got[:, :, None] == got[:, None, :]).float()
        tot["taste"] += float(((wins * pairs).sum((1, 2)) / n_pairs.clamp(min=1))[ok].sum()); tot["n_taste"] += int(ok.sum())
        del sc, known, srt, seen
    return dict(shelved=100 * tot["shelved"] / max(1, tot["n_shelved"]), top10=100 * tot["top10"] / max(1, tot["n"]), taste=100 * tot["taste"] / max(1, tot["n_taste"]),
                generic=100 * tot["generic"] / max(1, tot["n"]), spread=int(shown.sum()))


def line(name, m):
    return (f"   {name:<34} shelved outranks unshelved {m['shelved']:5.1f}% | likes found in top 10 {m['top10']:4.1f}% | like outranks dislike {m['taste']:5.1f}% | "
            f"top 10 that are bestsellers {m['generic']:4.1f}% | different books shown {m['spread']:,}")


@torch.no_grad()
def few_books(data: Data, U_few, B, typical, bestsellers, near=None, per_book=0, size=192):
    """Readers known only by FEW of their books (a new reader's shelf). Of their top 10 picks,
    how many are books they really shelved, and how many are bestsellers?"""
    n = data.n_books
    real, generic, count = 0.0, 0.0, 0
    for a in range(0, len(data.sample), size):
        who = data.sample[a:a + size]
        rows, cols, _, _, few = data.chunk(who)
        c = len(who)
        sc = blend(own_taste(U_few[a:a + c], typical, OWN_TASTE), B, n).float()
        if near is not None:
            allowed = torch.zeros(c, n, dtype=torch.bool, device=dev)
            allowed[rows[few][:, None].expand(-1, per_book), near[cols[few], :per_book].long()] = True
            sc = sc.masked_fill(~allowed, float("-inf"))
        theirs = torch.zeros(c, n, dtype=torch.bool, device=dev)
        theirs[rows, cols] = True
        sc[rows[few], cols[few]] = float("-inf")                    # the few books themselves are never picks
        top = sc.topk(10, dim=1).indices
        real += float(theirs.gather(1, top).float().mean(1).sum())
        generic += float(bestsellers[top].float().mean(1).sum())
        count += c
    return 100 * real / count, 100 * generic / count


# ---------------------------------------------------------------- the three runs


def main() -> int:
    torch.manual_seed(0)
    cat, reader, book, stars = load_pairs()
    n_books = len(cat["books"])
    data = Data(reader, book, stars, n_books)
    n_readers = data.n_readers
    log(f"device {dev}; {n_readers:,} readers, {n_books:,} books, {len(reader):,} pairs ({(stars > 0).mean():.0%} rated); {DIMS} numbers per vector, rate {RATE}")
    report = [f"Trained {date.today().isoformat()} on {cat['source']}: {n_readers:,} readers, {n_books:,} books, {len(reader):,} reader-book pairs."]

    # 1. How well does it predict books it has not seen, and how many passes is best?
    learn = data.tensors(data.part == 0)
    liked = torch.bincount(learn[1][learn[2] >= 4].long(), minlength=n_books).to(dev)
    bestsellers = torch.zeros(n_books, dtype=torch.bool, device=dev)
    bestsellers[liked.topk(100).indices] = True
    U, B = fresh(n_readers, n_books)
    best = dict(value=-1.0)
    for done in range(1, MAX_PASSES + 1):
        t0 = time.time()
        one_pass(U, B, *learn, n_books, RATE)
        if done % 2 == 0:
            a = score(data, lambda _, who: U[who] @ B[:n_books].T, 1)
            b = score(data, lambda _, who: U[who] @ B[n_books:].T, 1)
            log(f"pass {done} ({time.time() - t0:.0f}s): picks_up shelved-outranks-unshelved {a['shelved']:.2f}%, enjoys like-outranks-dislike {b['taste']:.2f}%")
            if a["shelved"] + b["taste"] > best["value"]:
                best.update(value=a["shelved"] + b["taste"], passes=done, U=U.clone(), B=B.clone())
        if not torch.isfinite(B).all():
            print("training produced non-finite numbers; nothing written", file=sys.stderr)
            return 1
    passes, U, B = best["passes"], best["U"], best["B"]
    typical = U.mean(0)
    report.append(f"\nScores on held-out books of {len(data.sample):,} readers ({passes} passes was best of {MAX_PASSES}; bestsellers = the 100 most-liked books):")
    report.append(line("picks_up alone", score(data, lambda _, who: U[who] @ B[:n_books].T, 2, bestsellers)))
    report.append(line("enjoys alone", score(data, lambda _, who: U[who] @ B[n_books:].T, 2, bestsellers)))
    report.append(line(f"blend, lean {LEAN}", score(data, lambda _, who: blend(U[who], B, n_books), 2, bestsellers)))
    print("\n".join(report), flush=True)

    # The same readers as the API sees them: fitted from zero with the books held still.
    fitted = fit_frozen(B, data.of_sample(data.part == 0), len(data.sample), n_books)
    section = ["\nThe same readers fitted from zero with the books held still (how the API serves everyone), the typical reader's taste taken out by a share:"]
    for share in SHARES:
        ranked = lambda a, who, share=share: blend(own_taste(fitted[a:a + len(who)], typical, share), B, n_books)
        section.append(line(f"share taken out {share}", score(data, ranked, 2, bestsellers)))
    # Stage one of a pick: score only the neighbours of the reader's own books.
    near = nearest(B, n_books, NEIGHBOURS_KEPT)
    ranked = lambda a, who: blend(own_taste(fitted[a:a + len(who)], typical, OWN_TASTE), B, n_books)
    section.append(f"\nScoring only candidates (the nearest neighbours of each of the reader's books), share taken out {OWN_TASTE}:")
    section.append(line("every book scored", score(data, ranked, 2, bestsellers)))
    for per_book in (10, 20, 30, 50):
        section.append(line(f"{per_book} neighbours per book", score(data, ranked, 2, bestsellers, near, per_book)))
    # A reader who has only just started: the same readers, known by FEW of their books.
    few = fit_frozen(B, data.of_sample((data.part == 0) & data.few), len(data.sample), n_books)
    section.append(f"\nReaders known by only {FEW} of their books: of their top 10 picks, how many did they really shelve, and how many are bestsellers?")
    real, generic = few_books(data, few, B, typical, bestsellers)
    section.append(f"   {'every book scored':<34} really shelved {real:4.1f}% | bestsellers {generic:4.1f}%")
    for per_book in (10, 20, 30, 50):
        real, generic = few_books(data, few, B, typical, bestsellers, near, per_book)
        section.append(f"   {f'{per_book} neighbours per book':<34} really shelved {real:4.1f}% | bestsellers {generic:4.1f}%")
    print("\n".join(section), flush=True)
    report += section

    # 2. The first few sampled readers again, through the code the API runs.
    picks_up, enjoys = B[:n_books].cpu().numpy(), B[n_books:].cpu().numpy()
    guess_rng = random.Random(0)
    served = fitted.clone()
    t0 = time.time()
    for position, r in enumerate(data.sample[:SCORED_BY_API]):
        lo, hi = data.ptr[r], data.ptr[r + 1]
        mine = np.flatnonzero(data.part[lo:hi] == 0) + lo
        books = {str(row): scoring.Trained(int(row), 0, "", picks_up[row].tolist(), enjoys[row].tolist()) for row in data.book[mine]}
        events = [scoring.Event(str(row), scoring.PICKS_UP, 1.0) for row in data.book[mine]]
        events += [scoring.Event(str(row), scoring.ENJOYS, STARS[int(s)]) for row, s in zip(data.book[mine], data.stars[mine]) if s > 0]
        guesses = [picks_up[row].tolist() for row in guess_rng.sample(range(n_books), GUESSES)]
        served[position] = torch.tensor(scoring.fit_reader(events, books, guesses, DIMS, str(r), READER_PASSES, READER_RATE, READER_FITS), device=dev)
    per_reader = (time.time() - t0) / SCORED_BY_API * 1000
    section = [f"\nThe first {SCORED_BY_API} of those readers, fitted two ways (candidates: {NEIGHBOURS_USED} neighbours per book, share taken out {OWN_TASTE}):"]
    for name, vectors in (("this file, in batches", fitted), (f"scoring.fit_reader, {READER_FITS} fits", served)):
        ranked = lambda a, who, vectors=vectors: blend(own_taste(vectors[a:a + len(who)], typical, OWN_TASTE), B, n_books)
        section.append(line(name, score(data, ranked, 2, bestsellers, near, NEIGHBOURS_USED, first=SCORED_BY_API)))
    section.append(f"   (scoring.fit_reader took {per_reader:.0f} ms per reader in plain Python)")
    print("\n".join(section), flush=True)
    report += section
    del best, fitted, few, served, near

    # 3. The model that ships: every pair, the number of passes chosen above.
    everything = data.tensors(np.ones(len(reader), dtype=bool))
    U, B = fresh(n_readers, n_books)
    for done in range(1, passes + 1):
        one_pass(U, B, *everything, n_books, RATE)
        log(f"final run: pass {done} of {passes}")
    if not torch.isfinite(B).all():
        print("training produced non-finite numbers; nothing written", file=sys.stderr)
        return 1
    near = nearest(B, n_books, NEIGHBOURS_KEPT)
    likes = torch.bincount(everything[1][everything[2] >= 4].long(), minlength=n_books)
    MODEL.mkdir(parents=True, exist_ok=True)
    (MODEL / "vectors.bin").write_bytes(B.cpu().numpy().astype("<f2").tobytes())       # every picks_up vector, then every enjoys vector
    (MODEL / "neighbours.bin").write_bytes(near.cpu().numpy().astype("<i4").tobytes())
    meta = dict(made=date.today().isoformat(), source=cat["source"], catalog_made=cat["made"], dims=DIMS, books=n_books, neighbours=NEIGHBOURS_KEPT,
                typical=U.mean(0).tolist(), popular=likes.topk(min(POPULAR, n_books)).indices.tolist(),
                trained=dict(readers=n_readers, pairs=len(reader), passes=passes, rate=RATE, batch=BATCH, reader_passes=READER_PASSES, reader_rate=READER_RATE,
                             reader_fits=READER_FITS, guesses=GUESSES, lean=LEAN, own_taste=OWN_TASTE, neighbours_used=NEIGHBOURS_USED))
    (MODEL / "model.json").write_text(json.dumps(meta, separators=(",", ":")))
    (HERE / "training" / "last_run.txt").write_text("\n".join(report) + "\n")
    size = sum((MODEL / name).stat().st_size for name in ("vectors.bin", "neighbours.bin", "model.json")) / 1e6
    log(f"wrote {n_books:,} books to recommender/data/model/ ({size:.0f} MB); scores saved to recommender/training/last_run.txt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
