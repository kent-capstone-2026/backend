"""Reads bookshelf photos with a vision model through OpenRouter's Responses API.

One conversation per scan. The model is shown the photos and three tools: `crop`, which
returns an enlarged piece of a photo so it can take a second look at anything it cannot
read; `report_progress`, which sends one line about what it is doing to the waiting user;
and `submit_books`, which it calls once with the finished list. The loop below runs
the tools and resends the whole conversation each round, because the proxy keeps no
state. There is deliberately no cap on rounds or crops: the model stops when it has read
everything, and every round is reported through `on_round` so the cost can be watched.

Provider choice lives entirely in settings (SCAN_MODEL, SCAN_API_BASE_URL): the request
uses only the OpenAI-compatible surface, so any model OpenRouter routes to will do.
"""

import base64
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from openai import AsyncOpenAI

import images
from scans.schema import TOOLS, Extraction

log = logging.getLogger(__name__)

# How often the model may answer without calling a tool before we give up on it. This is
# a malfunction guard, not an iteration limit: a healthy run never hits it.
MAX_NUDGES = 3

INSTRUCTIONS = """You read photographs of bookshelves and list the books in them so the owner can add them to a digital library.

You are given one or more photos of the same bookshelf, with each photo's pixel size. Books may stand upright (spine visible), lie flat in stacks, or face outward.

How to work:
- Go shelf by shelf, top to bottom, and left to right within a shelf (top to bottom within a flat stack). Number shelves from 1 at the top.
- Read what is printed. Put the exact text you can see in raw_text, and your normalised best guess at the real title and author(s) in title and authors: fix spine abbreviations, casing and OCR-style slips. "TOLKIEN / THE HOBBIT" becomes title "The Hobbit", authors ["J.R.R. Tolkien"].
- Use the crop tool whenever text is small, blurry, angled or partly hidden. You may ask for several crops in one turn. Keep cropping until you have read everything that is legible; there is no limit on crops.
- The owner is watching a progress line while you work. Call report_progress with one short line whenever you start a new shelf or a new phase ("Reading shelf 2 of 5", "Checking the stack on the top shelf"). Send it in the same turn as your crop calls, never as a turn on its own.
- Never list a book you cannot see. If only a series name, publisher or a partial word is visible, still list it, with low confidence and the fragment in raw_text.
- source: "read" when you read the title or the author on the book itself; "inferred" when the title comes from context, such as the rest of a series, a cover design or a publisher mark, rather than printed text; "hidden" when a book is clearly there but its text is obscured.
- confidence: "high" when title and author are both read and clear; "medium" when one of them is read or inferred with good support; "low" otherwise.
- kind: "spine" for upright books, "flat" for books lying down, "face" for covers facing the camera.
- Include an ISBN only if you can actually read a barcode number or an ISBN.
- Books that are not on the bookshelf itself (on the floor, a desk, another piece of furniture) still go in the list, with out_of_frame set to true.
- Decorations, boxes, toys, candles and other non-book objects are not books. A box set or slipcase is one entry with kind "face" and a note saying so.
- Two copies of the same book are two entries, each with a note.

When you are done, call submit_books exactly once with the complete list. Do not describe the books in prose."""


@dataclass(frozen=True)
class Photo:
    """One uploaded photo: the stored bytes (for crops) and the view the model is shown."""

    index: int
    original: bytes
    view: bytes
    view_width: int
    view_height: int


@dataclass
class RoundInfo:
    """What one request to the model cost; passed to `on_round` after every round."""

    rounds: int
    crop_calls: int
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    cost: float | None
    model: str
    # Size of the conversation the model read in the latest round (not a running total).
    context_tokens: int = 0

    def as_stats(self) -> dict[str, Any]:
        return {
            "rounds": self.rounds,
            "crop_calls": self.crop_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cached_tokens": self.cached_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "context_tokens": self.context_tokens,
            "cost": self.cost,
            "model": self.model,
        }


OnRound = Callable[[RoundInfo], Awaitable[None]]
OnProgress = Callable[[str], Awaitable[None]]

PROGRESS_MAX_CHARS = 120


class ExtractionError(Exception):
    """The reading stage did not produce a usable list. `retryable=False` means another
    attempt cannot help (for example, the Audible account the import needs is gone)."""

    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


@dataclass
class _Totals:
    rounds: int = 0
    crop_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    cost: float | None = None
    cache_discount: float | None = None
    context_tokens: int = 0
    nudges: int = 0
    invalid_submissions: int = 0
    crop_log: list[dict] = field(default_factory=list)
    progress_log: list[str] = field(default_factory=list)


