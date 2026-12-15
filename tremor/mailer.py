"""Send email over SMTP, or save it to a folder when no SMTP server is set.

Any email provider that offers SMTP works (Amazon SES, Resend, Brevo, Postmark...).
Set TREMOR_SMTP_HOST, TREMOR_SMTP_PORT, TREMOR_SMTP_USER, TREMOR_SMTP_PASSWORD and
TREMOR_MAIL_FROM. Without TREMOR_SMTP_HOST, messages are written to data/outbox/
as .eml files, which is handy for local testing: open one to click its link.
"""
from __future__ import annotations

import smtplib
import ssl
from datetime import datetime, timezone
from email.message import EmailMessage
from email.policy import SMTP as _SMTP_POLICY
from email.utils import make_msgid

from . import config


def build(to: str, subject: str, body: str, headers: dict | None = None) -> EmailMessage:
    # Allow long header lines so the unsubscribe URL stays a plain, readable header
    # (mail apps ignore it if it gets encoded).
    msg = EmailMessage(policy=_SMTP_POLICY.clone(max_line_length=998))
    msg["From"] = config.MAIL_FROM or f"{config.SITE_NAME} <noreply@localhost>"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid()
    for k, v in (headers or {}).items():
        msg[k] = v
    msg.set_content(body)
    return msg


def send(msg: EmailMessage) -> str:
    """Send one message. Returns 'smtp' or the path of the saved .eml file."""
    if config.SMTP_HOST:
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as s:
            s.starttls(context=ssl.create_default_context())
            if config.SMTP_USER:
                s.login(config.SMTP_USER, config.SMTP_PASSWORD)
            s.send_message(msg)
        return "smtp"
    config.OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    path = config.OUTBOX_DIR / f"{stamp}.eml"
    path.write_bytes(bytes(msg))
    return str(path)
