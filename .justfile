export PATH := source_directory() / ".venv/bin" + ":" + env("PATH")
# Everything started from here uses the local Postgres in compose.yaml, even when
# .env.local (pulled from Vercel) names another database. A real DATABASE_URL in the
# shell still wins.
export DATABASE_URL := env("DATABASE_URL", "postgresql://bettereads:bettereads@localhost:5433/bettereads")


[parallel]
dev: fastapi ai-worker

fastapi: migrate
    fastapi dev --port 5000

ai-worker: migrate
    python3 worker.py

test: db
    pytest

# Start the local Postgres (Docker) and wait until it accepts connections. When the API
# and the worker start together on a fresh machine, both try to create the container and
# one loses with "name already in use"; its retry then finds the container and waits.
db:
    docker compose up --detach --wait postgres || docker compose up --detach --wait postgres

# Bring the local database up to the latest migration.
migrate: db
    alembic upgrade head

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
    DATABASE_URL="$(python3 -c 'from dotenv import dotenv_values; print(dotenv_values(".env.production.local")["DATABASE_URL"])')" alembic upgrade head

# Put the recommender's catalog and trained model (recommender/data/model/) into the local
# database: the catalog's books, so every pick has a book page to open, then the vectors.
# Safe to rerun; needed once after `db-reset`. Without the files, picks stay empty: get the
# folder from whoever trained the model, or see recommender/training/README.md.
recommender-load: migrate
    python3 -m recommender.cli load

# The same for the production database, after `migrate-prod`.
[confirm("Load the recommender's catalog and model into the PRODUCTION database? (y/N)")]
recommender-load-prod:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ ! -f .env.production.local ]; then
        echo "Missing .env.production.local; run: vercel env pull --environment=production .env.production.local" >&2
        exit 1
    fi
    DATABASE_URL="$(python3 -c 'from dotenv import dotenv_values; print(dotenv_values(".env.production.local")["DATABASE_URL"])')" python3 -m recommender.cli load

# numpy and PyTorch are not backend dependencies: the recommender's two training steps borrow
# them from nixpkgs, with ROCm for an AMD GPU.
training-python := "nix shell --impure --expr '(builtins.getFlake \"nixpkgs\").legacyPackages.x86_64-linux.python313.withPackages (ps: [ ps.torchWithRocm ps.numpy ])' -c python"

# Rebuild the recommender's catalog from scratch: download the public reading data (6.6 GB),
# then find its books in Open Library's bulk files (17.5 GB read off the network, a few hours).
# Only needed to change which books the model knows; see recommender/training/README.md.
recommender-catalog:
    python3 -m recommender.cli download
    {{training-python}} -m recommender.training.pack
    python3 -m recommender.cli open-library
    python3 -m recommender.cli match

# Retrain the recommender's book vectors on the catalog (about 20 minutes on a GPU), writing
# recommender/data/model/. Follow it with `just recommender-load`.
train-recommender:
    {{training-python}} -m recommender.training.train
