"""Where scan photos live while a scan is reviewed: a Vercel Blob store.

The SDK reads BLOB_READ_WRITE_TOKEN from the environment (settings.py loads .env.local).
These are the synchronous calls: FastAPI runs `def` routes in a thread pool and the worker
goes through asyncio.to_thread, so neither blocks an event loop. Tests replace the three
functions with an in-memory fake."""

from vercel.blob import sync as blob

from settings import settings


class StorageUnavailable(RuntimeError):
    """No blob store is configured (BLOB_READ_WRITE_TOKEN is missing)."""


def configured() -> bool:
    return bool(settings.blob_token)


def _access() -> str:
    return "public" if settings.blob_access == "public" else "private"


def put_photo(pathname: str, data: bytes) -> str:
    """Store a JPEG and return its delivery URL."""
    if not configured():
        raise StorageUnavailable("BLOB_READ_WRITE_TOKEN is not set")
    result = blob.put_blob(pathname, data, access=_access(), content_type="image/jpeg", allow_overwrite=True)
    return result.url


def get_photo(pathname: str) -> bytes:
    return blob.get_blob(pathname, access=_access()).body


def delete_photos(pathnames: list[str]) -> None:
    """Deleting a missing blob is not an error, so this is safe to repeat."""
    if pathnames:
        blob.delete_blob(list(pathnames))
