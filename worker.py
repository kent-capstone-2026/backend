"""The scan worker: a separate process that reads bookshelf photos.

    python worker.py

It claims the oldest `queued` scan (select ... for update skip locked, so several workers
can share the queue), runs it, and writes the result back; SCAN_WORKERS scans run at the
same time in one process. When the worker stops or dies, the rows it was holding go back
to `queued` and start over: from the photos, or from the model's answer if it had already
arrived (the one thing kept mid-way). A cancel is noticed at the next heartbeat, after the
model round in flight."""

import asyncio
import logging
import os
import signal
import socket
import sys

from sqlmodel import Session, select

from database import engine
from models import Scan, ScanStatus, WorkerStatus, utcnow
from scans.extraction import ExtractionError, Extractor, build_client
from scans.service import ScanCancelled, as_utc, discard_photos, process_scan, run_maintenance, stale_before
from settings import settings

log = logging.getLogger("worker")

POLL_SECONDS = 1.0
STALE_CHECK_SECONDS = 60.0
# How often a worker announces itself; the API treats one unseen for 3x this as gone.
PRESENCE_SECONDS = 10.0
PRESENCE_FORGET_SECONDS = 300.0
# Expiry of unconfirmed scans and pruning of old rows: once at startup, then hourly.
MAINTENANCE_SECONDS = 3600.0


# --- Queue operations (synchronous; the loops call them through asyncio.to_thread) ----------


