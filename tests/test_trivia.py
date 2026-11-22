from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import main
import trivia
from auth import tokens
from models import User
from trivia_bank import QUESTIONS, TOPICS

START = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)  # a Friday


class Clock:
    def __init__(self):
        self.at = START

    def __call__(self):
        return self.at

    def tick(self, seconds):
        self.at += timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(trivia, "now", fake)
    return fake


def sign_in(session, email, first=None, last=None):
    user = User(email=email, email_verified=True, first_name=first, last_name=last)
    session.add(user)
    session.commit()
    session.refresh(user)
    client = TestClient(main.app)
    client.headers["Authorization"] = f"Bearer {tokens.create_access_token(user.id)}"
    return client


def answer_key(round_id, session):
    from models import TriviaRound

    round_ = session.get(TriviaRound, round_id)
    return [trivia.BY_ID[i]["answer"] for i in round_.question_ids]


def first_round(client):
    return client.get("/trivia").json()["rounds"][0]


def play_all(client, session, clock, *, right=True, seconds=1):
    round_ = first_round(client)
    for correct in answer_key(round_["id"], session):
        client.post(f"/trivia/rounds/{round_['id']}/play")
        clock.tick(seconds)
        choice = correct if right else (correct + 1) % 4
        result = client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": choice}).json()
    return round_, result


# --- The question bank -------------------------------------------------------------------


def test_every_question_is_well_formed():
    ids = [q["id"] for q in QUESTIONS]
    assert len(ids) == len(set(ids))
    for q in QUESTIONS:
        assert q["topic"] in TOPICS
        assert len(q["options"]) == 4 and len(set(q["options"])) == 4
        assert 0 <= q["answer"] < 4


def test_every_topic_can_fill_a_round():
    for topic in TOPICS:
        assert sum(q["topic"] == topic for q in QUESTIONS) >= trivia.QUESTIONS_PER_ROUND


# --- The games page ------------------------------------------------------------------------


def test_today_has_three_open_rounds(client):
    home = client.get("/trivia").json()

    assert home["today"] == "2026-11-20"
    assert len(home["rounds"]) == trivia.ROUNDS_PER_DAY
    assert len({r["topic"] for r in home["rounds"]}) == trivia.ROUNDS_PER_DAY
    for r in home["rounds"]:
        assert r["status"] == "open"
        assert r["question_count"] == trivia.QUESTIONS_PER_ROUND
        assert r["closes_in_seconds"] == 12 * 3600


def test_everyone_gets_the_same_rounds(client, session):
    other = sign_in(session, "b@example.com")
    assert client.get("/trivia").json()["rounds"] == other.get("/trivia").json()["rounds"]


def test_tomorrow_brings_new_rounds(client, clock):
    first = client.get("/trivia").json()["rounds"]
    clock.tick(24 * 3600)
    second = client.get("/trivia").json()["rounds"]

    assert {r["id"] for r in first}.isdisjoint({r["id"] for r in second})
    assert [r["topic"] for r in first] != [r["topic"] for r in second]


# --- Playing --------------------------------------------------------------------------------


def test_playing_hands_out_questions_without_the_answers(client):
    round_ = first_round(client)
    play = client.post(f"/trivia/rounds/{round_['id']}/play").json()

    assert play["question"]["index"] == 0
    assert len(play["question"]["options"]) == 4
    assert play["question"]["seconds"] == 15
    assert "answer" not in play["question"]
    assert play["round"]["status"] == "in_progress"


def test_a_fast_right_answer_scores_more_than_a_slow_one(client, session, clock):
    round_ = first_round(client)
    client.post(f"/trivia/rounds/{round_['id']}/play")
    key = answer_key(round_["id"], session)

    clock.tick(2)
    fast = client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": key[0]}).json()
    client.post(f"/trivia/rounds/{round_['id']}/play")
    clock.tick(12)
    slow = client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": key[1]}).json()

    assert fast["correct"] and fast["points"] == 40 + 4 * 13
    assert slow["correct"] and slow["points"] == 40 + 4 * 3
    assert slow["play"]["score"] == fast["points"] + slow["points"]
    assert slow["play"]["answered"] == 2


