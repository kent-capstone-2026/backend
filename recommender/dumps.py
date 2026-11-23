"""Open Library's bulk files ("dumps"), read straight off the network.

Each dump is one gzip file of tab-separated lines:

    type    key    revision    last modified    the record as JSON

The editions dump is 12.6 GB compressed and about five times that unpacked, so it is never
saved: `lines` unpacks it as it arrives and, when the connection drops, asks the server for
the rest from the byte where it stopped. https://openlibrary.org/developers/dumps

httpx is imported where the network is used, so the rest of this file also works in the
training environment, which does not have it."""

import json
import re
import time
import zlib
from collections.abc import Iterator

LATEST = "https://openlibrary.org/data/ol_dump_{kind}_latest.txt.gz"
ISBN_LISTS = re.compile(rb'"isbn_1[03]": \[([^\]]*)\]')
ISBN = re.compile(rb"[0-9][0-9Xx -]{8,16}")
# A connection slower than this (bytes a second, measured over its first 20 seconds) is dropped
# and asked for again, up to a few times: the next one usually lands on a faster server.
SLOW, PATIENCE = 1_500_000, 6


def resolve(kind: str) -> tuple[str, int]:
    """Where the newest dump of this kind ("editions", "works", "authors") is, and its size.

    Open Library redirects to one of the Internet Archive's servers, and they are not equally
    fast. The address returned is the Archive's own redirect for the same file, which picks a
    server again on every connection (see SLOW)."""
    import httpx

    response = httpx.head(LATEST.format(kind=kind), follow_redirects=True, timeout=60)
    response.raise_for_status()
    item = re.search(r"/items/([^/]+/[^/]+)$", str(response.url))
    url = f"https://archive.org/download/{item.group(1)}" if item else str(response.url)
    return url, int(response.headers["content-length"])


def lines(url: str, size: int, report=None) -> Iterator[bytes]:
    """Every line of the gzip file at `url`. `report(bytes so far)` is called now and then."""
    import httpx

    unzip = zlib.decompressobj(wbits=31)  # 31: a gzip file
    offset, tail, failures, reported, slow = 0, b"", 0, 0, 0
    while offset < size:
        try:
            with httpx.stream("GET", url, headers={"Range": f"bytes={offset}-"}, follow_redirects=True, timeout=httpx.Timeout(60, read=180)) as response:
                if response.status_code != 206:
                    raise httpx.HTTPError(f"expected a partial answer, got {response.status_code}")
                began, start, judged = time.monotonic(), offset, False
                for chunk in response.iter_raw(1 << 20):
                    offset += len(chunk)
                    failures = 0
                    while chunk:
                        text = unzip.decompress(chunk)
                        chunk = b""
                        if unzip.eof:  # a gzip file can be several files end to end
                            chunk, unzip = unzip.unused_data, zlib.decompressobj(wbits=31)
                        parts = (tail + text).split(b"\n")
                        tail = parts.pop()
                        yield from parts
                    if report and offset - reported >= 256 << 20:
                        reported = offset
                        report(offset)
                    if not judged and time.monotonic() - began > 20:
                        judged = True
                        if (offset - start) / (time.monotonic() - began) < SLOW and slow < PATIENCE:
                            slow += 1
                            print(f"   slow server at {offset / 1e9:.2f} GB; reconnecting", flush=True)
                            break
        except httpx.HTTPError as error:
            failures += 1
            if failures > 30:
                raise
            print(f"   connection lost at {offset / 1e9:.2f} GB ({error!r}); asking for the rest in {min(60, 5 * failures)} s", flush=True)
            time.sleep(min(60, 5 * failures))
    if tail:
        yield tail


def isbn13(isbn: str) -> str | None:
    """Any ISBN as its 13-digit form, or None when it isn't one."""
    isbn = isbn.replace("-", "").replace(" ", "").upper()
    if len(isbn) == 13 and isbn.isdigit():
        return isbn
    if len(isbn) == 10 and isbn[:9].isdigit():
        digits = "978" + isbn[:9]
        check = (10 - sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(digits)) % 10) % 10
        return digits + str(check)
    return None


def record(line: bytes) -> dict:
    return json.loads(line[line.index(b"\t{") + 1 :])