def data_url(jpeg: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")


def _opening_message(photos: list[Photo]) -> dict:
    lines = [f"This scan has {len(photos)} photo{'s' if len(photos) != 1 else ''} of one bookshelf."]
    for p in photos:
        lines.append(f"Photo {p.index}: {p.view_width}x{p.view_height} pixels.")
    lines.append("List every book you can see. Crop anything you cannot read, then call submit_books.")
    content: list[dict] = [{"type": "input_text", "text": "\n".join(lines)}]
    for p in photos:
        content.append({"type": "input_image", "image_url": data_url(p.view), "detail": "high"})
    return {"role": "user", "content": content}


def _replayable(item: Any) -> dict:
    """An output item in the form the API accepts back as input."""
    return item.model_dump(mode="json", by_alias=True, exclude_none=True)


def _usage_number(usage: Any, *path: str) -> int:
    node = usage
    for name in path:
        node = getattr(node, name, None)
        if node is None:
            return 0
    return int(node or 0)


def _usage_cost(usage: Any) -> float | None:
    # OpenRouter reports the charge alongside the token counts when it knows it.
    cost = getattr(usage, "cost", None)
    if cost is None and getattr(usage, "model_extra", None):
        cost = usage.model_extra.get("cost")
    return float(cost) if cost is not None else None


def progress_message(arguments: str | dict) -> str | None:
    """The model's one-line status, trimmed to something a label can show."""
    try:
        data = json.loads(arguments) if isinstance(arguments, str) else arguments
        message = " ".join(str(data.get("message", "")).split())
    except (ValueError, AttributeError):
        return None
    if not message:
        return None
    return message if len(message) <= PROGRESS_MAX_CHARS else message[: PROGRESS_MAX_CHARS - 1] + "…"


def _extra_number(obj: Any, name: str) -> float | None:
    """A field OpenRouter adds beyond the OpenAI shape (e.g. cache_discount on the response)."""
    value = getattr(obj, name, None)
    if value is None and getattr(obj, "model_extra", None):
        value = obj.model_extra.get(name)
    return float(value) if value is not None else None


def parse_submission(arguments: str | dict) -> Extraction:
    data = json.loads(arguments) if isinstance(arguments, str) else arguments
    return Extraction.model_validate(data)


def parse_from_text(text: str) -> Extraction | None:
    """A model that answers with JSON in prose instead of calling submit_books still counts."""
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return None
    try:
        return parse_submission(match.group(0))
    except Exception:
        return None


class Extractor:
    def __init__(
        self,
        client: AsyncOpenAI,
        model: str,
        reasoning_effort: str | None = None,
        provider_order: list[str] | None = None,
        cropper: Callable[..., tuple[images.Encoded, float]] = images.crop,
        cache_control: str | None = "ephemeral",
    ):
        self._client = client
        self.model = model
        self._effort = reasoning_effort or None
        self._provider_order = provider_order or []
        self._crop = cropper
        self._cache_control = cache_control or None

    def _request(self, input_items: list[dict]) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": self.model,
            "instructions": INSTRUCTIONS,
            # A copy: the list keeps growing after the request is built.
            "input": list(input_items),
            "tools": TOOLS,
            "tool_choice": "auto",
            "parallel_tool_calls": True,
            "include": ["reasoning.encrypted_content"],
        }
        if self._effort:
            request["reasoning"] = {"effort": self._effort}
        # OpenRouter-only fields travel in the body. The conversation is append-only, so a
        # breakpoint at its end makes every earlier round a cache read on the next request.
        extra: dict[str, Any] = {}
        if self._cache_control:
            extra["cache_control"] = {"type": self._cache_control}
        if self._provider_order:
            extra["provider"] = {"order": self._provider_order, "allow_fallbacks": True}
        if extra:
            request["extra_body"] = extra
        return request

    def _crop_output(self, call: Any, photos: list[Photo], totals: _Totals) -> dict:
        try:
            args = json.loads(call.arguments)
            photo = photos[int(args["photo_index"])]
            x, y, w, h = (int(args[k]) for k in ("x", "y", "width", "height"))
            if w <= 0 or h <= 0:
                raise ValueError("width and height must be positive")
            encoded, factor = self._crop(photo.original, (photo.view_width, photo.view_height), x, y, w, h)
        except (KeyError, ValueError, IndexError, TypeError, images.BadImage) as e:
            # Tell the model what went wrong so it can ask again with a valid box.
            return {"type": "function_call_output", "call_id": call.call_id, "output": f"crop failed: {e}"}
        totals.crop_calls += 1
        totals.crop_log.append({"photo_index": photo.index, "x": x, "y": y, "width": w, "height": h})
        text = f"Crop of photo {photo.index} at x={x}, y={y}, width={w}, height={h}, shown {factor:.1f}x larger ({encoded.width}x{encoded.height} pixels)."
        return {
            "type": "function_call_output",
            "call_id": call.call_id,
            "output": [
                {"type": "input_text", "text": text},
                {"type": "input_image", "image_url": data_url(encoded.data), "detail": "high"},
            ],
        }

    async def extract(self, photos: list[Photo], on_round: OnRound | None = None, on_progress: OnProgress | None = None) -> tuple[Extraction, dict]:
        """Run the conversation to completion. Returns the list and the run's statistics.
        `on_round` is called after every request; `on_progress` whenever the model reports
        what it is doing, so the message can be shown straight away."""
        totals = _Totals()
        input_items: list[dict] = [_opening_message(photos)]

        while True:
            response = await self._client.responses.create(**self._request(input_items))
            totals.rounds += 1
            usage = getattr(response, "usage", None)
            totals.context_tokens = _usage_number(usage, "input_tokens")
            totals.input_tokens += _usage_number(usage, "input_tokens")
            totals.output_tokens += _usage_number(usage, "output_tokens")
            totals.reasoning_tokens += _usage_number(usage, "output_tokens_details", "reasoning_tokens")
            totals.cached_tokens += _usage_number(usage, "input_tokens_details", "cached_tokens")
            totals.cache_write_tokens += _usage_number(usage, "input_tokens_details", "cache_write_tokens")
            cost = _usage_cost(usage)
            if cost is not None:
                totals.cost = (totals.cost or 0.0) + cost
            discount = _extra_number(response, "cache_discount")
            if discount is not None:
                totals.cache_discount = (totals.cache_discount or 0.0) + discount

            output = list(getattr(response, "output", None) or [])
            input_items.extend(_replayable(item) for item in output)
            calls = [item for item in output if getattr(item, "type", None) == "function_call"]

            result: Extraction | None = None
            tool_outputs: list[dict] = []
            for call in calls:
                if call.name == "crop":
                    tool_outputs.append(self._crop_output(call, photos, totals))
                elif call.name == "report_progress":
                    tool_outputs.append({"type": "function_call_output", "call_id": call.call_id, "output": "noted"})
                    message = progress_message(call.arguments)
                    if message:
                        totals.progress_log.append(message)
                        if on_progress is not None:
                            await on_progress(message)
                elif call.name == "submit_books":
                    try:
                        result = parse_submission(call.arguments)
                    except Exception as e:  # malformed JSON or schema violation
                        totals.invalid_submissions += 1
                        if totals.invalid_submissions > MAX_NUDGES:
                            raise ExtractionError(f"submit_books arguments never validated: {e}") from e
                        tool_outputs.append({"type": "function_call_output", "call_id": call.call_id, "output": f"rejected: {e}. Call submit_books again with valid arguments."})
                else:
                    tool_outputs.append({"type": "function_call_output", "call_id": call.call_id, "output": f"unknown tool {call.name}"})

            if on_round is not None:
                await on_round(RoundInfo(
                    rounds=totals.rounds, crop_calls=totals.crop_calls,
                    input_tokens=totals.input_tokens, output_tokens=totals.output_tokens,
                    reasoning_tokens=totals.reasoning_tokens, cached_tokens=totals.cached_tokens,
                    cache_write_tokens=totals.cache_write_tokens, cost=totals.cost, model=self.model,
                    context_tokens=totals.context_tokens,
                ))

            if result is not None:
                return result, self._stats(totals)

            if calls:
                input_items.extend(tool_outputs)
                continue

            # No tool call: maybe the list came as text, otherwise ask for the tool call.
            text = getattr(response, "output_text", "") or ""
            parsed = parse_from_text(text) if text else None
            if parsed is not None:
                return parsed, self._stats(totals)
            status = getattr(response, "status", None)
            if status not in (None, "completed"):
                detail = getattr(response, "incomplete_details", None) or getattr(response, "error", None)
                raise ExtractionError(f"model response {status}: {detail}")
            totals.nudges += 1
            if totals.nudges > MAX_NUDGES:
                raise ExtractionError("model finished without calling submit_books")
            log.info("scan model answered without a tool call; nudging (%d)", totals.nudges)
            input_items.append({"role": "user", "content": [{"type": "input_text", "text": "Call submit_books now with the complete list (use crop first if anything is still unread)."}]})

    @staticmethod
    def _stats(totals: _Totals) -> dict:
        return {
            "rounds": totals.rounds,
            "crop_calls": totals.crop_calls,
            "input_tokens": totals.input_tokens,
            "output_tokens": totals.output_tokens,
            "reasoning_tokens": totals.reasoning_tokens,
            "cached_tokens": totals.cached_tokens,
            "cache_write_tokens": totals.cache_write_tokens,
            "context_tokens": totals.context_tokens,
            "cost": totals.cost,
            "cache_discount": totals.cache_discount,
            "nudges": totals.nudges,
            "crops": totals.crop_log,
            "progress": totals.progress_log,
        }


def build_client(api_key: str, base_url: str) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        max_retries=3,
        timeout=600,
        # OpenRouter shows these on its dashboard; harmless anywhere else.
        default_headers={"HTTP-Referer": "https://github.com/kent-capstone-2026", "X-Title": "Bookbinding"},
    )