def test_a_wrong_answer_scores_nothing_and_reveals_the_right_one(client, session, clock):
    round_ = first_round(client)
    client.post(f"/trivia/rounds/{round_['id']}/play")
    right = answer_key(round_["id"], session)[0]

    result = client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": (right + 1) % 4}).json()

    assert not result["correct"]
    assert result["points"] == 0
    assert result["correct_index"] == right


def test_running_out_of_time_scores_nothing(client, session, clock):
    round_ = first_round(client)
    client.post(f"/trivia/rounds/{round_['id']}/play")
    right = answer_key(round_["id"], session)[0]

    result = client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": None}).json()
    assert result["timed_out"] and result["points"] == 0

    # A right answer sent after the clock (plus grace) also counts as too late.
    client.post(f"/trivia/rounds/{round_['id']}/play")
    clock.tick(trivia.SECONDS_PER_QUESTION + trivia.GRACE_SECONDS + 1)
    right = answer_key(round_["id"], session)[1]
    late = client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": right}).json()
    assert late["timed_out"] and not late["correct"] and late["points"] == 0


# Leaving and coming back must not reset the clock, or anyone could look answers up. The
# app shows the seconds it is sent, so it has to be sent what is really left.
def test_resuming_shows_only_the_time_left(client, session, clock):
    round_ = first_round(client)
    url = f"/trivia/rounds/{round_['id']}"
    client.post(f"{url}/play")
    clock.tick(10)

    again = client.post(f"{url}/play").json()
    assert again["question"]["index"] == 0
    assert again["question"]["seconds"] == trivia.SECONDS_PER_QUESTION - 10

    # An answer two seconds later scores the three seconds the screen still showed.
    clock.tick(2)
    right = answer_key(round_["id"], session)[0]
    assert client.post(f"{url}/answer", json={"choice": right}).json()["points"] == 40 + 4 * 3


# Coming back after the time ran out shows the same question with no time left, so the app
# sends it unanswered and shows it as timed out. The player isn't dropped into the next
# question: its clock only starts when they ask for it.
def test_coming_back_too_late_shows_the_question_timed_out_then_waits(client, session, clock):
    round_ = first_round(client)
    url = f"/trivia/rounds/{round_['id']}"
    key = answer_key(round_["id"], session)
    client.post(f"{url}/play")
    clock.tick(60)

    resumed = client.post(f"{url}/play").json()
    assert resumed["question"]["index"] == 0 and resumed["question"]["seconds"] == 0
    assert resumed["answered"] == 0

    missed = client.post(f"{url}/answer", json={"choice": None}).json()
    assert missed["timed_out"] and not missed["correct"] and missed["points"] == 0
    assert missed["correct_index"] == key[0]
    assert missed["play"]["question"] is None

    # The "time's up" result can stay on screen as long as the player likes.
    clock.tick(120)
    shown = client.post(f"{url}/play").json()
    assert shown["question"]["index"] == 1
    assert shown["question"]["seconds"] == trivia.SECONDS_PER_QUESTION
    clock.tick(1)
    second = client.post(f"{url}/answer", json={"choice": key[1]}).json()
    assert second["correct"] and second["points"] == 40 + 4 * 14


def test_finishing_a_round(client, session, clock):
    round_, last = play_all(client, session, clock)

    assert last["play"]["question"] is None
    assert last["play"]["correct"] == trivia.QUESTIONS_PER_ROUND
    assert last["play"]["round"]["status"] == "done"
    assert last["play"]["round"]["rank"] == 1
    assert last["play"]["round"]["players"] == 1
    assert last["play"]["score"] == trivia.QUESTIONS_PER_ROUND * (40 + 4 * 14)

    # The round can be reopened to see the result, but not played again.
    assert client.post(f"/trivia/rounds/{round_['id']}/play").json()["question"] is None
    assert client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": 0}).status_code == 409


def test_answering_before_starting_is_refused(client):
    round_ = first_round(client)
    assert client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": 0}).status_code == 409


def test_an_option_must_exist(client):
    round_ = first_round(client)
    client.post(f"/trivia/rounds/{round_['id']}/play")
    assert client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": 4}).status_code == 422
    assert client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": -1}).status_code == 422


def test_yesterdays_round_is_closed(client, clock):
    round_ = first_round(client)
    clock.tick(24 * 3600)

    assert client.post(f"/trivia/rounds/{round_['id']}/play").status_code == 409


