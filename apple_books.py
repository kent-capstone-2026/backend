"""Apple Books' best seller charts, from its public feed. No key or account is needed.

The feed is Apple's older RSS generator: it is not documented any more but still serves, and
it is the only one with a chart per genre. Only discover.py calls this, through its cache, so
a day when Apple is down shows the last chart we kept.
"""

import httpx

# Our own name only: the Open Library contact address is for Open Library.
USER_AGENT = "BookshelfCapstone/0.1"
FEED_URL = "https://itunes.apple.com/us/rss/toppaidebooks/limit={limit}{genre}/json"


def chart(genre_id: int | None = None, limit: int = 100) -> list[dict]:
    """The best-selling ebooks right now, best first: overall, or in one of Apple's genres.
    Entries are the feed's own ({"im:name": {"label": ...}, "im:artist": ..., ...})."""
    genre = f"/genre={genre_id}" if genre_id else ""
    response = httpx.get(FEED_URL.format(limit=limit, genre=genre), headers={"User-Agent": USER_AGENT}, timeout=15, follow_redirects=True)
    response.raise_for_status()
    entries = response.json()["feed"].get("entry", [])
    # A chart of one comes back as the entry itself, not a list of one.
    return [entries] if isinstance(entries, dict) else entries
