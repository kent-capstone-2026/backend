"""Train the recommender's book vectors from the public ratings and write the model files.

    python -m recommender.training.train            (from backend/, in an environment with PyTorch and numpy)

Needs recommender/data/ratings.csv (`python -m recommender.cli download`) and the committed
catalog. PyTorch is not a backend dependency; README.md beside this file says how to get it.

What it learns, with one rule for everything (the same rule scoring.py uses at request time):

    error = sigmoid(dot(reader, book vector)) - truth
    reader      -= rate * weight * error * book vector
    book vector -= rate * weight * error * reader

Two outcomes share each reader's vector, and every book has one vector per outcome:

    picks_up   truth 1 for every book a reader rated, 0 for one random other book each time
    enjoys     truth from the stars (5 -> 1.0 ... 1 -> 0.0), on rated books only

Three runs:
  1. Each reader's ratings are split by time (first 80% to learn from, next 10% to choose how
     many passes to train, last 10% to score). The score table is printed.
  2. A tenth of the readers are left out, then given vectors afterwards with the books frozen,
     once with this file's code and once with scoring.fit_reader, the code the API runs. The
     two must agree.
  3. Everything is trained on all ratings and written to recommender/model/."""

import gzip
import json
import sys
import time
from datetime import date
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from recommender import model as serving_model
from recommender import scoring
from recommender.scoring import STARS

HERE = Path(__file__).resolve().parent.parent
RATINGS = HERE / "data" / "ratings.csv"
CATALOG = HERE / "model" / "catalog.json.gz"

DIMS, RATE, MAX_PASSES, BATCH = 64, 0.03, 16, 2048
# How new readers are fitted at request time (settings.recommender_passes, _rate and _fits).
READER_PASSES, READER_RATE, READER_FITS = 5, 0.03, 8
# How much of the typical reader's taste the API takes out before ranking (settings.recommender_own_taste).
OWN_TASTE = 0.5
SHARES = (0.0, 0.25, 0.5, 0.75, 1.0)
dev = "cuda" if torch.cuda.is_available() else "cpu"
GRADED = torch.tensor([0.0] + [STARS[s] for s in range(1, 6)], device=dev)   # index = stars


# ---------------------------------------------------------------- data


def load_ratings():
    """Ratings as (reader, catalog row, stars), sorted by reader and then by time."""
    with gzip.open(CATALOG, "rt", encoding="utf-8") as f:
        works = json.load(f)["books"]
    arr = np.loadtxt(RATINGS, delimiter=",", skiprows=1, dtype=np.int64)
    row_of = np.full(arr[:, 1].max() + 1, -1, dtype=np.int64)
    for row, work in enumerate(works):
        row_of[work["book_ids"]] = row
    u, b, r = arr[:, 0] - 1, row_of[arr[:, 1]], arr[:, 2]
    in_catalog = b >= 0
    print(f"{len(arr):,} public ratings; {in_catalog.mean():.1%} are for the {len(works):,} catalog books")
    u, b, r = u[in_catalog], b[in_catalog], r[in_catalog]
    # Two editions of one work rated by the same reader: keep the later rating.
    pair = u * len(works) + b
    _, last = np.unique(pair[::-1], return_index=True)
    keep = np.sort(len(pair) - 1 - last)
    u, b, r = u[keep], b[keep], r[keep]
    order = np.argsort(u, kind="stable")           # the file is in time order, so this keeps it per reader
    return works, u[order], b[order], r[order]


class Data:
    """The ratings on the device, split by time within each reader."""

    def __init__(self, u, b, r, n_books):
        self.n_users, self.n_books = int(u.max()) + 1, n_books
        counts = np.bincount(u, minlength=self.n_users)
        start = np.concatenate([[0], np.cumsum(counts)[:-1]])
        frac = (np.arange(len(u)) - start[u]) / counts[u]
        split = np.where(frac < 0.8, 0, np.where(frac < 0.9, 1, 2))
        self.all = tuple(torch.from_numpy(x).to(dev) for x in (u, b, r))
        self.parts, self.ptr, self.held = {}, {}, {}
        for k, name in enumerate(("train", "val", "test")):
            m = split == k
            su, sb, sr = u[m], b[m], r[m]
            self.parts[name] = tuple(torch.from_numpy(x).to(dev) for x in (su, sb, sr))
            self.ptr[name] = np.searchsorted(su, np.arange(self.n_users + 1))
            if name != "train":                    # each reader's held-out ratings, padded to one width
                width = int(np.bincount(su, minlength=self.n_users).max())
                pos = np.arange(len(su)) - self.ptr[name][su]
                items, stars = np.zeros((self.n_users, width), dtype=np.int64), np.zeros((self.n_users, width), dtype=np.int64)
                items[su, pos], stars[su, pos] = sb, sr
                self.held[name] = (torch.from_numpy(items).to(dev), torch.from_numpy(stars).to(dev))

    def rated(self, name, a, b):
        lo, hi = self.ptr[name][a], self.ptr[name][b]
        m = torch.zeros(b - a, self.n_books, dtype=torch.bool, device=dev)
        m[self.parts[name][0][lo:hi] - a, self.parts[name][1][lo:hi]] = True
        return m