def editions_with(wanted: set[str], source: Iterator[bytes]) -> Iterator[tuple[str, str, str, str, int]]:
    """From the editions dump, every (ISBN-13, work key, edition key, language, cover id) whose
    ISBN is in `wanted`. Only lines that hit are parsed as JSON; the rest cost one regex."""
    for line in source:
        lists = ISBN_LISTS.findall(line)
        if not lists:
            continue
        isbns = {isbn13(found.decode("ascii", "ignore")) for group in lists for found in ISBN.findall(group)}
        hits = isbns & wanted
        if not hits:
            continue
        edition = record(line)
        works = edition.get("works") or []
        if not works or not works[0].get("key"):
            continue
        languages = edition.get("languages") or []
        language = languages[0].get("key", "").rsplit("/", 1)[-1] if languages else ""
        cover = next((c for c in edition.get("covers") or [] if isinstance(c, int) and c > 0), 0)
        for isbn in sorted(hits):
            yield isbn, works[0]["key"], line.split(b"\t", 2)[1].decode(), language, cover


def save(url: str, path, report=None) -> None:
    """Download a big file to `path`, picking up where an earlier attempt stopped."""
    import httpx

    failures = 0
    while True:
        have = path.stat().st_size if path.exists() else 0
        try:
            with httpx.stream("GET", url, headers={"Range": f"bytes={have}-"}, follow_redirects=True, timeout=httpx.Timeout(60, read=180)) as response:
                if response.status_code == 416:  # nothing left to ask for
                    return
                if response.status_code not in (200, 206):
                    raise httpx.HTTPError(f"got {response.status_code}")
                with open(path, "ab" if response.status_code == 206 else "wb") as out:
                    for chunk in response.iter_raw(1 << 20):
                        out.write(chunk)
                        have += len(chunk)
                        if report:
                            report(have)
            return
        except httpx.HTTPError as error:
            failures += 1
            if failures > 30:
                raise
            print(f"   connection lost at {have / 1e9:.2f} GB ({error!r}); resuming in {min(60, 5 * failures)} s", flush=True)
            time.sleep(min(60, 5 * failures))


def local_lines(path) -> Iterator[bytes]:
    """Every line of a dump that was saved to disk."""
    import gzip

    with gzip.open(path, "rb") as source:
        for line in source:
            yield line.rstrip(b"\n")


TITLE = re.compile(rb'"title": "((?:[^"\\]|\\.)*)"')


def works_with(keys: set[str], wanted_title, source: Iterator[bytes]) -> Iterator[tuple[str, int, str, str, int]]:
    """From the works dump, (key, revision, title, author keys, cover id) for every work whose
    key is in `keys` or whose title `wanted_title(title)` accepts. A work's revision number
    counts its edits, which makes it a rough measure of how well known the work is."""
    for line in source:
        parts = line.split(b"\t", 4)
        if len(parts) < 5:
            continue
        key = parts[1].decode()
        if key not in keys:
            found = TITLE.search(parts[4])
            if not found:
                continue
            try:
                title = json.loads(b'"' + found.group(1) + b'"')
            except ValueError:
                continue
            if not wanted_title(title):
                continue
        work = json.loads(parts[4])
        if not isinstance(work.get("title"), str) or not work["title"].strip():
            continue
        authors = []
        for entry in work.get("authors") or []:
            author = entry.get("author") if isinstance(entry, dict) else None
            author = author.get("key") if isinstance(author, dict) else author
            if isinstance(author, str) and author not in authors:
                authors.append(author)
        cover = next((c for c in work.get("covers") or [] if isinstance(c, int) and c > 0), 0)
        yield key, int(parts[2]), " ".join(work["title"].split()), ",".join(authors), cover


def authors_with(keys: set[str], source: Iterator[bytes]) -> Iterator[tuple[str, str]]:
    """From the authors dump, (key, name) for the authors in `keys`."""
    for line in source:
        parts = line.split(b"\t", 4)
        if len(parts) == 5 and parts[1].decode() in keys:
            name = json.loads(parts[4]).get("name")
            if isinstance(name, str) and name.strip():
                yield parts[1].decode(), " ".join(name.split())
