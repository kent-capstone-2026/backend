"""Daily book trivia: a few themed rounds a day, the same for everyone, with a leaderboard
per round and a streak for playing every day.

    GET  /trivia                          today's rounds, the user's streak and this week
    POST /trivia/rounds/{id}/play         show the next question and start its clock
    POST /trivia/rounds/{id}/answer       answer the shown question (null = time ran out)
    GET  /trivia/rounds/{id}/standings    the round's leaderboard

The server times every question and scores it, so answers can't be faked from the app.
Days are UTC: a round closes at the next UTC midnight.
"""

import random
import uuid
from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from auth.deps import CurrentUser
from auth.tokens import as_utc
from database import get_session
from models import TriviaAttempt, TriviaRound, User
from trivia_bank import QUESTIONS, TOPICS

router = APIRouter(prefix="/trivia", tags=["trivia"])

ROUNDS_PER_DAY = 3
QUESTIONS_PER_ROUND = 5
SECONDS_PER_QUESTION = 15
# Extra time allowed for the answer to travel back before it counts as too late.
GRACE_SECONDS = 2
# Points for a right answer: the base plus a bonus for every second left on the clock.
BASE_POINTS = 40
POINTS_PER_SECOND_LEFT = 4
STANDINGS_LIMIT = 20

BY_ID = {q["id"]: q for q in QUESTIONS}


def now() -> datetime:
    """The current time. Tests replace this to move the clock."""
    return datetime.now(timezone.utc)


def today() -> date:
    return now().date()


# --- Rounds -------------------------------------------------------------------------------


def topics_for(day: date) -> list[str]:
    """The day's topics, rotating so consecutive days lead with different ones."""
    keys = sorted(TOPICS)
    start = day.toordinal() % len(keys)
    return [keys[(start + i) % len(keys)] for i in range(min(ROUNDS_PER_DAY, len(keys)))]


def pick_questions(day: date, topic: str) -> list[str]:
    """The same questions for everyone on a given day: the draw is seeded by day and topic."""
    pool = sorted(q["id"] for q in QUESTIONS if q["topic"] == topic)
    return random.Random(f"{day.isoformat()}:{topic}").sample(pool, min(QUESTIONS_PER_ROUND, len(pool)))


def rounds_for(session: Session, day: date) -> list[TriviaRound]:
    """The day's rounds, created on first request."""
    topics = topics_for(day)

    def existing() -> dict[str, TriviaRound]:
        rows = session.exec(select(TriviaRound).where(TriviaRound.day == day)).all()
        return {r.topic: r for r in rows}

    found = existing()
    missing = [t for t in topics if t not in found]
    if missing:
        for topic in missing:
            session.add(TriviaRound(day=day, topic=topic, question_ids=pick_questions(day, topic)))
        try:
            session.commit()
        except IntegrityError:
            # A simultaneous request created them first; theirs are identical.
            session.rollback()
        found = existing()
    return [found[t] for t in topics if t in found]


def questions_of(round_: TriviaRound) -> list[dict]:
    # Questions removed from the bank since the round was made are skipped.
    return [BY_ID[i] for i in round_.question_ids if i in BY_ID]


# --- Output shapes -----------------------------------------------------------------------------


class QuestionOut(BaseModel):
    index: int
    text: str
    options: list[str]
    # Seconds left on this question's clock: the full time for a newly shown question, less
    # when the app comes back to one that was already on screen.
    seconds: int


class RoundOut(BaseModel):
    id: int
    topic: str
    title: str
    question_count: int
    # open: not started · in_progress: started, not finished · done: finished · closed: missed
    status: str
    score: int | None
    rank: int | None
    # People who have finished it.
    players: int
    closes_in_seconds: int


class PlayOut(BaseModel):
    round: RoundOut
    # The question to answer now; null once the round is finished.
    question: QuestionOut | None
    score: int
    correct: int
    answered: int


class AnswerIn(BaseModel):
    # Index of the chosen option, or null when the time ran out.
    choice: int | None


class AnswerOut(BaseModel):
    correct: bool
    correct_index: int
    points: int
    timed_out: bool
    play: PlayOut


class DayOut(BaseModel):
    day: date
    played: bool


class TriviaHomeOut(BaseModel):
    today: date
    streak: int
    best_streak: int
    # Monday to Sunday of this week.
    week: list[DayOut]
    rounds: list[RoundOut]


class StandingOut(BaseModel):
    rank: int
    name: str
    points: int
    correct: int
    is_you: bool


class StandingsOut(BaseModel):
    round: RoundOut
    players: int
    entries: list[StandingOut]
    # The user's own row, also when they are below the top of the list.
    you: StandingOut | None


# --- Helpers -----------------------------------------------------------------------------------