def events(u, b, r, n_books):
    """Training events for the two outcomes. A book's picks_up vector is row [book] of the
    book table and its enjoys vector is row [n_books + book]."""
    ones = torch.ones(len(u), device=dev)
    return dict(reader=torch.cat([u, u]), book=torch.cat([b, b + n_books]), truth=torch.cat([ones, GRADED[r]]), guess_for=u)


# ---------------------------------------------------------------- the rule, in batches


@torch.no_grad()
def fit(ev, n_users, n_books, passes, rate, seed=0, frozen=None, after_pass=None):
    gen = torch.Generator().manual_seed(1000 + seed)
    if frozen is None:
        U = (0.1 * torch.randn(n_users, DIMS, generator=gen)).to(dev)
        B = (0.1 * torch.randn(2 * n_books, DIMS, generator=gen)).to(dev)
    else:                                          # books frozen: readers start at zero and only they move
        U, B = torch.zeros(n_users, DIMS, device=dev), frozen
    guesses = len(ev["guess_for"])
    for done in range(1, passes + 1):
        guess = torch.randint(n_books, (guesses,), generator=gen).to(dev)      # one guessed "no" per rated book
        reader = torch.cat([ev["reader"], ev["guess_for"]])
        book = torch.cat([ev["book"], guess])
        truth = torch.cat([ev["truth"], torch.zeros(guesses, device=dev)])
        order = torch.randperm(len(reader), generator=gen).to(dev)
        for s in range(0, len(reader), BATCH):
            idx = order[s:s + BATCH]
            u, b = reader[idx], book[idx]
            uv, bv = U[u], B[b]
            change = (rate * (torch.sigmoid((uv * bv).sum(1)) - truth[idx]))[:, None]
            U.index_add_(0, u, -change * bv)
            if frozen is None:
                B.index_add_(0, b, -change * uv)
        if after_pass:
            after_pass(done, U, B)
    return U, B


def rankers(U, B, n_books):
    picks, enjoy = B[:n_books], B[n_books:]
    out = {"picks_up": lambda a, b: U[a:b] @ picks.T, "enjoys": lambda a, b: U[a:b] @ enjoy.T}
    for lean in (0.25, 0.5, 1.0, 2.0):
        out[f"blend, lean {lean}"] = lambda a, b, lean=lean: lean * F.logsigmoid(U[a:b] @ picks.T) + F.logsigmoid(U[a:b] @ enjoy.T)
    return out


@torch.no_grad()
def score(data: Data, rank, which, only=None, bestsellers=None, chunk=8192):
    """On one held-out slice, averaged over readers:
    unread   a held-out like (4-5 stars) outranks a book the reader never rated
    top10    share of held-out likes that appear in the reader's top 10
    taste    a held-out like outranks a held-out 1-2 star book
    and, when `bestsellers` (a mask of the most-liked books) is given:
    generic  share of the reader's top 10 that are bestsellers
    spread   how many different books appear in anyone's top 10"""
    other = "test" if which == "val" else "val"
    items_all, stars_all = data.held[which]
    tot = dict(unread=0.0, top10=0.0, n=0, taste=0.0, n_taste=0, generic=0.0)
    shown = torch.zeros(data.n_books, dtype=torch.bool, device=dev)
    for a in range(0, data.n_users, chunk):
        b = min(a + chunk, data.n_users)
        sc = rank(a, b).float()
        items, stars = items_all[a:b], stars_all[a:b]
        like = stars >= 4
        n_like = like.sum(1)
        chosen = torch.ones(b - a, dtype=torch.bool, device=dev) if only is None else only[a:b]
        has = (n_like > 0) & chosen
        held = sc.gather(1, items)
        train, mine, others = data.rated("train", a, b), data.rated(which, a, b), data.rated(other, a, b)
        rated = train | mine | others
        srt = sc.masked_fill(rated, float("inf")).sort(dim=1).values
        below = (torch.searchsorted(srt, held.contiguous()) + torch.searchsorted(srt, held.contiguous(), right=True)) / 2
        unread = ((below / (~rated).sum(1, keepdim=True)) * like).sum(1) / n_like.clamp(min=1)
        top = sc.masked_fill(train | others, float("-inf")).topk(10, dim=1).indices
        found = ((top[:, :, None] == items[:, None, :]).any(1) & like).sum(1) / n_like.clamp(min=1)
        tot["unread"] += float(unread[has].sum()); tot["top10"] += float(found[has].sum()); tot["n"] += int(has.sum())
        if bestsellers is not None:
            tot["generic"] += float(bestsellers[top[has]].float().mean(1).sum())
            shown[top[has].flatten()] = True
        low = (stars >= 1) & (stars <= 2)
        pairs = like[:, :, None] & low[:, None, :]
        n_pairs = pairs.sum((1, 2))
        ok = (n_pairs > 0) & chosen
        wins = (held[:, :, None] > held[:, None, :]).float() + 0.5 * (held[:, :, None] == held[:, None, :]).float()
        tot["taste"] += float(((wins * pairs).sum((1, 2)) / n_pairs.clamp(min=1))[ok].sum()); tot["n_taste"] += int(ok.sum())
    return dict(unread=100 * tot["unread"] / tot["n"], top10=100 * tot["top10"] / tot["n"], taste=100 * tot["taste"] / max(1, tot["n_taste"]),
                generic=100 * tot["generic"] / tot["n"], spread=int(shown.sum()))


