"""Read bookshelf photos from the command line, without the API, database or worker.

    python -m scans.cli shelf.jpg [more.jpg ...] [--no-match] [--json out.json]

Useful for trying a model on a photo and for building an evaluation set: the output
lists every book with its raw text, confidence and Open Library match, then the cost."""

import argparse
import asyncio
import json
import sys
from pathlib import Path

import images
from scans import matching
from scans.extraction import Extractor, Photo, build_client
from settings import settings


async def run(paths: list[Path], do_match: bool, out: Path | None) -> int:
    if not settings.openrouter_api_key:
        print("OPENROUTER_API_KEY is not set (backend/.env.local)", file=sys.stderr)
        return 2
    photos = []
    for index, path in enumerate(paths):
        original = images.normalize_upload(path.read_bytes())
        view = images.model_view(original.data)
        photos.append(Photo(index=index, original=original.data, view=view.data, view_width=view.width, view_height=view.height))
        print(f"photo {index}: {path.name} stored {original.width}x{original.height}, shown {view.width}x{view.height}")

    async def on_round(info):
        print(f"  round {info.rounds}: {info.crop_calls} crops so far, {info.input_tokens} in ({info.cached_tokens} cached, {info.cache_write_tokens} written) / {info.output_tokens} out tokens" + (f", ${info.cost:.4f}" if info.cost is not None else ""))

    async def on_progress(message):
        print(f"  progress: {message}")

    extractor = Extractor(build_client(settings.openrouter_api_key, settings.scan_api_base_url), settings.scan_model, settings.scan_reasoning_effort, settings.scan_provider_order, cache_control=settings.scan_cache_control)
    print(f"model: {settings.scan_model}")
    extraction, stats = await extractor.extract(photos, on_round, on_progress)

    rows = []
    for book in sorted(extraction.books, key=lambda b: (b.out_of_frame, b.photo_index, b.shelf or 0, b.position)):
        row = book.model_dump(mode="json")
        if do_match:
            found = matching.match(book)
            row["match_state"] = found.state
            row["match_score"] = found.score
            row["selected_key"] = found.selected_key
            row["candidates"] = [{"key": d["key"], "title": d.get("title"), "authors": d.get("author_name", []), "score": d["score"]} for d in found.candidates]
        rows.append(row)
        flag = {"high": " ", "medium": "?", "low": "!"}[book.confidence]
        where = f"p{book.photo_index} s{book.shelf or '-'} #{book.position:<3}"
        match_text = ""
        if do_match:
            best = row["candidates"][0] if row["candidates"] else None
            match_text = f"  -> {row['match_state']}" + (f" {best['score']} {best['title']} / {', '.join(best['authors'])}" if best else "")
        print(f"{flag} {where} {book.title} — {', '.join(book.authors) or '?'}  [{book.source}; raw: {book.raw_text or ''}]{match_text}")

    if extraction.photo_notes:
        print(f"notes: {extraction.photo_notes}")
    print(f"\n{len(rows)} books; {stats['rounds']} rounds, {stats['crop_calls']} crops, {stats['input_tokens']} in / {stats['output_tokens']} out tokens ({stats['reasoning_tokens']} reasoning; {stats['cached_tokens']} read from cache, {stats['cache_write_tokens']} written to it)" + (f", cost ${stats['cost']:.4f}" if stats.get("cost") is not None else "") + (f", cache discount ${stats['cache_discount']:.4f}" if stats.get("cache_discount") is not None else ""))
    if out:
        out.write_text(json.dumps({"books": rows, "photo_notes": extraction.photo_notes, "stats": stats}, indent=2))
        print(f"wrote {out}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("photos", nargs="+", type=Path)
    parser.add_argument("--no-match", action="store_true", help="skip the Open Library lookups")
    parser.add_argument("--json", type=Path, help="also write the result to this file")
    args = parser.parse_args()
    sys.exit(asyncio.run(run(args.photos, not args.no_match, args.json)))


if __name__ == "__main__":
    main()
