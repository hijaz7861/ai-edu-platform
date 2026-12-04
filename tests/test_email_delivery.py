"""SMTP invitation transport security regressions; no live mail is sent."""
import smtplib
import ssl

import pytest

from services import email_delivery


def _configure(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://school.example.org")
    monkeypatch.setenv("SCHOOL_INVITATION_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("SCHOOL_INVITATION_SMTP_PORT", "587")
    monkeypatch.setenv("SCHOOL_INVITATION_SMTP_USERNAME", "mailer@example.org")
    monkeypatch.setenv("SCHOOL_INVITATION_SMTP_PASSWORD", "test-only-password")
    monkeypatch.setenv("SCHOOL_INVITATION_SMTP_FROM", "mailer@example.org")


class RecordingSMTP:
    def __init__(self, calls, *, refused=None, fail_starttls=False):
        self.calls = calls
        self.refused = refused
        self.fail_starttls = fail_starttls

    def __enter__(self):
        self.calls.append("enter")
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.calls.append("exit")
        return False

    def ehlo(self):
        self.calls.append("ehlo")

    def starttls(self, *, context):
        self.calls.append(("starttls", context))
        if self.fail_starttls:
            raise smtplib.SMTPNotSupportedError("STARTTLS unavailable")

    def login(self, username, password):
        self.calls.append(("login", username, password))

    def send_message(self, message):
        self.calls.append(("send_message", message))
        return self.refused or {}


def test_invitation_smtp_uses_verified_starttls_before_authentication(monkeypatch):
    _configure(monkeypatch)
    calls = []
    monkeypatch.setattr(
        email_delivery.smtplib,
        "SMTP",
        lambda host, port, timeout: (
            calls.append(("connect", host, port, timeout))
            or RecordingSMTP(calls)
        ),
    )
    token = "A" * 43
    url = email_delivery.build_invitation_url(token)

    email_delivery.send_teacher_invitation_email(
        "teacher@example.org", url, "2026-12-02T00:00:00Z"
    )

    names = [entry[0] if isinstance(entry, tuple) else entry for entry in calls]
    assert names == [
        "connect", "enter", "ehlo", "starttls", "ehlo",
        "login", "send_message", "exit",
    ]
    context = next(entry[1] for entry in calls if isinstance(entry, tuple) and entry[0] == "starttls")
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED
    message = next(entry[1] for entry in calls if isinstance(entry, tuple) and entry[0] == "send_message")
    assert message["To"] == "teacher@example.org"
    assert token in message.get_content()


def test_invitation_smtp_never_falls_back_to_plaintext_when_starttls_fails(monkeypatch):
    _configure(monkeypatch)
    calls = []
    monkeypatch.setattr(
        email_delivery.smtplib,
        "SMTP",
        lambda host, port, timeout: (
            calls.append(("connect", host, port, timeout))
            or RecordingSMTP(calls, fail_starttls=True)
        ),
    )

    with pytest.raises(smtplib.SMTPNotSupportedError, match="STARTTLS unavailable"):
        email_delivery.send_teacher_invitation_email(
            "teacher@example.org",
            email_delivery.build_invitation_url("B" * 43),
            "2026-12-02T00:00:00Z",
        )

    names = [entry[0] if isinstance(entry, tuple) else entry for entry in calls]
    assert "login" not in names
    assert "send_message" not in names
    assert names[-1] == "exit"


def test_invitation_smtp_rejects_partial_or_total_recipient_refusal(monkeypatch):
    _configure(monkeypatch)
    calls = []
    refusal = {"teacher@example.org": (550, b"mailbox rejected")}
    monkeypatch.setattr(
        email_delivery.smtplib,
        "SMTP",
        lambda host, port, timeout: (
            calls.append(("connect", host, port, timeout))
            or RecordingSMTP(calls, refused=refusal)
        ),
    )

    with pytest.raises(smtplib.SMTPRecipientsRefused):
        email_delivery.send_teacher_invitation_email(
            "teacher@example.org",
            email_delivery.build_invitation_url("C" * 43),
            "2026-12-02T00:00:00Z",
        )


def test_invitation_smtp_rejects_foreign_activation_url_before_connecting(monkeypatch):
    _configure(monkeypatch)

    def unexpected_connection(*args, **kwargs):
        raise AssertionError("SMTP must not be contacted for a foreign activation URL")

    monkeypatch.setattr(email_delivery.smtplib, "SMTP", unexpected_connection)
    with pytest.raises(ValueError, match="invalid_invitation_url"):
        email_delivery.send_teacher_invitation_email(
            "teacher@example.org",
            "https://attacker.example/school/accept-invitation#token=" + "D" * 43,
            "2026-12-02T00:00:00Z",
        )
