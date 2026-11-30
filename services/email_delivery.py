"""SMTP delivery for Teacher Portal invitations (STARTTLS with certificate validation)."""
import ipaddress
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import quote, urlsplit

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


class EmailDeliveryNotConfigured(RuntimeError):
    pass


def _settings():
    host = os.environ.get("SCHOOL_INVITATION_SMTP_HOST", "").strip()
    port_text = os.environ.get("SCHOOL_INVITATION_SMTP_PORT", "587").strip()
    username = os.environ.get("SCHOOL_INVITATION_SMTP_USERNAME", "").strip()
    password = os.environ.get("SCHOOL_INVITATION_SMTP_PASSWORD", "")
    sender = os.environ.get("SCHOOL_INVITATION_SMTP_FROM", username).strip()
    base_url = os.environ.get("PUBLIC_BASE_URL", "").strip()
    if not host or any(ch in host for ch in "\r\n"):
        raise EmailDeliveryNotConfigured("invitation_email_not_configured")
    try:
        port = int(port_text)
    except (TypeError, ValueError):
        raise EmailDeliveryNotConfigured("invitation_email_not_configured") from None
    if not 1 <= port <= 65535 or not username or not password:
        raise EmailDeliveryNotConfigured("invitation_email_not_configured")
    if any(ch in username or ch in sender for ch in "\r\n") or not _EMAIL_RE.fullmatch(sender):
        raise EmailDeliveryNotConfigured("invitation_email_not_configured")
    try:
        parsed = urlsplit(base_url)
        parsed.port  # Force urllib to validate a supplied port.
    except ValueError:
        raise EmailDeliveryNotConfigured("invitation_email_not_configured") from None
    if (
        parsed.scheme.lower() != "https" or not parsed.netloc
        or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment
        or any(ch in base_url for ch in "\\r\\n")
    ):
        raise EmailDeliveryNotConfigured("invitation_email_not_configured")

    # Do not send activation links to reserved/example or local-only hosts.
    # These values commonly survive when operators copy .env.example into a
    # deployment without replacing its placeholder public URL.
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if (
        not hostname
        or hostname == "localhost"
        or hostname.endswith((".localhost", ".local", ".example", ".test", ".invalid"))
    ):
        raise EmailDeliveryNotConfigured("invitation_email_not_configured")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        try:
            ascii_hostname = hostname.encode("idna").decode("ascii")
        except UnicodeError:
            raise EmailDeliveryNotConfigured("invitation_email_not_configured") from None
        labels = ascii_hostname.split(".")
        if (
            len(labels) < 2
            or any(
                not label or len(label) > 63
                or label.startswith("-") or label.endswith("-")
                or re.fullmatch(r"[a-z0-9-]+", label) is None
                for label in labels
            )
        ):
            raise EmailDeliveryNotConfigured("invitation_email_not_configured")
    else:
        if not address.is_global:
            raise EmailDeliveryNotConfigured("invitation_email_not_configured")
    return {
        "host": host, "port": port, "username": username,
        "password": password, "sender": sender, "base_url": base_url.rstrip("/"),
    }


def is_configured():
    try:
        _settings()
        return True
    except EmailDeliveryNotConfigured:
        return False


def build_invitation_url(token):
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        raise ValueError("invalid_invitation_token")
    settings = _settings()
    # Fragments are not sent in HTTP requests, access logs, or Referer headers.
    return settings["base_url"] + "/school/accept-invitation#token=" + quote(token, safe="")


def send_teacher_invitation_email(email, invitation_url, expires_at):
    if not isinstance(email, str) or len(email) > 254 or not _EMAIL_RE.fullmatch(email):
        raise ValueError("invalid_email")
    settings = _settings()
    if not isinstance(invitation_url, str) or not invitation_url.startswith(
        settings["base_url"] + "/school/accept-invitation#token="
    ):
        raise ValueError("invalid_invitation_url")
    message = EmailMessage()
    message["Subject"] = "Set up your Teacher Portal account"
    message["From"] = settings["sender"]
    message["To"] = email
    message.set_content(
        "A school administrator invited you to activate a Teacher Portal account.\n\n"
        f"Open this one-time link to choose your password:\n{invitation_url}\n\n"
        f"The invitation expires at {expires_at} (UTC). If you did not expect this "
        "message, you can ignore it.\n"
    )
    # Require authenticated STARTTLS and certificate verification; never fall back to plaintext.
    with smtplib.SMTP(settings["host"], settings["port"], timeout=10) as server:
        server.ehlo()
        server.starttls(context=ssl.create_default_context())
        server.ehlo()
        server.login(settings["username"], settings["password"])
        refused = server.send_message(message)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
