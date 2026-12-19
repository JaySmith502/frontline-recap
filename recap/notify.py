"""Delivery (log or SMTP) and the immediate alert (spec section 9).

`DELIVERY_MODE=log` records that a message would go out, with counts only: an email body
carries names, and names never go to logs. `smtp` sends it.

An alert is idempotent per call through its queue key, `alert:{call_id}`, which the webhook
(`incident_reported`) and extraction (an alerting event) share. Delivery is at-least-once:
a crash after sending and before the job completes sends it again.
"""

import smtplib
from collections.abc import Sequence
from datetime import datetime
from email.message import EmailMessage
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select

from recap import log, queue
from recap.db import tenant_scope
from recap.models import Call, Capture, Person, Tenant
from recap.profile import EventType, Profile
from recap.settings import get_settings


def deliver(recipients: Sequence[str], subject: str, body: str) -> None:
    s = get_settings()
    if not recipients:
        log.warning("notify.no_recipients")
        return
    if s.delivery_mode == "log":
        log.info("notify.logged", recipients=len(recipients), chars=len(body))
        return
    msg = EmailMessage()
    msg["From"] = s.smtp_from
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
        smtp.starttls()
        if s.smtp_user:
            smtp.login(s.smtp_user, s.smtp_password.get_secret_value())
        smtp.send_message(msg)
    log.info("notify.sent", recipients=len(recipients))


def send(tid: UUID, subject: str, body: str, to: Sequence[str] = ()) -> int:
    """`recap notify send`: deliver a skill's output. Defaults to the tenant's digest
    recipients. Returns how many recipients it went to."""
    if not to:
        with tenant_scope(tid, read_only=True) as db:
            to = db.scalars(select(Tenant.digest_recipients)).one()
    deliver(to, subject, body)
    return len(to)


def alert_email(
    business: str, caller: str, when: datetime | None, lines: Sequence[str], call_ref: str
) -> tuple[str, str]:
    """Pure: the alert's subject and body."""
    at = f"{when:%A %B} {when.day}, {when:%I:%M %p}".replace(" 0", " ") if when else "time unknown"
    body = "\n".join(
        [
            f"{caller} reported a safety incident on a call to {business}.",
            f"Call time: {at}",
            "",
            *(f"- {line}" for line in lines),
            "",
            f"Call ID: {call_ref}",
        ]
    )
    return f"Safety alert: {caller}", body


def run_alert(tid: UUID, task: queue.Alert) -> None:
    """Uses the current capture's alerting events when extraction has run, else Retell's
    call summary (the webhook's alert usually runs first: alerts sort ahead of extraction)."""
    with tenant_scope(tid, read_only=True) as db:
        tenant = db.execute(
            select(Tenant.name, Tenant.timezone, Tenant.alert_recipients, Tenant.profile)
        ).one()
        call = db.execute(
            select(
                Call.retell_call_id, Call.started_at, Call.person_id, Call.retell_analysis
            ).where(Call.id == task.call_id)
        ).one()
        caller = (
            db.scalar(select(Person.name).where(Person.id == call.person_id))
            if call.person_id
            else None
        )
        rec = db.scalar(
            select(Capture.record).where(Capture.call_id == task.call_id, Capture.is_current)
        )
    profile = Profile.model_validate(tenant.profile)
    lines = [
        e["text"]
        for e in (rec or {}).get("events", [])
        if profile.is_alerting(EventType(e["type"]), e.get("subtype"))
    ]
    if not lines and (summary := (call.retell_analysis or {}).get("call_summary")):
        lines = [summary]
    when = call.started_at.astimezone(ZoneInfo(tenant.timezone)) if call.started_at else None
    subject, body = alert_email(
        tenant.name, caller or "An unknown caller", when, lines, call.retell_call_id
    )
    deliver(tenant.alert_recipients, subject, body)
    log.info("alert.done", call_id=task.call_id, lines=len(lines))
