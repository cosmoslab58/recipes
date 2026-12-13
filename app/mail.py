"""Outgoing mail through the house relay (no credentials; it signs as service@cosmoslab.dev)."""
import logging
import smtplib
from email.message import EmailMessage

log = logging.getLogger("recipes.mail")
OUTBOX: list[EmailMessage] = []   # used when MAIL_HOST is empty (tests, local dev)


def send(host: str, port: int, sender: str, to: str, subject: str, body: str) -> None:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = sender, to, subject
    m.set_content(body)
    if not host:
        OUTBOX.append(m)
        return
    try:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.send_message(m)
    except Exception:
        log.exception("mail to %s failed", to.split("@")[-1])
