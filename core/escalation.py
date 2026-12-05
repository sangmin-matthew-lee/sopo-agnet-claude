"""Hand a thread to a person: unmasked alert to staff + holding reply to the customer. No AI call.

Shared by the pipeline (Path B, fail-closed cases) and the agents' `escalate_to_human` tool.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from core import db, mail

CUSTOMER_INBOX = "CUSTOMER_INBOX"
SOP_EMPLOYEE_INBOX = "SOP_EMPLOYEE_INBOX"

HOLDING_REPLY = (
    "Thank you for reaching out. Your message has been forwarded to your account manager and you manager will follow up with you as soon as possible.\n\n"
    "SOPO"
)
# For senders with no orders (e.g. a prospect): they have no account manager yet.
NEW_CONTACT_REPLY = (
    "Thank you for reaching out to AxMatt Supply. Your message has been forwarded to our team, "
    "and someone will follow up with you as soon as possible.\n\n"
    "SOPO"
)

# Machines: never auto-reply to these (prevents reply loops with other auto-responders).
_AUTOMATED_LOCALPARTS = re.compile(
    r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounces?)([+._-].*)?$", re.IGNORECASE
)
_AUTOMATED_BODY = re.compile(
    r"\b(out of (the )?office|auto(matic)?[- ]?reply|delivery (status notification|has failed|failure)"
    r"|undeliverable|mail delivery failed)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Sender:
    """Local facts about who sent the email. Decided in Python, never by an AI model."""

    email: str
    internal: bool  # a company address: goes to a human, gets no extra privileges
    automated: bool  # auto-reply / bounce / no-reply: no holding reply, low priority
    has_orders: bool  # an existing customer (has an account manager)

    @classmethod
    def of(cls, email: str, clean_text: str, db_path: str | None = None) -> "Sender":
        local, _, domain = email.partition("@")
        return cls(
            email=email,
            internal=domain == db.COMPANY_DOMAIN,
            automated=bool(_AUTOMATED_LOCALPARTS.match(local) or _AUTOMATED_BODY.search(clean_text)),
            has_orders=db.customer_has_orders(email, db_path),
        )


def escalate(
    thread_id: str,
    sender: Sender,
    clean_text: str,
    reasons: list[str],
    *,
    other_inquiry: bool = False,
    title: str | None = None,
    recipient: str | None = None,
    db_path: str | None = None,
) -> tuple[list[str], str]:
    """Send the holding reply (human senders only) and the staff alert. Returns (inboxes, subject).

    `title` replaces the default "[ESCALATION] Customer needs a human" subject; `recipient` defaults to the
    shared SOP queue."""
    if sender.internal:
        subject = f"[INTERNAL] Message from {sender.email}"
    elif sender.automated:
        subject = f"[LOW PRIORITY] Automated message from {sender.email}"
    elif title:
        subject = f"{title}: {sender.email}"
    elif other_inquiry:
        subject = f"[ESCALATION] Other inquiry (not return/tech): {sender.email}"
    else:
        subject = f"[ESCALATION] Customer needs a human: {sender.email}"
    if not sender.has_orders and not sender.internal:
        subject += " (no previous orders)"
    sop_body = (
        f"Escalated thread {thread_id} from {sender.email}.\n"
        f"Reasons: {'; '.join(reasons)}\n\n--- Customer message (unmasked) ---\n{clean_text}"
    )
    inboxes = [SOP_EMPLOYEE_INBOX]
    # The holding reply goes first, so the staff copy of a live thread quotes it.
    if not (sender.internal or sender.automated):  # colleagues and machines get no holding reply
        reply = HOLDING_REPLY if sender.has_orders else NEW_CONTACT_REPLY
        mail.send(thread_id, CUSTOMER_INBOX, sender.email, "We've received your message", reply, db_path,
                  best_effort=True)
        inboxes.append(CUSTOMER_INBOX)
    mail.send(thread_id, SOP_EMPLOYEE_INBOX, recipient or db.SOP_OWNER_EMAIL, subject, sop_body, db_path,
              best_effort=True)
    return inboxes, subject
