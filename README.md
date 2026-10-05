# Backend

FastAPI backend with a local SQLite database. Needs Python 3.10 or newer.

## Setup

From this folder, on Windows (PowerShell or cmd):

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt
copy .env.example .env
```

On Linux or macOS:

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
```

Copying `.env.example` to `.env` is part of setup. `.env` holds your local settings and is not committed.

## Run

```
python -m fastapi dev main.py
```

The API is at http://127.0.0.1:8000 and its docs are at http://127.0.0.1:8000/docs. The SQLite file `database.db` is created on first start. There are no migrations yet, so delete it if the models change.

## Test

```
pytest
```

Tests use their own temporary database and never call Open Library.
