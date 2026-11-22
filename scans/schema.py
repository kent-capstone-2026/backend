"""What the model hands back for a scan, and the tool definitions that make it do so.

The final answer arrives as a `submit_books` tool call rather than free text or a
provider-specific "structured output" flag, so the same request works on every model
OpenRouter routes to. The arguments are validated with the pydantic models below."""

from typing import Literal

from pydantic import BaseModel, Field, field_validator

Confidence = Literal["high", "medium", "low"]
Source = Literal["read", "inferred", "hidden"]
Kind = Literal["spine", "flat", "face"]


class ShelfBook(BaseModel):
    title: str = Field(min_length=1)
    authors: list[str] = []
    # Exactly what was printed on the book; `title`/`authors` are the normalised guess.
    raw_text: str | None = None
    confidence: Confidence = "medium"
    source: Source = "read"
    kind: Kind | None = None
    photo_index: int = 0
    # Shelves are numbered from 1 at the top; position is the order left to right.
    shelf: int | None = None
    position: int = 0
    isbn: str | None = None
    # On the floor, a desk or another piece of furniture rather than the bookshelf.
    out_of_frame: bool = False
    notes: str | None = None
    # Set by digital-library imports, never by the vision model (BOOK_SCHEMA below doesn't
    # offer them): the item's id there, and how far the reader had got.
    external_id: str | None = None
    progress_percent: int | None = None
    finished: bool = False

    @field_validator("title", "raw_text", "isbn", "notes", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("authors", mode="before")
    @classmethod
    def _clean_authors(cls, value):
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        return [a.strip() for a in value if isinstance(a, str) and a.strip()]

    @field_validator("isbn", mode="after")
    @classmethod
    def _digits_only(cls, value):
        if value is None:
            return None
        digits = "".join(ch for ch in value if ch.isdigit() or ch in "Xx")
        return digits.upper() if len(digits) in (10, 13) else None


class Extraction(BaseModel):
    books: list[ShelfBook]
    # Anything the model wants the reviewer to know about the photo as a whole.
    photo_notes: str | None = None


# JSON Schema for the submit_books arguments, written out by hand so it is explicit about
# what each field means; strict providers require every property listed under `required`.
BOOK_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "title": {"type": "string", "description": "Normalised title of the book (fix spine abbreviations, casing and slips)."},
        "authors": {"type": "array", "items": {"type": "string"}, "description": "Normalised author names; empty if none can be read or inferred."},
        "raw_text": {"type": ["string", "null"], "description": "The text exactly as printed on the book, as read."},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "source": {"type": "string", "enum": ["read", "inferred", "hidden"], "description": "read: title or author read off the book; inferred: from series/cover context; hidden: the book is there but its text is obscured."},
        "kind": {"type": ["string", "null"], "enum": ["spine", "flat", "face", None], "description": "spine: upright; flat: lying down; face: cover towards the camera."},
        "photo_index": {"type": "integer", "description": "Which photo the book is in, starting at 0."},
        "shelf": {"type": ["integer", "null"], "description": "Shelf number, 1 at the top."},
        "position": {"type": "integer", "description": "Order within the shelf, left to right (top to bottom in a stack), starting at 1."},
        "isbn": {"type": ["string", "null"], "description": "Only if a barcode number or ISBN is actually legible."},
        "out_of_frame": {"type": "boolean", "description": "True when the book is not on the bookshelf itself."},
        "notes": {"type": ["string", "null"], "description": "Anything the reviewer should know, e.g. 'box set', 'second copy'."},
    },
    "required": ["title", "authors", "raw_text", "confidence", "source", "kind", "photo_index", "shelf", "position", "isbn", "out_of_frame", "notes"],
}

CROP_TOOL = {
    "type": "function",
    "name": "crop",
    "description": (
        "Return an enlarged crop of one photo so small, blurry, angled or partly hidden text can be read. "
        "Coordinates are pixels in the photo as shown to you (each photo's size is stated in the message). "
        "Use it freely on any book you cannot read confidently, and ask for several crops in one turn when useful."
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "photo_index": {"type": "integer", "description": "Which photo, starting at 0."},
            "x": {"type": "integer", "description": "Left edge in pixels."},
            "y": {"type": "integer", "description": "Top edge in pixels."},
            "width": {"type": "integer"},
            "height": {"type": "integer"},
        },
        "required": ["photo_index", "x", "y", "width", "height"],
    },
    "strict": True,
}

PROGRESS_TOOL = {
    "type": "function",
    "name": "report_progress",
    "description": (
        "Tell the owner what you are doing right now, in one short plain line they will see while they wait, "
        "for example 'Reading shelf 2 of 5' or 'Taking a closer look at the paperbacks on shelf 3'. "
        "Call it when you move on to a new shelf or a new phase, in the same turn as your crop calls, never as a turn by itself."
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {"message": {"type": "string", "description": "At most 80 characters, plain words, no markdown."}},
        "required": ["message"],
    },
    "strict": True,
}

SUBMIT_TOOL = {
    "type": "function",
    "name": "submit_books",
    "description": "Hand in the finished list of every book in the photos. Call it exactly once, when you are done reading.",
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "books": {"type": "array", "items": BOOK_SCHEMA},
            "photo_notes": {"type": ["string", "null"], "description": "Anything about the photos as a whole the reviewer should know, or null."},
        },
        "required": ["books", "photo_notes"],
    },
    "strict": True,
}

TOOLS = [CROP_TOOL, PROGRESS_TOOL, SUBMIT_TOOL]