def test_a_round_left_unfinished_closes_at_midnight(client, clock):
    round_ = first_round(client)
    client.post(f"/trivia/rounds/{round_['id']}/play")
    clock.tick(24 * 3600)

    assert client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": 0}).status_code == 409


def test_an_unknown_round_is_not_found(client):
    assert client.post("/trivia/rounds/999/play").status_code == 404
    assert client.get("/trivia/rounds/999/standings").status_code == 404


# --- Standings --------------------------------------------------------------------------------


def test_standings_rank_by_score(client, session, clock):
    round_, _ = play_all(client, session, clock, seconds=1)
    slow = sign_in(session, "slow@example.com", "Maya", "Okafor")
    play_all(slow, session, clock, seconds=10)
    wrong = sign_in(session, "wrong@example.com")
    play_all(wrong, session, clock, right=False)

    table = client.get(f"/trivia/rounds/{round_['id']}/standings").json()

    assert table["players"] == 3
    assert [e["rank"] for e in table["entries"]] == [1, 2, 3]
    assert table["entries"][0]["is_you"] and table["entries"][0]["name"] == "Ada R."
    assert table["entries"][1]["name"] == "Maya O."
    assert table["entries"][2]["points"] == 0
    assert table["you"]["rank"] == 1


# Other players see the leaderboard, so it must never show an email address.
def test_standings_never_show_email_addresses(client, session, clock):
    round_, _ = play_all(client, session, clock)
    anonymous = sign_in(session, "secret.person@example.com")
    play_all(anonymous, session, clock)

    names = [e["name"] for e in client.get(f"/trivia/rounds/{round_['id']}/standings").json()["entries"]]
    assert "A reader" in names
    assert not any("@" in n or "secret" in n for n in names)


def test_unfinished_players_are_not_ranked(client, session, clock):
    round_ = first_round(client)
    other = sign_in(session, "b@example.com")
    other.post(f"/trivia/rounds/{round_['id']}/play")

    table = client.get(f"/trivia/rounds/{round_['id']}/standings").json()
    assert table["players"] == 0 and table["you"] is None


# --- Streaks ------------------------------------------------------------------------------------


def test_playing_each_day_builds_a_streak(client, session, clock):
    for _ in range(3):
        play_all(client, session, clock)
        clock.tick(24 * 3600)

    # The next morning, before playing, the streak still stands.
    home = client.get("/trivia").json()
    assert home["streak"] == 3 and home["best_streak"] == 3


def test_a_missed_day_breaks_the_streak_but_keeps_the_best(client, session, clock):
    for _ in range(2):
        play_all(client, session, clock)
        clock.tick(24 * 3600)
    clock.tick(24 * 3600)  # skipped a day

    home = client.get("/trivia").json()
    assert home["streak"] == 0 and home["best_streak"] == 2


def test_the_week_strip_marks_days_played(client, session, clock):
    play_all(client, session, clock)
    week = client.get("/trivia").json()["week"]

    assert [d["day"] for d in week][0] == "2026-11-16"  # Monday
    assert [d["played"] for d in week] == [False, False, False, False, True, False, False]


def test_streaks_counting():
    d = date(2026, 11, 20)
    days = {d - timedelta(days=i) for i in (0, 1, 2, 5, 6)}
    assert trivia.streaks(days, d) == (3, 3)
    assert trivia.streaks(set(), d) == (0, 0)
    assert trivia.streaks({d - timedelta(days=1)}, d) == (1, 1)


def test_trivia_needs_a_signed_in_user(anon_client):
    assert anon_client.get("/trivia").status_code == 401


# Reading the result of one answer must not eat into the next question's time.
def test_the_next_clock_starts_when_the_next_question_is_shown(client, session, clock):
    round_ = first_round(client)
    client.post(f"/trivia/rounds/{round_['id']}/play")
    key = answer_key(round_["id"], session)
    result = client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": key[0]}).json()

    # The next question isn't revealed with the result, so it can't be read for free...
    assert result["play"]["question"] is None
    clock.tick(60)
    # ...and answering it without showing it first is refused.
    assert client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": key[1]}).status_code == 409

    shown = client.post(f"/trivia/rounds/{round_['id']}/play").json()
    assert shown["question"]["index"] == 1
    clock.tick(1)
    assert client.post(f"/trivia/rounds/{round_['id']}/answer", json={"choice": key[1]}).json()["points"] == 40 + 4 * 14
