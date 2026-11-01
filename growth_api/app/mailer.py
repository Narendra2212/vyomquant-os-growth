import hashlib
import hmac
import os
import smtplib
from email.message import EmailMessage
from email.utils import make_msgid

SECRET = os.getenv("GROWTH_SECRET", "change-me").encode()
PUBLIC_URL = os.getenv("GROWTH_PUBLIC_URL", "http://localhost:8080").rstrip("/")


def unsub_token(email: str) -> str:
    return hmac.new(SECRET, email.lower().encode(), hashlib.sha256).hexdigest()[:32]


def unsub_url(email: str) -> str:
    return f"{PUBLIC_URL}/unsubscribe?e={email}&t={unsub_token(email)}"


def verify_unsub(email: str, token: str) -> bool:
    return hmac.compare_digest(unsub_token(email), token)


def send_email(to: str, subject: str, body: str, *, from_name="Narendra from VyomQuant") -> str:
    """Plain-text email via any SMTP provider (Zoho, Brevo, SES, Google Workspace)."""
    body = body.replace("{{unsubscribe_url}}", unsub_url(to))
    msg = EmailMessage()
    msg["From"] = f"{from_name} <{os.environ['SMTP_FROM']}>"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=os.environ["SMTP_FROM"].split("@")[-1])
    msg["List-Unsubscribe"] = f"<{unsub_url(to)}>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content(body)
    with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT", "587"))) as s:
        s.starttls()
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        s.send_message(msg)
    return msg["Message-ID"]