def closes_in(round_: TriviaRound) -> int:
    closing = datetime.combine(round_.day + timedelta(days=1), time.min, tzinfo=timezone.utc)
    return max(0, int((closing - now()).total_seconds()))


def elapsed_on(attempt: TriviaAttempt) -> float:
    """Seconds since the question on screen was shown."""
    return (now() - as_utc(attempt.question_started_at)).total_seconds()


def seconds_left(elapsed: float) -> int:
    """Whole seconds left on a question's clock. The score and the app's countdown both use
    this, so the points match what the screen showed."""
    return max(0, SECONDS_PER_QUESTION - int(elapsed))


def record(attempt: TriviaAttempt, questions: list[dict], choice: int | None, correct: bool, points: int) -> None:
    """Score the question on screen and move past it. No clock runs until the app asks for
    the next question (play), so reading a result costs nothing."""
    # JSON columns only save when reassigned, not when mutated in place.
    attempt.answers = [*attempt.answers, {"choice": choice, "correct": correct, "points": points}]
    attempt.score += points
    attempt.correct += int(correct)
    attempt.question_index += 1
    attempt.question_started_at = None
    if attempt.question_index >= len(questions):
        attempt.finished_at = now()


def ranked(session: Session, round_id: int) -> list[TriviaAttempt]:
    """Finished attempts, best first; ties go to whoever finished first."""
    return list(session.exec(
        select(TriviaAttempt)
        .where(TriviaAttempt.round_id == round_id, TriviaAttempt.finished_at.is_not(None))
        .order_by(TriviaAttempt.score.desc(), TriviaAttempt.finished_at, TriviaAttempt.id)
    ).all())


def rank_of(session: Session, attempt: TriviaAttempt) -> int:
    better = session.exec(
        select(func.count()).select_from(TriviaAttempt).where(
            TriviaAttempt.round_id == attempt.round_id,
            TriviaAttempt.finished_at.is_not(None),
            (TriviaAttempt.score > attempt.score)
            | ((TriviaAttempt.score == attempt.score) & (TriviaAttempt.finished_at < attempt.finished_at)),
        )
    ).one()
    return better + 1


def players_of(session: Session, round_id: int) -> int:
    return session.exec(
        select(func.count()).select_from(TriviaAttempt).where(TriviaAttempt.round_id == round_id, TriviaAttempt.finished_at.is_not(None))
    ).one()


def round_out(session: Session, round_: TriviaRound, attempt: TriviaAttempt | None) -> RoundOut:
    if attempt and attempt.finished_at:
        status = "done"
    elif round_.day != today():
        status = "closed"
    elif attempt:
        status = "in_progress"
    else:
        status = "open"
    return RoundOut(
        id=round_.id,
        topic=round_.topic,
        title=TOPICS.get(round_.topic, round_.topic),
        question_count=len(questions_of(round_)),
        status=status,
        score=attempt.score if attempt else None,
        rank=rank_of(session, attempt) if attempt and attempt.finished_at else None,
        players=players_of(session, round_.id),
        closes_in_seconds=closes_in(round_),
    )


def play_out(session: Session, round_: TriviaRound, attempt: TriviaAttempt) -> PlayOut:
    questions = questions_of(round_)
    question = None
    # A question is only sent once its clock is running, so it can't be read for free.
    if not attempt.finished_at and attempt.question_started_at and attempt.question_index < len(questions):
        q = questions[attempt.question_index]
        question = QuestionOut(
            index=attempt.question_index, text=q["question"], options=q["options"], seconds=seconds_left(elapsed_on(attempt))
        )
    return PlayOut(
        round=round_out(session, round_, attempt),
        question=question,
        score=attempt.score,
        correct=attempt.correct,
        answered=len(attempt.answers),
    )


def get_round(session: Session, round_id: int) -> TriviaRound:
    round_ = session.get(TriviaRound, round_id)
    if round_ is None:
        raise HTTPException(404, "No such round")
    return round_


def attempt_of(session: Session, round_id: int, user_id: uuid.UUID) -> TriviaAttempt | None:
    return session.exec(select(TriviaAttempt).where(TriviaAttempt.round_id == round_id, TriviaAttempt.user_id == user_id)).first()


def display_name(user: User) -> str:
    """First name and last initial; never the email address, which other players would see."""
    if user.first_name:
        return f"{user.first_name} {user.last_name[0]}." if user.last_name else user.first_name
    return "A reader"


def streaks(days: set[date], on: date) -> tuple[int, int]:
    """(current, best) runs of consecutive days played. The current run may end yesterday:
    a streak isn't lost until a whole day passes without playing."""
    best = run = 0
    for day in sorted(days):
        run = run + 1 if day - timedelta(days=1) in days else 1
        best = max(best, run)
    end = on if on in days else on - timedelta(days=1)
    current = 0
    while end in days:
        current += 1
        end -= timedelta(days=1)
    return current, best