def claim(worker_id: str) -> str | None:
    """Take the oldest queued scan, or None when the queue is empty."""
    with Session(engine) as session:
        statement = (
            select(Scan)
            .where(Scan.status == ScanStatus.QUEUED.value)
            .order_by(Scan.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        scan = session.exec(statement).first()
        if scan is None:
            return None
        now = utcnow()
        scan.status = ScanStatus.PROCESSING.value
        scan.worker_id = worker_id
        scan.attempts += 1
        scan.started_at = now
        scan.heartbeat_at = now
        scan.error = None
        scan.progress = "Starting"
        session.add(scan)
        session.commit()
        return scan.id


def requeue(scan_id: str) -> None:
    """Put a scan this worker was running back at the front of the queue, unless it was cancelled."""
    with Session(engine) as session:
        scan = session.get(Scan, scan_id)
        if scan is None or scan.status != ScanStatus.PROCESSING.value:
            return
        scan.status = ScanStatus.QUEUED.value
        scan.worker_id = None
        scan.heartbeat_at = None
        scan.progress = None
        session.add(scan)
        session.commit()


def requeue_abandoned(only_stale: bool) -> int:
    """Scans left in `processing` by a worker that is gone. On startup every one of them
    (a previous run of this worker); while running, only those with a stale heartbeat
    (another worker that died). They start over, from the photos or from a saved model answer."""
    with Session(engine) as session:
        rows = session.exec(select(Scan).where(Scan.status == ScanStatus.PROCESSING.value)).all()
        cutoff = stale_before()
        count = 0
        for scan in rows:
            if only_stale and scan.heartbeat_at is not None and as_utc(scan.heartbeat_at) > cutoff:
                continue
            scan.status = ScanStatus.QUEUED.value
            scan.worker_id = None
            scan.heartbeat_at = None
            scan.progress = None
            session.add(scan)
            count += 1
        session.commit()
        return count


def record_failure(scan_id: str, error: str, final: bool = False) -> str:
    """A run crashed: retry later, or fail the scan once it has crashed enough times
    (or at once, when `final` says a retry cannot help)."""
    with Session(engine) as session:
        scan = session.get(Scan, scan_id)
        if scan is None or scan.status != ScanStatus.PROCESSING.value:
            return "ignored"
        scan.error = error[:1000]
        scan.worker_id = None
        scan.progress = None
        if final or scan.attempts >= settings.scan_max_attempts:
            scan.status = ScanStatus.FAILED.value
            scan.finished_at = utcnow()
        else:
            scan.status = ScanStatus.QUEUED.value
            scan.heartbeat_at = None
        session.add(scan)
        session.commit()
        return scan.status


# --- Presence -----------------------------------------------------------------------------------


def announce(worker_id: str, model: str, slots: int, running: int) -> None:
    """Record that this worker is alive (and forget workers that have been silent for long)."""
    with Session(engine) as session:
        row = session.get(WorkerStatus, worker_id)
        if row is None:
            row = WorkerStatus(id=worker_id)
        row.model = model
        row.slots = slots
        row.running = running
        row.last_seen_at = utcnow()
        session.add(row)
        cutoff = utcnow().timestamp() - PRESENCE_FORGET_SECONDS
        for other in session.exec(select(WorkerStatus).where(WorkerStatus.id != worker_id)).all():
            if as_utc(other.last_seen_at).timestamp() < cutoff:
                session.delete(other)
        session.commit()


def retire(worker_id: str) -> None:
    with Session(engine) as session:
        row = session.get(WorkerStatus, worker_id)
        if row is not None:
            session.delete(row)
            session.commit()


async def presence_loop(stop: asyncio.Event, worker_id: str, model: str, slots: int, running: dict) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(announce, worker_id, model, slots, running["count"])
        except Exception:
            log.exception("could not announce worker presence")
        try:
            await asyncio.wait_for(stop.wait(), timeout=PRESENCE_SECONDS)
        except asyncio.TimeoutError:
            pass


# --- The loops --------------------------------------------------------------------------------


async def run_one(scan_id: str, extractor: Extractor) -> None:
    log.info("scan %s: starting", scan_id)
    try:
        await process_scan(scan_id, extractor)
    except ScanCancelled:
        log.info("scan %s: cancelled by the user", scan_id)
        await asyncio.to_thread(discard_photos, scan_id)
    except asyncio.CancelledError:
        # The worker is shutting down; the scan starts over on the next run.
        await asyncio.to_thread(requeue, scan_id)
        raise
    except ExtractionError as e:
        log.warning("scan %s: %s", scan_id, e)
        outcome = await asyncio.to_thread(record_failure, scan_id, str(e), not e.retryable)
        log.info("scan %s: %s", scan_id, outcome)
    except Exception as e:
        log.exception("scan %s: crashed", scan_id)
        outcome = await asyncio.to_thread(record_failure, scan_id, f"{type(e).__name__}: {e}")
        log.info("scan %s: %s", scan_id, outcome)


async def claim_loop(index: int, worker_id: str, extractor: Extractor, stop: asyncio.Event, running: dict) -> None:
    while not stop.is_set():
        scan_id = await asyncio.to_thread(claim, worker_id)
        if scan_id is None:
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
            except asyncio.TimeoutError:
                pass
            continue
        running["count"] += 1
        try:
            await run_one(scan_id, extractor)
        finally:
            running["count"] -= 1


def maintenance() -> dict:
    with Session(engine) as session:
        return run_maintenance(session)


async def maintenance_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            counts = await asyncio.to_thread(maintenance)
            if any(counts.values()):
                log.info("maintenance: expired %d scan(s), deleted %d old row(s)", counts["expired"], counts["deleted"])
        except Exception:
            log.exception("maintenance pass failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=MAINTENANCE_SECONDS)
        except asyncio.TimeoutError:
            pass


async def stale_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=STALE_CHECK_SECONDS)
        except asyncio.TimeoutError:
            count = await asyncio.to_thread(requeue_abandoned, True)
            if count:
                log.warning("requeued %d scan(s) with a stale heartbeat", count)


def build_extractor() -> Extractor:
    if not settings.openrouter_api_key:
        raise RuntimeError("OPENROUTER_API_KEY is not set; see backend/.env.example")
    client = build_client(settings.openrouter_api_key, settings.scan_api_base_url)
    return Extractor(client, settings.scan_model, settings.scan_reasoning_effort, settings.scan_provider_order, cache_control=settings.scan_cache_control)


async def main() -> None:
    worker_id = f"{socket.gethostname()}-{os.getpid()}"
    extractor = build_extractor()
    requeued = requeue_abandoned(only_stale=False)
    if requeued:
        log.info("requeued %d scan(s) left over from a previous run", requeued)
    log.info("worker %s: model %s, %d scans at a time", worker_id, settings.scan_model, settings.scan_workers)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    running = {"count": 0}
    tasks = [asyncio.create_task(claim_loop(i, worker_id, extractor, stop, running)) for i in range(settings.scan_workers)]
    tasks.append(asyncio.create_task(stale_loop(stop)))
    tasks.append(asyncio.create_task(maintenance_loop(stop)))
    tasks.append(asyncio.create_task(presence_loop(stop, worker_id, extractor.model, settings.scan_workers, running)))
    await stop.wait()
    log.info("stopping; running scans go back to the queue")
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    retire(worker_id)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
