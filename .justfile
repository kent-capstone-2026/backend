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
