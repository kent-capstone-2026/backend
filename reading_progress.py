"""How far a reader is through a book on their shelf.

Every shelf entry has a stage (ReadingProgress). When more is known, it also has a percentage
and where that came from: "manual" (the reader set it) or a digital library ("audible").

Two rules keep the sources from fighting:
- What the reader sets themselves wins. Once progress_source is "manual", syncs leave the
  entry alone; clearing the percentage (setting it to None) hands the entry back to them.
- A digital library only ever moves a book forward, in percentage and in stage.
"""

from models import BookshelfEntry, ReadingProgress, utcnow

MANUAL = "manual"
STAGES = [
    ReadingProgress.NOT_STARTED,
    ReadingProgress.JUST_STARTED,
    ReadingProgress.HALFWAY,
    ReadingProgress.ALMOST_FINISHED,
    ReadingProgress.DONE,
]


def stage_for(percent: int) -> ReadingProgress:
    if percent >= 100:
        return ReadingProgress.DONE
    if percent >= 75:
        return ReadingProgress.ALMOST_FINISHED
    if percent >= 25:
        return ReadingProgress.HALFWAY
    if percent > 0:
        return ReadingProgress.JUST_STARTED
    return ReadingProgress.NOT_STARTED


def set_percent(entry: BookshelfEntry, percent: int | None) -> None:
    """The reader's own percentage, which also sets the stage. None clears it."""
    entry.progress_updated_at = utcnow()
    if percent is None:
        entry.progress_percent = None
        entry.progress_source = None
        return
    entry.progress_percent = percent
    entry.progress_source = MANUAL
    entry.reading_progress = stage_for(percent)


def set_stage(entry: BookshelfEntry, stage: ReadingProgress) -> None:
    """The reader moved the book to a stage by hand."""
    entry.reading_progress = stage
    entry.progress_source = MANUAL
    entry.progress_updated_at = utcnow()
    if stage == ReadingProgress.DONE:
        entry.progress_percent = 100
    elif stage == ReadingProgress.NOT_STARTED:
        entry.progress_percent = None
    elif entry.progress_percent is not None and stage_for(entry.progress_percent) != stage:
        # The old number no longer fits the stage they picked.
        entry.progress_percent = None


def apply_synced(entry: BookshelfEntry, percent: int | None, finished: bool, source: str) -> bool:
    """Progress reported by a digital library. Returns whether it changed the entry."""
    if entry.progress_source == MANUAL:
        return False
    new = 100 if finished else percent
    if new is None or new <= 0:
        return False
    stage = stage_for(new)
    if STAGES.index(stage) < STAGES.index(ReadingProgress(entry.reading_progress)):
        return False
    if entry.progress_percent is not None and new <= entry.progress_percent:
        return False
    entry.progress_percent = new
    entry.progress_source = source
    entry.progress_updated_at = utcnow()
    entry.reading_progress = stage
    return True
