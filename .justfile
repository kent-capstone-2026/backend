# Recipes are single commands that mean the same in sh and PowerShell, so they run on Linux,
# macOS and Windows alike. Python tools go through `uv run --no-project`, which finds .venv
# on its own (bin/ or Scripts\) once `just setup` has made it.
set windows-shell := ["powershell.exe", "-NoLogo", "-NoProfile", "-Command"]

# Everything started from here uses the local Postgres in compose.yaml, even when
# .env.local (pulled from Vercel) names another database. A real DATABASE_URL in the
# shell still wins.
export DATABASE_URL := env("DATABASE_URL", "postgresql://bookbinding:bookbinding@localhost:5433/bookbinding")


# Where the API listens. Not 5000: macOS's AirPlay Receiver holds that port.
port := env("API_PORT", "5080")

# Create .venv and install the requirements into it. Safe to rerun; run it again after
# requirements.txt changes.
setup:
    uv venv --allow-existing --python ">=3.10,<3.15"
    uv pip install -r requirements-dev.txt

[parallel]
dev: fastapi ai-worker

fastapi: migrate
    uv run --no-project fastapi dev --port {{port}}

ai-worker: migrate
    uv run --no-project python worker.py

test: db
    uv run --no-project pytest

# Start the local Postgres (Docker) and wait until it accepts connections. When the API
# and the worker start together on a fresh machine, both try to create the container and
# one loses with "name already in use"; the second line then finds the container and waits.
# (Two lines, not `||`, which Windows PowerShell does not have.)
db:
    -docker compose up --detach --wait postgres
    docker compose up --detach --wait postgres

# Bring the local database up to the latest migration.
migrate: db
    uv run --no-project alembic upgrade head

# Throw the local database away and rebuild it from the migrations.
db-reset:
    docker compose down --volumes
    just migrate

# Apply migrations to the production database. Pull its settings first:
#   vercel env pull --environment=production .env.production.local
[confirm("Run migrations against the PRODUCTION database? (y/N)")]
migrate-prod:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ ! -f .env.production.local ]; then
        echo "Missing .env.production.local; run: vercel env pull --environment=production .env.production.local" >&2
        exit 1
    fi
    DATABASE_URL="$(uv run --no-project python -c 'from dotenv import dotenv_values; print(dotenv_values(".env.production.local")["DATABASE_URL"])')" uv run --no-project alembic upgrade head

# Put the recommender's catalog and trained model (recommender/data/model/) into the local
# database: the catalog's books, so every pick has a book page to open, then the vectors.
# Safe to rerun; needed once after `db-reset`. Without the files, picks stay empty: get the
# folder from whoever trained the model, or see recommender/training/README.md.
recommender-load: migrate
    uv run --no-project python -m recommender.cli load

# The same for the production database, after `migrate-prod`.
[confirm("Load the recommender's catalog and model into the PRODUCTION database? (y/N)")]
recommender-load-prod:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ ! -f .env.production.local ]; then
        echo "Missing .env.production.local; run: vercel env pull --environment=production .env.production.local" >&2
        exit 1
    fi
    DATABASE_URL="$(uv run --no-project python -c 'from dotenv import dotenv_values; print(dotenv_values(".env.production.local")["DATABASE_URL"])')" uv run --no-project python -m recommender.cli load

# numpy and PyTorch are not backend dependencies: the recommender's two training steps borrow
# them from nixpkgs, with ROCm for an AMD GPU.
training-python := "nix shell --impure --expr '(builtins.getFlake \"nixpkgs\").legacyPackages.x86_64-linux.python313.withPackages (ps: [ ps.torchWithRocm ps.numpy ])' -c python"

# Rebuild the recommender's catalog from scratch: download the public reading data (6.6 GB),
# then find its books in Open Library's bulk files (17.5 GB read off the network, a few hours).
# Only needed to change which books the model knows; see recommender/training/README.md.
recommender-catalog:
    uv run --no-project python -m recommender.cli download
    {{training-python}} -m recommender.training.pack
    uv run --no-project python -m recommender.cli open-library
    uv run --no-project python -m recommender.cli match

# Retrain the recommender's book vectors on the catalog (about 20 minutes on a GPU), writing
# recommender/data/model/. Follow it with `just recommender-load`.
train-recommender:
    {{training-python}} -m recommender.training.train