def line(name, m, bestsellers=False):
    text = f"   {name:<28} like outranks unread {m['unread']:5.1f}% | likes found in top 10 {m['top10']:4.1f}% | like outranks dislike {m['taste']:5.1f}%"
    return text + (f" | top 10 that are bestsellers {m['generic']:4.1f}% | different books shown {m['spread']:,}" if bestsellers else "")


def own_taste(U, typical, share):
    """scoring.own_taste for every reader at once: take `share` of each vector's shadow on the typical reader out."""
    unit = typical / typical.norm()
    return U - share * (U @ unit)[:, None] * unit


# ---------------------------------------------------------------- the three runs


def main() -> int:
    works, u, b, r = load_ratings()
    data = Data(u, b, r, len(works))
    n_users, n_books = data.n_users, data.n_books
    print(f"device {dev}; {n_users:,} readers, {n_books:,} books, {len(u):,} ratings; {DIMS} numbers per vector, rate {RATE}", flush=True)
    report = []

    # 1. How well does it predict ratings it has not seen, and how many passes is best?
    best, t0 = dict(score=-1.0), time.time()

    def check(done, U, B):
        if done % 2:
            return
        rank = rankers(U, B, n_books)
        value = score(data, rank["picks_up"], "val")["unread"] + score(data, rank["enjoys"], "val")["taste"]
        if value > best["score"]:
            best.update(score=value, passes=done, U=U.clone(), B=B.clone())

    fit(events(*data.parts["train"], n_books), n_users, n_books, MAX_PASSES, RATE, after_pass=check)
    passes = best["passes"]
    report.append(f"Scores on each reader's last 10% of ratings ({passes} passes was best of {MAX_PASSES}; {time.time() - t0:.0f}s):")
    for name, rank in rankers(best["U"], best["B"], n_books).items():
        report.append(line(name, score(data, rank, "test")))
    # The same blend with the typical reader's taste taken out of every reader before ranking.
    tu, tb, tr = data.parts["train"]
    liked = torch.bincount(tb[tr >= 4], minlength=n_books)
    bestsellers = torch.zeros(n_books, dtype=torch.bool, device=dev)
    bestsellers[liked.topk(100).indices] = True
    lean = "blend, lean 0.5"
    report.append("\nTaking the typical reader's taste out before ranking (blend with lean 0.5; bestsellers = the 100 most-liked books):")
    for share in SHARES:
        ranked = rankers(own_taste(best["U"], best["U"].mean(0), share), best["B"], n_books)[lean]
        report.append(line(f"share taken out {share}", score(data, ranked, "test", bestsellers=bestsellers), bestsellers=True))
    print("\n".join(report), flush=True)

    # 2. Readers who were never in training, fitted afterwards with the books frozen.
    gen = torch.Generator().manual_seed(7)
    new = torch.zeros(n_users, dtype=torch.bool)
    new[torch.randperm(n_users, generator=gen)[: n_users // 10]] = True
    sample = torch.zeros(n_users, dtype=torch.bool)
    sample[new.nonzero()[:300, 0]] = True
    new, sample = new.to(dev), sample.to(dev)
    keep = ~new[tu]
    U_old, frozen = fit(events(tu[keep], tb[keep], tr[keep], n_books), n_users, n_books, passes, RATE)
    typical_old = U_old[~new].mean(0)
    section = [f"\nNew readers (books trained without them; scored on {int(sample.sum())} of them, blend with lean 0.5):"]
    section.append(line("had they been in training", score(data, rankers(best["U"], best["B"], n_books)[lean], "test", sample)))
    mine = sample[tu]
    U_batched, _ = fit(events(tu[mine], tb[mine], tr[mine], n_books), n_users, n_books, READER_PASSES, READER_RATE, frozen=frozen)
    section.append(line("fitted here, books frozen", score(data, rankers(U_batched, frozen, n_books)[lean], "test", sample)))
    # The same readers through the code the API runs.
    keys = [w["key"] for w in works]
    authors = [(w.get("author_key") or [w["key"]])[0] for w in works]
    served = serving_model.build(keys, frozen[:n_books].tolist(), frozen[n_books:].tolist(), [0] * n_books, authors)
    U_served = torch.zeros(n_users, DIMS, device=dev)
    ptr, t0 = data.ptr["train"], time.time()
    for reader in sample.nonzero()[:, 0].tolist():
        rows, stars = tb[ptr[reader]:ptr[reader + 1]].tolist(), tr[ptr[reader]:ptr[reader + 1]].tolist()
        history = [scoring.Event(keys[row], scoring.PICKS_UP, 1.0) for row in rows] + [scoring.Event(keys[row], scoring.ENJOYS, STARS[s]) for row, s in zip(rows, stars)]
        U_served[reader] = torch.tensor(scoring.fit_reader(served, history, f"{reader}", READER_PASSES, READER_RATE, READER_FITS), device=dev)
    per_reader = (time.time() - t0) / int(sample.sum()) * 1000
    section.append(line(f"scoring.fit_reader, {READER_FITS} fits", score(data, rankers(U_served, frozen, n_books)[lean], "test", sample)))
    section.append(f"   (scoring.fit_reader took {per_reader:.0f} ms per reader in plain Python)")
    section.append("  the same fitted readers, with the typical reader's taste taken out by scoring.own_taste:")
    for share in SHARES:
        U_own = torch.zeros(n_users, DIMS, device=dev)
        for reader in sample.nonzero()[:, 0].tolist():
            U_own[reader] = torch.tensor(scoring.own_taste(U_served[reader].tolist(), typical_old.tolist(), share), device=dev)
        section.append(line(f"share taken out {share}", score(data, rankers(U_own, frozen, n_books)[lean], "test", sample, bestsellers=bestsellers), bestsellers=True))
    # A reader who has only just started: the same readers, fitted from their first few ratings only.
    for first in (8, 20):
        fitted = {}
        for reader in sample.nonzero()[:, 0].tolist():
            rows, stars = tb[ptr[reader]:ptr[reader + 1]][:first].tolist(), tr[ptr[reader]:ptr[reader + 1]][:first].tolist()
            history = [scoring.Event(keys[row], scoring.PICKS_UP, 1.0) for row in rows] + [scoring.Event(keys[row], scoring.ENJOYS, STARS[s]) for row, s in zip(rows, stars)]
            fitted[reader] = scoring.fit_reader(served, history, f"{reader}", READER_PASSES, READER_RATE, READER_FITS)
        section.append(f"  fitted from only their first {first} ratings:")
        for share in SHARES:
            U_own = torch.zeros(n_users, DIMS, device=dev)
            for reader, vector in fitted.items():
                U_own[reader] = torch.tensor(scoring.own_taste(vector, typical_old.tolist(), share), device=dev)
            section.append(line(f"share taken out {share}", score(data, rankers(U_own, frozen, n_books)[lean], "test", sample, bestsellers=bestsellers), bestsellers=True))
    print("\n".join(section), flush=True)
    report += section

    # 3. The model that ships: every rating, the number of passes chosen above.
    all_u, all_b, all_r = data.all
    U, B = fit(events(all_u, all_b, all_r, n_books), n_users, n_books, passes, RATE)
    if not torch.isfinite(B).all():
        print("training produced non-finite numbers; nothing written", file=sys.stderr)
        return 1
    likes = torch.bincount(all_b[all_r >= 4], minlength=n_books).tolist()
    folder = CATALOG.parent
    (folder / "vectors.bin").write_bytes(B.cpu().numpy().astype("<f2").tobytes())      # picks_up table, then enjoys table
    meta = dict(keys=keys, authors=authors, likes=likes, typical=U.mean(0).tolist(), dims=DIMS, made=date.today().isoformat(), source="goodbooks-10k",
                trained=dict(readers=n_users, ratings=len(u), passes=passes, rate=RATE, reader_passes=READER_PASSES, reader_rate=READER_RATE, reader_fits=READER_FITS, own_taste=OWN_TASTE))
    (folder / "vectors.json").write_text(json.dumps(meta, separators=(",", ":")))
    (HERE / "training" / "last_run.txt").write_text("\n".join(report) + "\n")
    size = sum((folder / name).stat().st_size for name in ("vectors.bin", "vectors.json")) / 1e6
    print(f"\nwrote {n_books:,} books to recommender/model/vectors.bin and vectors.json ({size:.1f} MB); scores saved to recommender/training/last_run.txt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
