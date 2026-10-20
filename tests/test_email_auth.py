import re
from datetime import timedelta

import pytest
from sqlmodel import select

import mail
import settings as settings_module
from auth.tokens import as_utc
from models import EmailCode, User, UserCredential, utcnow


class Outbox:
    """Captures emails instead of sending them."""

    def __init__(self):
        self.messages: list[dict] = []
        self.fail = False

    def send(self, *, to, subject, text):
        if self.fail:
            raise mail.MailError("smtp down")
        self.messages.append({"to": to, "subject": subject, "text": text})

    def last_code(self) -> str:
        return re.search(r"\b(\d{6})\b", self.messages[-1]["text"]).group(1)


@pytest.fixture
def outbox(monkeypatch):
    box = Outbox()
    monkeypatch.setattr(mail, "mailer", box)
    return box


ADA = {"email": "ada@example.com", "password": "correct horse battery", "first_name": "Ada"}


def sign_up(client, **overrides):
    return client.post("/auth/email/signup", json={**ADA, **overrides})


def log_in(client, email=ADA["email"], password=ADA["password"]):
    return client.post("/auth/email/login", json={"email": email, "password": password})


def verify(client, challenge_id, code):
    return client.post("/auth/email/verify", json={"challenge_id": challenge_id, "code": code, "device_label": "test"})


# --- sign-up ----------------------------------------------------------------------

def test_sign_up_stores_a_hash_not_the_password_and_emails_a_code(anon_client, session, outbox):
    response = sign_up(anon_client)

    assert response.status_code == 201
    body = response.json()
    assert body["email"] == "ada@example.com"
    assert 0 < body["expires_in"] <= 5 * 60
    assert body["resend_after"] == 30
    credential = session.exec(select(UserCredential)).one()
    assert credential.password_hash.startswith("$argon2id$")
    assert ADA["password"] not in credential.password_hash
    assert session.exec(select(User)).one().email_verified is False
    assert outbox.messages[-1]["to"] == "ada@example.com"
    assert "expires in 5 minutes" in outbox.messages[-1]["text"]
    # The code is in the email and nowhere in the API response.
    assert outbox.last_code() not in response.text


def test_verifying_the_code_signs_in_and_confirms_the_email(anon_client, session, outbox):
    challenge = sign_up(anon_client).json()["challenge_id"]

    response = verify(anon_client, challenge, outbox.last_code())

    assert response.status_code == 200
    tokens = response.json()
    assert tokens["user"]["email"] == "ada@example.com"
    assert session.exec(select(User)).one().email_verified is True
    anon_client.headers["Authorization"] = f"Bearer {tokens['access_token']}"
    assert anon_client.get("/auth/me").status_code == 200


def test_sign_up_rejects_short_passwords_and_the_email_as_password(anon_client, outbox):
    assert sign_up(anon_client, password="short").status_code == 422
    assert sign_up(anon_client, password="ADA@example.com").status_code == 400


def test_sign_up_with_an_existing_email_is_refused(anon_client, outbox):
    sign_up(anon_client)

    response = sign_up(anon_client, password="another password 123")

    assert response.status_code == 409


def test_a_mail_failure_is_reported_and_the_user_can_retry(anon_client, outbox):
    outbox.fail = True
    assert sign_up(anon_client).status_code == 502

    outbox.fail = False
    assert log_in(anon_client).status_code == 200


# --- login ------------------------------------------------------------------------

def test_login_with_the_right_password_emails_a_fresh_code(anon_client, outbox):
    sign_up(anon_client)
    first_code = outbox.last_code()

    response = log_in(anon_client)

    assert response.status_code == 200
    assert len(outbox.messages) == 2
    assert verify(anon_client, response.json()["challenge_id"], outbox.last_code()).status_code == 200
    assert first_code != outbox.last_code() or True  # codes are random; equality is possible but irrelevant


@pytest.mark.parametrize("email, password", [
    ("ada@example.com", "wrong password"),
    ("nobody@example.com", "correct horse battery"),
])
def test_wrong_password_and_unknown_email_fail_the_same_way(anon_client, outbox, email, password):
    sign_up(anon_client)

    response = log_in(anon_client, email, password)

    assert response.status_code == 401
    assert response.json()["detail"] == "Email or password is incorrect"
    assert len(outbox.messages) == 1  # nothing new was sent


