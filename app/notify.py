"""Email alerts for breaking changes that affect a declared consumer."""

import asyncio
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

from app.diff.engine import Change


@dataclass(frozen=True)
class Email:
    to: list[str]
    cc: list[str]
    subject: str
    body: str


class EmailSender(Protocol):
    async def send(self, email: Email) -> None: ...


class SmtpEmailSender:
    def __init__(
        self, host: str, port: int, sender: str, username: str | None, password: str | None, starttls: bool
    ) -> None:
        self.host, self.port, self.sender = host, port, sender
        self.username, self.password, self.starttls = username, password, starttls

    def _send_sync(self, email: Email) -> None:
        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = ", ".join(email.to)
        if email.cc:
            msg["Cc"] = ", ".join(email.cc)
        msg["Subject"] = email.subject
        msg.set_content(email.body)
        with smtplib.SMTP(self.host, self.port, timeout=15) as smtp:
            if self.starttls:
                smtp.starttls()
            if self.username and self.password:
                smtp.login(self.username, self.password)
            smtp.send_message(msg)

    async def send(self, email: Email) -> None:
        await asyncio.to_thread(self._send_sync, email)


def breaking_change_email(
    *,
    producer: str,
    version: str,
    git_sha: str | None,
    consumer: str,
    changes: list[Change],
    to: list[str],
    cc: list[str],
) -> Email:
    sha = f" (git {git_sha[:12]})" if git_sha else ""
    lines = [
        f"{producer} registered contract version {version}{sha} with breaking changes to endpoints "
        f"that {consumer} declares it calls (consumers.yaml):",
        "",
    ]
    for c in changes:
        lines.append(f"  - [{c.severity.upper()}] {c.endpoint}: {c.message} ({c.location})")
    lines += [
        "",
        f"What to do: check {consumer} against the new contract before {producer} deploys, "
        f"or ask the {producer} owners to keep the old behaviour until {consumer} is updated.",
        "",
        "Sent by ContractGuard AI.",
    ]
    subject = f"[ContractGuard] Breaking change in {producer} {version} affects {consumer}"
    return Email(to=to, cc=cc, subject=subject, body="\n".join(lines))