# --- Routes --------------------------------------------------------------------------------------


@router.get("")
def trivia_home(user: CurrentUser, session: Session = Depends(get_session)) -> TriviaHomeOut:
    day = today()
    rounds = rounds_for(session, day)
    attempts = {a.round_id: a for a in session.exec(
        select(TriviaAttempt).where(TriviaAttempt.user_id == user.id, TriviaAttempt.round_id.in_([r.id for r in rounds]))
    ).all()}

    played_days = set(session.exec(
        select(TriviaRound.day).join(TriviaAttempt, TriviaAttempt.round_id == TriviaRound.id)
        .where(TriviaAttempt.user_id == user.id, TriviaAttempt.finished_at.is_not(None))
    ).all())
    current, best = streaks(played_days, day)
    monday = day - timedelta(days=day.weekday())
    week = [DayOut(day=d, played=d in played_days) for d in (monday + timedelta(days=i) for i in range(7))]

    return TriviaHomeOut(
        today=day,
        streak=current,
        best_streak=best,
        week=week,
        rounds=[round_out(session, r, attempts.get(r.id)) for r in rounds],
    )


@router.post("/rounds/{round_id}/play")
def play(round_id: int, user: CurrentUser, session: Session = Depends(get_session)) -> PlayOut:
    """Show the next question and start its clock; the app calls this for each question.
    A question already on screen keeps its clock, so leaving and coming back doesn't buy
    time: it comes back with only the seconds it has left. If those ran out while the app was
    away, it comes back with none, so the app sends it unanswered and shows it as timed out;
    the next question's clock waits until the player asks for it. Between questions no clock
    runs, so reading the last answer's result costs nothing."""
    round_ = get_round(session, round_id)
    attempt = attempt_of(session, round_id, user.id)
    if attempt and attempt.finished_at:
        return play_out(session, round_, attempt)
    if round_.day != today():
        raise HTTPException(409, "This round has closed")

    if attempt is None:
        attempt = TriviaAttempt(round_id=round_id, user_id=user.id, question_started_at=now())
        session.add(attempt)
        try:
            session.commit()
        except IntegrityError:
            # A double tap started it twice; use the one that won.
            session.rollback()
            attempt = attempt_of(session, round_id, user.id)
        session.refresh(attempt)
    elif attempt.question_started_at is None:
        attempt.question_started_at = now()
        session.commit()
        session.refresh(attempt)
    return play_out(session, round_, attempt)


@router.post("/rounds/{round_id}/answer")
def answer(round_id: int, body: AnswerIn, user: CurrentUser, session: Session = Depends(get_session)) -> AnswerOut:
    round_ = get_round(session, round_id)
    attempt = attempt_of(session, round_id, user.id)
    if attempt is None:
        raise HTTPException(409, "Start the round first")
    if attempt.finished_at:
        raise HTTPException(409, "You've already finished this round")
    if round_.day != today():
        raise HTTPException(409, "This round has closed")
    if attempt.question_started_at is None:
        raise HTTPException(409, "Open the next question first")

    questions = questions_of(round_)
    q = questions[attempt.question_index]
    if body.choice is not None and not 0 <= body.choice < len(q["options"]):
        raise HTTPException(422, "No such option")

    elapsed = elapsed_on(attempt)
    timed_out = body.choice is None or elapsed > SECONDS_PER_QUESTION + GRACE_SECONDS
    correct = not timed_out and body.choice == q["answer"]
    points = BASE_POINTS + POINTS_PER_SECOND_LEFT * seconds_left(elapsed) if correct else 0

    record(attempt, questions, body.choice, correct, points)
    session.commit()
    session.refresh(attempt)

    return AnswerOut(
        correct=correct,
        correct_index=q["answer"],
        points=points,
        timed_out=timed_out,
        play=play_out(session, round_, attempt),
    )


@router.get("/rounds/{round_id}/standings")
def standings(round_id: int, user: CurrentUser, session: Session = Depends(get_session)) -> StandingsOut:
    round_ = get_round(session, round_id)
    attempts = ranked(session, round_id)
    users = {u.id: u for u in session.exec(select(User).where(User.id.in_([a.user_id for a in attempts]))).all()} if attempts else {}

    rows = [
        StandingOut(rank=i + 1, name=display_name(users[a.user_id]), points=a.score, correct=a.correct, is_you=a.user_id == user.id)
        for i, a in enumerate(attempts)
    ]
    mine = next((r for r in rows if r.is_you), None)
    return StandingsOut(
        round=round_out(session, round_, attempt_of(session, round_id, user.id)),
        players=len(rows),
        entries=rows[:STANDINGS_LIMIT],
        you=mine,
    )