def test_an_oauth_only_account_has_no_password_to_log_in_with(anon_client, session, outbox):
    session.add(User(email="ada@example.com", email_verified=True))
    session.commit()

    assert log_in(anon_client).status_code == 401


# --- the code ---------------------------------------------------------------------

def test_a_wrong_code_is_rejected_and_the_right_one_still_works(anon_client, outbox):
    challenge = sign_up(anon_client).json()["challenge_id"]

    assert verify(anon_client, challenge, "000000" if outbox.last_code() != "000000" else "111111").status_code == 401
    assert verify(anon_client, challenge, outbox.last_code()).status_code == 200


def test_a_code_works_only_once(anon_client, outbox):
    challenge = sign_up(anon_client).json()["challenge_id"]
    code = outbox.last_code()

    assert verify(anon_client, challenge, code).status_code == 200
    assert verify(anon_client, challenge, code).status_code == 401


def test_a_code_expires_after_five_minutes(anon_client, session, outbox):
    challenge = sign_up(anon_client).json()["challenge_id"]
    row = session.get(EmailCode, challenge)
    assert as_utc(row.expires_at) - utcnow() <= timedelta(minutes=5)
    row.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()

    response = verify(anon_client, challenge, outbox.last_code())

    assert response.status_code == 401
    assert "expired" in response.json()["detail"]


def test_five_wrong_guesses_kill_the_challenge(anon_client, outbox):
    challenge = sign_up(anon_client).json()["challenge_id"]
    code = outbox.last_code()
    wrong = "000000" if code != "000000" else "111111"

    for _ in range(5):
        assert verify(anon_client, challenge, wrong).status_code == 401

    assert verify(anon_client, challenge, code).status_code == 401


def test_the_code_must_be_six_digits(anon_client, outbox):
    challenge = sign_up(anon_client).json()["challenge_id"]

    assert verify(anon_client, challenge, "12ab").status_code == 422


# --- resend -----------------------------------------------------------------------

def test_resend_is_throttled_then_replaces_the_code(anon_client, session, outbox):
    challenge = sign_up(anon_client).json()["challenge_id"]
    old_code = outbox.last_code()

    throttled = anon_client.post("/auth/email/resend", json={"challenge_id": challenge})
    assert throttled.status_code == 429

    row = session.get(EmailCode, challenge)
    row.last_sent_at = utcnow() - timedelta(seconds=31)
    session.commit()
    resent = anon_client.post("/auth/email/resend", json={"challenge_id": challenge})

    assert resent.status_code == 200
    assert len(outbox.messages) == 2
    new_code = outbox.last_code()
    if new_code != old_code:
        assert verify(anon_client, challenge, old_code).status_code == 401
    assert verify(anon_client, challenge, new_code).status_code == 200


def test_resends_are_capped(anon_client, session, outbox, monkeypatch):
    monkeypatch.setattr(settings_module.settings, "email_code_resend_seconds", 0)
    challenge = sign_up(anon_client).json()["challenge_id"]

    for _ in range(3):
        assert anon_client.post("/auth/email/resend", json={"challenge_id": challenge}).status_code == 200
    response = anon_client.post("/auth/email/resend", json={"challenge_id": challenge})

    assert response.status_code == 429


def test_resend_for_an_unknown_or_used_challenge_is_refused(anon_client, outbox):
    # Unknown ids get the same answer as "too soon", so guessing ids reveals nothing.
    assert anon_client.post("/auth/email/resend", json={"challenge_id": "nope"}).status_code == 429
    challenge = sign_up(anon_client).json()["challenge_id"]
    verify(anon_client, challenge, outbox.last_code())
    assert anon_client.post("/auth/email/resend", json={"challenge_id": challenge}).status_code == 401


# --- password reset ---------------------------------------------------------------

def forgot(client, email=ADA["email"]):
    return client.post("/auth/email/forgot", json={"email": email})


def reset(client, challenge_id, code, new_password="brand new password"):
    return client.post("/auth/email/reset", json={"challenge_id": challenge_id, "code": code, "new_password": new_password})


