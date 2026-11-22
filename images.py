"""Photo handling for shelf scans, all with Pillow.

Three sizes matter: what we keep (the upload, capped at STORED_MAX_EDGE so crops have real
detail), what the model is shown (MODEL_VIEW_MAX_EDGE, the largest size vision models take
without downscaling), and crops (regions of the stored photo enlarged for a second look).
"""

from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageOps, UnidentifiedImageError

STORED_MAX_EDGE = 4096
FEED_MAX_EDGE = 1600
MODEL_VIEW_MAX_EDGE = 2576
CROP_MAX_EDGE = 1600
# Smaller crops than this are enlarged; bigger ones are only isolated.
CROP_MIN_EDGE = 800

ACCEPTED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}


class BadImage(ValueError):
    """The upload could not be decoded as a photo."""


@dataclass(frozen=True)
class Encoded:
    data: bytes
    width: int
    height: int


def _encode(img: Image.Image, quality: int) -> Encoded:
    out = BytesIO()
    img.save(out, "JPEG", quality=quality, optimize=True)
    return Encoded(out.getvalue(), img.width, img.height)


def _open(data: bytes) -> Image.Image:
    try:
        img = Image.open(BytesIO(data))
        img.load()
    except (UnidentifiedImageError, OSError, ValueError) as e:
        raise BadImage("That file is not a photo we can read") from e
    # Phones store the rotation in EXIF; apply it so spines are upright in the pixels.
    img = ImageOps.exif_transpose(img)
    return img.convert("RGB")


def open_photo(data: bytes) -> Image.Image:
    """Decode an upload into an upright RGB image at its original size."""
    return _open(data)


def normalize_upload(data: bytes) -> Encoded:
    """Decode an uploaded photo, apply its EXIF rotation, cap the long edge and re-encode as
    plain JPEG. Saving a new image drops the metadata, including any GPS position."""
    img = _open(data)
    img.thumbnail((STORED_MAX_EDGE, STORED_MAX_EDGE), Image.LANCZOS)
    return _encode(img, 90)


def feed_photo(data: bytes) -> Encoded:
    """A photo shared in the community feed: upright, metadata (GPS included) dropped, and
    small enough to scroll past quickly."""
    img = _open(data)
    img.thumbnail((FEED_MAX_EDGE, FEED_MAX_EDGE), Image.LANCZOS)
    return _encode(img, 85)


def model_view(data: bytes) -> Encoded:
    """The photo at the size the model is shown."""
    img = _open(data)
    img.thumbnail((MODEL_VIEW_MAX_EDGE, MODEL_VIEW_MAX_EDGE), Image.LANCZOS)
    return _encode(img, 88)


def crop(data: bytes, view_size: tuple[int, int], x: int, y: int, width: int, height: int) -> tuple[Encoded, float]:
    """Cut `x, y, width, height` (pixels in the model's view of the photo) out of the stored
    photo and enlarge it. Returns the crop and how much bigger it is than the view."""
    img = _open(data)
    view_w, view_h = view_size
    scale = img.width / view_w if view_w else 1.0
    # Clamp to the photo; a box that ends up empty is the caller's mistake.
    left = max(0, min(img.width - 1, round(x * scale)))
    top = max(0, min(img.height - 1, round(y * scale)))
    right = max(left + 1, min(img.width, round((x + width) * scale)))
    bottom = max(top + 1, min(img.height, round((y + height) * scale)))
    region = img.crop((left, top, right, bottom))
    long_edge = max(region.width, region.height)
    if long_edge < CROP_MIN_EDGE:
        factor = min(CROP_MAX_EDGE, CROP_MIN_EDGE * 2) / long_edge
        region = region.resize((max(1, round(region.width * factor)), max(1, round(region.height * factor))), Image.LANCZOS)
    elif long_edge > CROP_MAX_EDGE:
        region.thumbnail((CROP_MAX_EDGE, CROP_MAX_EDGE), Image.LANCZOS)
    encoded = _encode(region, 90)
    return encoded, encoded.width / max(1, width)
