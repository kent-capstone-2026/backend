from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlmodel import Session

import mail
from auth.middleware import RequireAuthMiddleware
from auth.routes import router as auth_router
from books import save_book, search
from database import create_db_and_tables, get_session
from open_library import cover_url
from settings import settings
from shelf import router as shelf_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not settings.auth_secret:
        raise RuntimeError("AUTH_SECRET is not set; see backend/.env.example")
    create_db_and_tables()
    # Settings are read once at startup; after editing .env.local the server must be restarted.
    print(f"Mail: {mail.describe()}", flush=True)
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

app.include_router(auth_router)
app.include_router(shelf_router)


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
def health():
    return {"status": "ok", "mail": mail.delivery_kind()}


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