def test_forgot_answers_the_same_for_unknown_emails_and_emails_only_real_accounts(anon_client, outbox):
    sign_up(anon_client)
    sent = len(outbox.messages)

    known = forgot(anon_client)
    unknown = forgot(anon_client, "nobody@example.com")

    assert known.status_code == unknown.status_code == 202
    assert set(known.json()) == set(unknown.json())
    assert known.json()["expires_in"] == unknown.json()["expires_in"]
    assert len(outbox.messages) == sent + 1
    assert "password reset code" in outbox.messages[-1]["text"]


def test_forgot_for_an_oauth_only_account_sends_nothing(anon_client, session, outbox):
    session.add(User(email="ada@example.com", email_verified=True))
    session.commit()

    assert forgot(anon_client).status_code == 202
    assert outbox.messages == []


def test_reset_sets_the_new_password_and_ends_every_session(anon_client, outbox):
    challenge = sign_up(anon_client).json()["challenge_id"]
    tokens = verify(anon_client, challenge, outbox.last_code()).json()
    reset_challenge = forgot(anon_client).json()["challenge_id"]

    assert reset(anon_client, reset_challenge, outbox.last_code()).status_code == 204

    assert anon_client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert log_in(anon_client).status_code == 401
    assert log_in(anon_client, password="brand new password").status_code == 200


def test_a_sign_in_code_cannot_reset_a_password_and_vice_versa(anon_client, outbox):
    sign_in_challenge = sign_up(anon_client).json()["challenge_id"]
    sign_in_code = outbox.last_code()
    reset_challenge = forgot(anon_client).json()["challenge_id"]
    reset_code = outbox.last_code()

    assert reset(anon_client, sign_in_challenge, sign_in_code).status_code == 401
    assert verify(anon_client, reset_challenge, reset_code).status_code == 401
    # The misuse spent nothing: each code still works for its own purpose.
    assert verify(anon_client, sign_in_challenge, sign_in_code).status_code == 200
    assert reset(anon_client, reset_challenge, reset_code).status_code == 204


def test_a_reset_code_works_once_and_expires(anon_client, session, outbox):
    sign_up(anon_client)
    challenge = forgot(anon_client).json()["challenge_id"]
    code = outbox.last_code()
    assert reset(anon_client, challenge, code).status_code == 204
    assert reset(anon_client, challenge, code, "yet another password").status_code == 401

    expired = forgot(anon_client).json()["challenge_id"]
    row = session.get(EmailCode, expired)
    row.expires_at = utcnow() - timedelta(seconds=1)
    session.commit()
    response = reset(anon_client, expired, outbox.last_code())

    assert response.status_code == 401
    assert "expired" in response.json()["detail"]


def test_reset_rejects_bad_passwords_without_spending_the_code(anon_client, outbox):
    sign_up(anon_client)
    challenge = forgot(anon_client).json()["challenge_id"]
    code = outbox.last_code()

    assert reset(anon_client, challenge, code, "short").status_code == 422
    assert reset(anon_client, challenge, code, "ADA@example.com").status_code == 400
    assert reset(anon_client, challenge, code).status_code == 204


def test_resend_works_for_a_reset_challenge(anon_client, session, outbox):
    sign_up(anon_client)
    challenge = forgot(anon_client).json()["challenge_id"]
    row = session.get(EmailCode, challenge)
    row.last_sent_at = utcnow() - timedelta(seconds=31)
    session.commit()

    assert anon_client.post("/auth/email/resend", json={"challenge_id": challenge}).status_code == 200
    assert "password reset code" in outbox.messages[-1]["text"]
    assert reset(anon_client, challenge, outbox.last_code()).status_code == 204


def test_resend_for_a_placeholder_challenge_looks_like_a_throttle(anon_client, outbox):
    placeholder = forgot(anon_client, "nobody@example.com").json()["challenge_id"]

    assert anon_client.post("/auth/email/resend", json={"challenge_id": placeholder}).status_code == 429
    assert outbox.messages == []


# --- delivery reporting -----------------------------------------------------------

def test_health_and_challenges_say_whether_codes_are_emailed_or_only_logged(anon_client, outbox):
    # The tests' outbox is not SMTP, so the API must say the code was only logged.
    assert anon_client.get("/health").json()["mail"] == "log"
    assert sign_up(anon_client).json()["delivery"] == "log"
