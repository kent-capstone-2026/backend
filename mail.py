"""Outgoing email. Any SMTP provider works (Resend, Postmark, SendGrid, SES, Mailgun all
offer SMTP). With no SMTP_HOST configured, messages are printed to the server log so the
app can be developed without an email account."""

import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol

from settings import settings


class MailError(Exception):
    """The message could not be handed to the mail server."""


class Mailer(Protocol):
    def send(self, *, to: str, subject: str, text: str) -> None: ...


class ConsoleMailer:
    """Development only: prints the message instead of sending it."""

    def send(self, *, to: str, subject: str, text: str) -> None:
        print(f"\n[mail] To: {to}\n[mail] Subject: {subject}\n{text}\n", flush=True)


class SmtpMailer:
    def send(self, *, to: str, subject: str, text: str) -> None:
        message = EmailMessage()
        message["From"] = settings.mail_from
        message["To"] = to
        message["Subject"] = subject
        message.set_content(text)
        context = ssl.create_default_context()
        try:
            if settings.smtp_port == 465:
                with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=10, context=context) as server:
                    self._deliver(server, message)
            else:
                with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as server:
                    server.ehlo()
                    if settings.smtp_starttls:
                        server.starttls(context=context)
                        server.ehlo()
                    self._deliver(server, message)
        except (smtplib.SMTPException, OSError) as e:
            # The user sees a generic "couldn't send"; the reason goes to the server log.
            print(f"[mail] send to {to} via {settings.smtp_host}:{settings.smtp_port} failed: {e}", flush=True)
            raise MailError(str(e)) from e

    @staticmethod
    def _deliver(server: smtplib.SMTP, message: EmailMessage) -> None:
        if settings.smtp_username:
            server.login(settings.smtp_username, settings.smtp_password)
        server.send_message(message)


def default_mailer() -> Mailer:
    return SmtpMailer() if settings.smtp_host else ConsoleMailer()


def delivery_kind() -> str:
    """"email" when messages really go out over SMTP, "log" when they are only printed."""
    return "email" if isinstance(mailer, SmtpMailer) else "log"


def describe() -> str:
    if isinstance(mailer, SmtpMailer):
        return f"SMTP {settings.smtp_host}:{settings.smtp_port} as {settings.smtp_username or '(no login)'}, from {settings.mail_from}"
    return "console only (SMTP_HOST is not set): sign-in codes are printed to this log, not emailed"


# Swapped out in tests. Code should call `mail.mailer.send(...)` so the swap takes effect.
mailer: Mailer = default_mailer()
