export PATH := source_directory() / ".venv/bin" + ":" + env("PATH")


[parallel]
dev: fastapi ai-worker

fastapi:
    fastapi dev --port 5000

ai-worker:
    python3 worker.py
