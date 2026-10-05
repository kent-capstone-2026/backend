from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlmodel import Session

from books import save_book, search
from database import create_db_and_tables, get_session
from open_library import cover_url


@asynccontextmanager
async def lifespan(_app: FastAPI):
    create_db_and_tables()
    yield


app = FastAPI(lifespan=lifespan)

# The Expo web dev server runs on a different port than this API.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:8081"],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


class BookOut(BaseModel):
    open_library_key: str
    book_name: str
    authors: list[str]
    first_publish_year: int | None
    cover_url: str | None


class SaveBookRequest(BaseModel):
    # The search the book came from. We only save books we returned for a search.
    query: str
    open_library_key: str


def to_book_out(doc: dict) -> BookOut:
    return BookOut(
        open_library_key=doc["key"],
        book_name=doc["title"],
        authors=doc.get("author_name", []),
        first_publish_year=doc.get("first_publish_year"),
        cover_url=cover_url(doc["cover_i"]) if "cover_i" in doc else None,
    )


@app.get("/")
def read_root():
    return {"Hello": "World"}


@app.get("/items/{item_id}")
def read_item(item_id: int, q: str | None = None):
    return {"item_id": item_id, "q": q}


@app.get("/books/search")
def find_books(
    title: str = Query(min_length=1), session: Session = Depends(get_session)
) -> list[BookOut]:
    try:
        return [to_book_out(doc) for doc in search(session, title)]
    except httpx.HTTPError:
        raise HTTPException(502, "Open Library is unavailable")


@app.post("/books", status_code=204)
def add_book(body: SaveBookRequest, session: Session = Depends(get_session)):
    if save_book(session, body.query, body.open_library_key) is None:
        raise HTTPException(404, "That book wasn't in the search results")
