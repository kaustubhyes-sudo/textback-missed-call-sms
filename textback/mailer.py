"""Outgoing email (standard library only): lead copies, provider alerts, reports.

Why email at all: an iPhone can hide a text from an unknown number, so every lead is also emailed.
"""

from __future__ import annotations

import smtplib
import socket
import ssl
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from email.message import EmailMessage
from logging import WARNING

from .logging_setup import event

LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
Attachment = tuple[str, bytes, str]  # (file name, data, mime type like "text/csv")


@dataclass(frozen=True)
class SmtpConfig:
    host: str = ""
    port: int = 587
    security: str = "starttls"  # starttls | ssl | none (none only for localhost)
    username: str = ""
    password: str = field(default="", repr=False)
    from_addr: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.host and self.from_addr and self.port)


def friendly_error(exc: Exception) -> str:
    """Plain-language reason, because the person reading this is not a sysadmin."""
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return (
            "the email server refused the username or password (Gmail and Outlook need an "
            "app password, not your normal password)"
        )
    if isinstance(exc, socket.gaierror):
        return "the email server name was not found; check the spelling of the server"
    if isinstance(exc, ConnectionRefusedError | TimeoutError | socket.timeout):
        return "could not connect to the email server; check the server name, port and security"
    if isinstance(exc, ssl.SSLError):
        return "secure connection failed; try the other security option (SSL vs STARTTLS)"
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "the email server refused the recipient address"
    return f"{type(exc).__name__}: {str(exc)[:120]}"


class Mailer:
    def __init__(self, config: SmtpConfig, timeout: float = 12.0) -> None:
        self.config = config
        self.timeout = timeout

    def _connect(self) -> smtplib.SMTP:
        cfg = self.config
        context = ssl.create_default_context()
        if cfg.security == "ssl":
            return smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=self.timeout, context=context)
        client = smtplib.SMTP(cfg.host, cfg.port, timeout=self.timeout)
        if cfg.security == "starttls":
            client.starttls(context=context)
        elif cfg.host not in LOOPBACK:
            client.close()
            raise ValueError("unencrypted email is only allowed to localhost")
        return client

    def send(
        self,
        to: str | Iterable[str],
        subject: str,
        body: str,
        attachments: Iterable[Attachment] = (),
        bcc: str | Iterable[str] = (),
    ) -> tuple[bool, str]:
        """Send one email. Returns (ok, plain-language detail); never raises."""
        cfg = self.config
        if not cfg.configured:
            return False, "email sending is not set up yet"
        recipients = [to] if isinstance(to, str) else list(to)
        bcc_list = [bcc] if isinstance(bcc, str) else list(bcc)
        bcc_clean = [addr.strip() for addr in bcc_list if addr and addr.strip()]
        msg = EmailMessage()
        msg["From"] = cfg.from_addr
        msg["To"] = ", ".join(recipients)
        if bcc_clean:
            msg["Bcc"] = ", ".join(bcc_clean)
        msg["Subject"] = subject.replace("\n", " ")[:200]
        msg.set_content(body)
        for name, data, mime in attachments:
            main, _, sub = mime.partition("/")
            msg.add_attachment(data, maintype=main, subtype=sub or "octet-stream", filename=name)
        try:
            with self._connect() as client:
                if cfg.username:
                    client.login(cfg.username, cfg.password)
                client.send_message(msg)
        except (OSError, smtplib.SMTPException, ValueError) as exc:
            detail = friendly_error(exc)
            event(WARNING, "email_failed", reason=detail)
            return False, detail
        return True, f"sent to {', '.join(recipients)}"

    def send_async(
        self,
        to: str,
        subject: str,
        body: str,
        bcc: str | Iterable[str] = (),
    ) -> None:
        """Fire and forget, so a slow mail server never delays a webhook reply."""
        threading.Thread(target=self.send, args=(to, subject, body, (), bcc), daemon=True).start()
