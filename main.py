from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlmodel import Session

import mail
from profiles import router as profile_router
from community import router as community_router
import storage
from auth.middleware import RequireAuthMiddleware
from auth.routes import router as auth_router
from books import save_book, search
from database import engine, get_session
from audible_routes import router as audible_router
from book_page import router as book_page_router
from bestsellers import router as bestsellers_router
from trivia import router as trivia_router
from library import router as library_router
from open_library import cover_url, search_isbn
from recommender import store as recommender_store
from recommender.routes import router as recommender_router
from scans.routes import router as scans_router
from settings import settings


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not settings.auth_secret:
        raise RuntimeError("AUTH_SECRET is not set; see backend/.env.example")
    print(f"Database: {engine.url.render_as_string(hide_password=True)}", flush=True)
    # Settings are read once at startup; after editing .env.local the server must be restarted.
    print(f"Mail: {mail.describe()}", flush=True)
    print(f"Scans: model {settings.scan_model}, photo storage {'configured' if storage.configured() else 'NOT configured'} (run worker.py to process them)", flush=True)
    yield


app = FastAPI(lifespan=lifespan)

# Middleware runs outermost-last-added: CORS must wrap the auth check so browsers get
# CORS headers on 401s and preflights never need a token.
app.add_middleware(RequireAuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_origin_regex=settings.cors_origin_regex,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
)

app.include_router(profile_router)
app.include_router(community_router)
app.include_router(auth_router)
app.include_router(scans_router)
app.include_router(library_router)
app.include_router(audible_router)
app.include_router(book_page_router)
app.include_router(bestsellers_router)
app.include_router(trivia_router)
app.include_router(recommender_router)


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


@app.get("/health")
def health(session: Session = Depends(get_session)):
    from scans.routes import readers_online

    # How many books the recommender's model knows; 0 means none has been loaded into this
    # database (`python -m recommender.cli load`).
    trained = recommender_store.loaded(session)
    return {
        "status": "ok",
        "mail": mail.delivery_kind(),
        "scan_model": settings.scan_model,
        "photo_storage": storage.configured(),
        "readers_online": readers_online(session),
        "recommender_books": trained.books if trained else 0,
    }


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


@app.get("/books/isbn/{isbn}")
def find_by_isbn(isbn: str) -> list[BookOut]:
    """Exact lookup for the barcode on the back of a book (EAN-13 is the ISBN-13)."""
    digits = "".join(ch for ch in isbn if ch.isdigit() or ch in "Xx")
    if len(digits) not in (10, 13):
        raise HTTPException(422, "An ISBN has 10 or 13 digits")
    try:
        return [to_book_out(doc) for doc in search_isbn(digits) if "key" in doc]
    except httpx.HTTPError:
        raise HTTPException(502, "Open Library is unavailable")


@app.post("/books", status_code=204)
def add_book(body: SaveBookRequest, session: Session = Depends(get_session)):
    if save_book(session, body.query, body.open_library_key) is None:
        raise HTTPException(404, "That book wasn't in the search results")
