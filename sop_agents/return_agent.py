"""Return agent + local de-masking tools.

The LLM only ever sees tokens (<ORDER_TOKEN_1>, <PART_TOKEN_1>, <LABEL_TOKEN_1>).
Real values live in SOPSharedContext.vault and are resolved only inside these local tools.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from agents import (
    Agent,
    ModelSettings,
    RunConfig,
    RunContextWrapper,
    Runner,
    SQLiteSession,
    function_tool,
)
from agents.models.interface import Model

from core import db, escalation, labels, mail
from core.jev_router import RETURN_DENIED_STATE, RETURN_ISSUED_STATE, PIILeakError
from core.masker import TOKEN_RE, add_to_vault, contains_raw_pii, tokens_of, unmask_text

RETURN_WINDOW_DAYS = 30
RETURN_AGENT_MODEL = os.environ.get("RETURN_AGENT_MODEL", "gpt-4o-mini")

CUSTOMER_INBOX = "CUSTOMER_INBOX"
SOP_EMPLOYEE_INBOX = "SOP_EMPLOYEE_INBOX"

# Thread statuses set by tools.
AWAITING_CUSTOMER_INFO = "AWAITING_CUSTOMER_INFO"
RETURN_LABEL_ISSUED = "RETURN_LABEL_ISSUED"
RETURN_DENIED = "RETURN_DENIED"
ESCALATED_TO_HUMAN = "ESCALATED_TO_HUMAN"
SPOOF_ESCALATED = (
    "ESCALATED_TO_HUMAN"  # spoofing is escalated to SOP like any human case
)


@dataclass
class SOPSharedContext:
    """Local-only state. Never serialized to the LLM."""

    thread_id: str
    customer_email: str
    vault: dict[str, str]
    db_path: str | None = None
    sop_owner_email: str = db.SOP_OWNER_EMAIL
    thread_status: str | None = None
    locked: bool = (
        False  # set after a security rejection; blocks further outbound customer mail
    )
    labels: dict[str, str] = field(default_factory=dict)  # order_id -> RMA label approved in this run (local)
    label_token_by_order: dict[str, str] = field(default_factory=dict)  # order_id -> its <LABEL_TOKEN_N>
    lines: list[dict[str, Any]] = field(default_factory=list)  # outcome of each checked line in this run
    requested_parts: set[str] = field(default_factory=set)  # PART tokens in this email: check each one
    parts_flagged: set[str] = field(default_factory=set)  # unchecked parts already pointed out once (not returned)
    verify_attempted: bool = False  # ownership/eligibility check has run in this turn
    customer_message: str = ""  # cleaned (unmasked) text of this email: escalations and the engineer's invite
    return_state: str | None = None  # DENIED | LABEL_ISSUED, saved to thread_vaults.return_state
    step_logs: list[dict[str, Any]] = field(default_factory=list)
    # Optional live-event sink (the UI stream). Receives each log entry as it happens.
    emit: Callable[[dict[str, Any]], None] | None = field(default=None, repr=False)

    def log(self, step: str, **data: Any) -> None:
        entry = {"step": step, **data}
        self.step_logs.append(entry)
        if self.emit:
            self.emit({"type": "agent_log", **entry})


# -----------helpers-----------


def _resolve(ctx: SOPSharedContext, token: str, kind: str) -> str | None:
    token = (token or "").strip()
    m = TOKEN_RE.fullmatch(token)
    if not m or m.group(1) != kind:
        return None
    return ctx.vault.get(token)


def _days_since(iso: str) -> float:
    delivered = datetime.fromisoformat(iso)
    if delivered.tzinfo is None:
        delivered = delivered.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - delivered).total_seconds() / 86400


def _send(
    ctx: SOPSharedContext,
    inbox: str,
    recipient: str,
    subject: str,
    body: str,
    attachments: tuple[mail.Attachment, ...] = (),
) -> int:
    return mail.send(
        ctx.thread_id, inbox, recipient, subject, body, ctx.db_path, attachments=attachments
    )


def label_tokens(ctx: SOPSharedContext) -> list[str]:
    """Tokens of the RMA labels approved in this run, in issue order."""
    return list(ctx.label_token_by_order.values())


def label_pdfs(ctx: SOPSharedContext) -> tuple[mail.Attachment, ...]:
    """One sample label per RMA approved in this run, listing every line returned under it (local only)."""
    return tuple(
        mail.Attachment(
            labels.filename(order_id),
            "application/pdf",
            labels.sample_return_label_pdf(
                label, order_id, db.rma_lines(label, ctx.db_path), ctx.customer_email, db.now_iso()[:10]
            ),
        )
        for order_id, label in ctx.labels.items()
    )


def _dispatch(
    ctx: SOPSharedContext, customer_subject: str, customer_body: str, sop_summary: str
) -> list[int]:
    """Token de-masking happens here, locally, right before the emails are written."""
    subject = unmask_text(customer_subject, ctx.vault)
    pdfs = label_pdfs(ctx)
    sent = [
        _send(
            ctx,
            CUSTOMER_INBOX,
            ctx.customer_email,
            subject,
            unmask_text(customer_body, ctx.vault),
            pdfs,  # the sample labels go to the customer only
        )
    ]
    if pdfs:
        ctx.log("label_attached", attachments=[a.filename for a in pdfs], local_only=True)
    if sop_summary.strip():
        sent.append(
            _send(
                ctx,
                SOP_EMPLOYEE_INBOX,
                ctx.sop_owner_email,
                f"[SOP] {subject}",
                unmask_text(sop_summary, ctx.vault),
            )
        )
    return sent


def outcome_note(ctx: SOPSharedContext) -> str | None:
    """Short PII-free note for the thread history, from every line checked in this run."""
    approved = sum(ln["outcome"] == "APPROVED" for ln in ctx.lines)
    reasons = "; ".join(r for ln in ctx.lines if ln["outcome"] == "INELIGIBLE" for r in ln["reasons"])
    if not reasons:
        return None
    if not approved:
        return reasons
    denied = sum(ln["outcome"] == "INELIGIBLE" for ln in ctx.lines)
    return f"{approved} line(s) approved, {denied} not eligible: {reasons}"


def _escalate_ineligible_lines(ctx: SOPSharedContext) -> list[int]:
    """Partial approval: labels went out for the eligible lines; the rest go to the account manager."""
    denied = [ln for ln in ctx.lines if ln["outcome"] == "INELIGIBLE"]
    if not denied or not ctx.labels:
        return []
    approved = ", ".join(f"{ln['order_id']} / {ln['part_number']}" for ln in ctx.lines if ln["outcome"] == "APPROVED")
    by_am: dict[str, list[dict[str, Any]]] = {}
    for ln in denied:  # each order's own account manager decides on its lines
        by_am.setdefault(ln["am_email"], []).append(ln)
    sent = []
    for am, lines in by_am.items():
        rows = "\n".join(
            f"- {ln['order_id']} / {ln['part_number']} × {ln['quantity']}: {'; '.join(ln['reasons'])}"
            for ln in lines
        )
        sent.append(_send(
            ctx,
            SOP_EMPLOYEE_INBOX,
            am,
            f"[ESCALATION] Return lines not eligible: {ctx.customer_email}",
            (
                f"{ctx.customer_email} asked to return several lines on thread {ctx.thread_id}.\n"
                f"Labels were issued for: {approved}.\n\n"
                f"These lines were NOT approved automatically and need your decision:\n{rows}"
            ),
        ))
    return sent


# -----------privacy guard before OpenAI-----------
"""Last line of defense. If real data is sent to OpenAI, raise. The pipeline treats any agent exception as fail-closed -> human escalation."""


def guard_agent_input(ctx: SOPSharedContext, text: str) -> str:
    """The masked customer email + framing. Must not contain raw order/part/label/link values."""
    if contains_raw_pii(text):
        ctx.log(
            "guard",
            rule="no_raw_data_to_openai",
            where="agent_input",
            blocked=["order/part/label/link value"],
            local_only=True,
        )
        raise PIILeakError("Refusing to send unmasked data to OpenAI (agent input).")
    return text


def guard_tool_result(ctx: SOPSharedContext, tool: str, text: str) -> str:
    """Tool results are written by our own code, so they must not carry any local identity either."""
    low = text.lower()
    blocked = []
    if contains_raw_pii(text):
        blocked.append("order/part/label/link value")
    if ctx.customer_email and ctx.customer_email.lower() in low:
        blocked.append("customer email")
    for person in db.list_staff(ctx.db_path):
        if person["email"].lower() in low or person["name"].lower() in low:
            blocked.append("staff identity")
            break
    if f"@{db.COMPANY_DOMAIN}" in low:
        blocked.append("company email address")
    if blocked:
        ctx.log(
            "guard",
            rule="no_raw_data_to_openai",
            where=f"tool_result:{tool}",
            blocked=blocked,
            local_only=True,
        )
        raise PIILeakError(
            f"Refusing to send unmasked data to OpenAI (result of {tool})."
        )
    return text


# -----------tools-----------


def _find_line(
    ctx: SOPSharedContext, order_id: str, part_number: str
) -> tuple[dict[str, Any] | None, str]:
    """The sender's order line. If the agent paired the part with the wrong order, try the other orders
    named in this thread (the vault doesn't record which part belongs to which order)."""
    order = db.find_order_for_customer(order_id, part_number, ctx.customer_email, ctx.db_path)
    if order is not None or db.find_order(order_id, part_number, ctx.db_path) is not None:
        return order, order_id
    for tok in tokens_of(ctx.vault, "ORDER"):
        other = ctx.vault[tok]
        if other == order_id:
            continue
        order = db.find_order_for_customer(other, part_number, ctx.customer_email, ctx.db_path)
        if order is not None:
            return order, other
    return None, order_id


def verify_order_and_create_label_impl(
    ctx: SOPSharedContext, order_token: str, part_token: str, quantity: int = 1
) -> str:
    ctx.log(
        "tool_call",
        tool="verify_order_and_create_label",
        args={
            "order_token": order_token,
            "part_token": part_token,
            "quantity": quantity,
        },
    )
    if ctx.locked or ctx.thread_status == ESCALATED_TO_HUMAN:  # a person owns the thread now: no new labels
        result = "SKIPPED: this thread is with a person; no label was created. Just stop."
        ctx.log("tool_result", tool="verify_order_and_create_label", result=result)
        return result
    ctx.verify_attempted = True

    order_id = _resolve(ctx, order_token, "ORDER")
    part_number = _resolve(ctx, part_token, "PART")
    if order_id is None or part_number is None:
        missing = [
            n for n, v in (("order", order_id), ("part", part_number)) if v is None
        ]
        result = (
            f"MISSING_INFO: unknown or missing {' and '.join(missing)} token. "
            "Ask the customer for it with send_return_emails(request_missing_info=true)."
        )
        ctx.lines.append({"part_token": part_token, "outcome": "MISSING_INFO"})
        ctx.log("tool_result", tool="verify_order_and_create_label", result=result)
        return result

    ctx.log(
        "local_unmask",
        order_token=order_token,
        order_id=order_id,
        part_token=part_token,
        part_number=part_number,
        local_only=True,
    )

    # Pillar 4 — 3-way anti-spoofing check.
    order, matched_order = _find_line(ctx, order_id, part_number)
    if order is None:
        existing = db.find_order(order_id, part_number, ctx.db_path)
        if existing is not None:
            return _reject_spoof(ctx, existing, order_token, part_token)
        result = (
            f"NOT_FOUND: no order matches {order_token} with part {part_token}. "
            "Ask the customer to double-check both values (request_missing_info=true)."
        )
        ctx.lines.append({"part_token": part_token, "outcome": "NOT_FOUND"})
        ctx.log("tool_result", tool="verify_order_and_create_label", result=result)
        return result
    if matched_order != order_id:
        order_token = add_to_vault(ctx.vault, "ORDER", matched_order)
        order_id = matched_order
        ctx.log("line_repaired", part_token=part_token, order_token=order_token, local_only=True)

    ctx.sop_owner_email = order["sop_owner_email"]
    line = {"order_id": order_id, "part_number": part_number, "part_token": part_token, "quantity": quantity,
            "am_email": order["sop_owner_email"]}

    # Pillar 5 — eligibility engine.
    reasons = []
    if order["status"] not in ("DELIVERED", "RETURN_INITIATED"):
        reasons.append(f"order status is {order['status']} (must be DELIVERED)")
    age = _days_since(order["delivered_at"])
    if age > RETURN_WINDOW_DAYS:
        reasons.append(
            f"delivered {int(age)} days ago, outside the {RETURN_WINDOW_DAYS}-day return window"
        )
    if quantity < 1 or quantity > order["purchased_qty"]:
        reasons.append(
            f"requested quantity {quantity} exceeds purchased quantity {order['purchased_qty']}"
        )
    if reasons:
        ctx.lines.append({**line, "outcome": "INELIGIBLE", "reasons": reasons})
        if not ctx.labels:  # nothing approved (yet) in this run
            ctx.thread_status = RETURN_DENIED
            if ctx.return_state != RETURN_ISSUED_STATE:  # a label from an earlier message stays issued
                ctx.return_state = RETURN_DENIED_STATE
        result = (
            f"INELIGIBLE: return for {part_token} on {order_token} denied: "
            + "; ".join(reasons)
            + ". Check any other lines the customer asked for, then reply once with send_return_emails: "
            "explain this politely and include a sop_summary. If other lines are approved, say their "
            "account manager will review this one. " + _tally(ctx)
        )
        ctx.log("eligibility", passed=False, reasons=reasons)
        ctx.log("tool_result", tool="verify_order_and_create_label", result=result)
        return result
    ctx.log(
        "eligibility", passed=True, days_since_delivery=round(age, 1), quantity=quantity
    )

    # Pillar 6B — DB idempotency. One RMA per order: a later line of the same order joins it.
    rma = db.order_rma(order_id, ctx.db_path)
    if order["status"] == "RETURN_INITIATED" and order["return_label"]:
        label, how = order["return_label"], "already existed and was reused"
    else:
        label = rma or f"UPS-RMA-{order_id}"
        how = "was added to the existing return for this order" if rma else "was created"
    db.set_return_label(order_id, part_number, label, ctx.db_path, quantity)  # a reuse records the new quantity
    label_token = add_to_vault(ctx.vault, "LABEL", label)
    ctx.labels[order_id] = label
    ctx.label_token_by_order[order_id] = label_token
    ctx.lines.append({**line, "outcome": "APPROVED"})
    ctx.thread_status = RETURN_LABEL_ISSUED
    ctx.return_state = RETURN_ISSUED_STATE
    ctx.log("label", label_token=label_token, label=label, how=how, local_only=True)

    result = (
        f"APPROVED: return label {label_token} {how} for part {part_token} on order {order_token}. "
        "Check any other lines the customer asked for, then call send_return_emails once with every "
        "label token in the customer reply. " + _tally(ctx)
    )
    ctx.log("tool_result", tool="verify_order_and_create_label", result=result)
    return result


SAMPLE_NOTICE = "A SAMPLE label PDF is attached for this demo. It is not valid for shipping."


def _with_sample_notice(body: str, tokens: list[str]) -> str:
    """Insert the notice right after the first paragraph naming a label (before any closing)."""
    paras = body.split("\n\n")
    i = next((n for n, p in enumerate(paras) if any(t in p for t in tokens)), len(paras) - 1)
    paras.insert(i + 1, SAMPLE_NOTICE)
    return "\n\n".join(paras)


def _tally(ctx: SOPSharedContext) -> str:
    """Every line checked so far in this run, so the reply names exactly the right parts (tokens only)."""
    approved = [f"{ln['part_token']} (label {ctx.label_token_by_order[ln['order_id']]})"
                for ln in ctx.lines if ln["outcome"] == "APPROVED"]
    denied = [ln["part_token"] for ln in ctx.lines if ln["outcome"] == "INELIGIBLE"]
    return (
        f"So far: approved {len(approved)} part(s): {', '.join(approved) or 'none'}; "
        f"not approved {len(denied)} part(s): {', '.join(denied) or 'none'}. "
        "Name only these approved parts with their label."
    )


def _reject_spoof(
    ctx: SOPSharedContext, order: dict[str, Any], order_token: str, part_token: str
) -> str:
    ctx.locked = True
    ctx.thread_status = SPOOF_ESCALATED
    ctx.log(
        "anti_spoofing",
        passed=False,
        sender=ctx.customer_email,
        owner=order["customer_email"],
        local_only=True,
    )
    _send(
        ctx,
        CUSTOMER_INBOX,
        ctx.customer_email,
        "Your return request is under review",
        (
            "Thank you for contacting us. We were unable to verify your request automatically, "
            "so it has been forwarded to our Sales Operations team for manual review."
        ),
    )
    _send(  # after the reply, so a live copy quotes it
        ctx,
        SOP_EMPLOYEE_INBOX,
        order["sop_owner_email"],
        f"[SECURITY] Possible spoofed return request on {order['order_id']}",
        (
            f"A return was requested for order {order['order_id']} / part {order['part_number']} "
            f"by {ctx.customer_email}, but this order belongs to {order['customer_email']}.\n\n"
            f"No label was created. Thread: {ctx.thread_id}. Please review manually."
        ),
    )
    result = (
        "REJECTED: the sender is not the owner of this order. The request was escalated to the "
        "SOP team and the customer was already notified. Do not send any further emails; just stop."
    )
    ctx.log("tool_result", tool="verify_order_and_create_label", result=result)
    return result


def send_return_emails_impl(
    ctx: SOPSharedContext,
    customer_subject: str,
    customer_body: str,
    sop_summary: str = "",
    request_missing_info: bool = False,
) -> str:
    ctx.log(
        "tool_call",
        tool="send_return_emails",
        args={
            "customer_subject": customer_subject,
            "customer_body": customer_body,
            "sop_summary": sop_summary,
            "request_missing_info": request_missing_info,
        },
    )

    if ctx.locked:
        result = "SKIPPED: this thread is locked after a security rejection; no emails were sent."
        ctx.log("tool_result", tool="send_return_emails", result=result)
        return result
    if ctx.thread_status == ESCALATED_TO_HUMAN:
        result = "SKIPPED: this thread was handed to a person; no emails were sent. Just stop."
        ctx.log("tool_result", tool="send_return_emails", result=result)
        return result

    # Never email a sender about an order before the 3-way ownership check has run.
    if (
        not ctx.verify_attempted
        and tokens_of(ctx.vault, "ORDER")
        and tokens_of(ctx.vault, "PART")
    ):
        result = (
            "BLOCKED: an order and a part token are both known, so call "
            "verify_order_and_create_label first. No emails were sent."
        )
        ctx.log("guard", rule="verify_before_send", local_only=True)
        ctx.log("tool_result", tool="send_return_emails", result=result)
        return result

    # Every part named in this email must be checked before we answer (bulk returns).
    checked = {ln.get("part_token") for ln in ctx.lines}
    # Asked once only: a part the customer merely mentioned ("the CD-5678 is fine") must not get a label.
    unchecked = sorted(ctx.requested_parts - checked - ctx.parts_flagged)
    if ctx.verify_attempted and unchecked and tokens_of(ctx.vault, "ORDER") and not request_missing_info:
        ctx.parts_flagged.update(unchecked)
        result = (
            f"BLOCKED: the email also mentions {', '.join(unchecked)}. If the customer wants to return it, call "
            "verify_order_and_create_label for it (with its order token) first. If they are NOT returning it, "
            "call send_return_emails again as it is. No emails were sent."
        )
        ctx.log("guard", rule="check_every_line", unchecked=unchecked, local_only=True)
        ctx.log("tool_result", tool="send_return_emails", result=result)
        return result

    # Deterministic backstop: an approved return email must always carry every label number.
    missing = [t for t in label_tokens(ctx) if t not in customer_body]
    if missing:
        customer_body = (
            customer_body.rstrip()
            + f"\n\nYour return label number{'s' if len(missing) > 1 else ''}: {', '.join(missing)}"
        )
        ctx.log(
            "label_appended",
            label_tokens=missing,
            note="LLM omitted label token(s); appended locally",
        )
    if label_tokens(ctx) and "sample" not in customer_body.lower():
        customer_body = _with_sample_notice(customer_body, label_tokens(ctx))
        ctx.log("sample_notice_added", note="LLM omitted the SAMPLE label notice; added locally", local_only=True)

    sent = _dispatch(ctx, customer_subject, customer_body, sop_summary)
    sent += _escalate_ineligible_lines(ctx)

    if request_missing_info:
        ctx.thread_status = AWAITING_CUSTOMER_INFO
    elif ctx.thread_status is None:
        ctx.thread_status = "REPLIED"
    ctx.log("dispatch", email_ids=sent, local_only=True)
    result = f"SENT: {len(sent)} email(s) dispatched."
    ctx.log("tool_result", tool="send_return_emails", result=result)
    return result


def escalate_to_human_impl(ctx: SOPSharedContext, reason: str) -> str:
    """Hand the thread to the customer's account manager: holding reply + unmasked alert."""
    ctx.log("tool_call", tool="escalate_to_human", args={"reason": reason})
    if ctx.locked or ctx.thread_status == ESCALATED_TO_HUMAN:
        result = "SKIPPED: this thread is already with a person; no emails were sent. Just stop."
        ctx.log("tool_result", tool="escalate_to_human", result=result)
        return result
    sender = escalation.Sender.of(ctx.customer_email, ctx.customer_message, ctx.db_path)
    inboxes, subject = escalation.escalate(
        ctx.thread_id,
        sender,
        ctx.customer_message,
        [f"agent handed off: {unmask_text(reason, ctx.vault)}"],
        recipient=db.thread_staff(ctx.thread_id, ctx.db_path)["AM"],
        db_path=ctx.db_path,
    )
    ctx.thread_status = ESCALATED_TO_HUMAN
    ctx.log("escalated", inboxes=inboxes, subject=subject, local_only=True)
    result = (
        "ESCALATED: the account manager was alerted and the customer got a holding reply. "
        "Do not send any other email; just stop."
    )
    ctx.log("tool_result", tool="escalate_to_human", result=result)
    return result


# -----------SDK tools-----------


@function_tool(
    failure_error_function=None
)  # tool errors abort the run -> human escalation
def verify_order_and_create_label(
    ctx: RunContextWrapper[SOPSharedContext],
    order_token: str,
    part_token: str,
    quantity: int,
) -> str:
    """Verify the order belongs to the sender, check return eligibility, and create (or reuse) a return label.

    Args:
        order_token: The order token exactly as it appears, e.g. <ORDER_TOKEN_1>.
        part_token: The part token exactly as it appears, e.g. <PART_TOKEN_1>.
        quantity: Number of units to return. Use 1 if the customer did not say.
    """
    return guard_tool_result(
        ctx.context,
        "verify_order_and_create_label",
        verify_order_and_create_label_impl(
            ctx.context, order_token, part_token, quantity
        ),
    )


@function_tool(failure_error_function=None)
def send_return_emails(
    ctx: RunContextWrapper[SOPSharedContext],
    customer_subject: str,
    customer_body: str,
    sop_summary: str,
    request_missing_info: bool,
) -> str:
    """Send the customer reply and an internal SOP summary. Use tokens like <ORDER_TOKEN_1>; they are filled in locally.

    Args:
        customer_subject: Subject line of the reply to the customer.
        customer_body: Full plain-text reply to the customer. Reference orders/parts/labels only by token.
        sop_summary: Short internal summary for the Sales Operations team. Use an empty string to skip.
        request_missing_info: True if this email asks the customer for a missing order or part number.
    """
    return guard_tool_result(
        ctx.context,
        "send_return_emails",
        send_return_emails_impl(
            ctx.context,
            customer_subject,
            customer_body,
            sop_summary,
            request_missing_info,
        ),
    )


@function_tool(failure_error_function=None)
def escalate_to_human(ctx: RunContextWrapper[SOPSharedContext], reason: str) -> str:
    """Hand this thread to the customer's account manager (a person). Sends the customer a holding reply.

    Use it when the customer asks to talk to a person, disputes a decision you cannot change, or asks for
    something your other tools cannot do. Do not send any other email after calling it.

    Args:
        reason: One short sentence for the account manager. Reference orders/parts only by token.
    """
    return guard_tool_result(
        ctx.context, "escalate_to_human", escalate_to_human_impl(ctx.context, reason)
    )


RETURN_AGENT_INSTRUCTIONS = """\
You are the Return Specialist for a B2B Sales Operations team.

Privacy: order numbers, part numbers and shipping labels are replaced by tokens such as
<ORDER_TOKEN_1>, <PART_TOKEN_1>, <LABEL_TOKEN_1>. Always copy tokens exactly. Never invent
real-looking order numbers, part numbers, or labels, and never ask the customer to explain tokens.

Procedure:
1. Look at the customer's message and the list of known tokens for this thread. If the customer asks
   for ANYTHING besides a return, even as a side request (talking to or a call from a person, pricing,
   contracts, billing, account changes, technical troubleshooting, a complaint about how they were
   treated), call escalate_to_human FIRST with a reason that names that request, and then stop: the
   account manager takes over the whole message, including the return. Do not verify or reply yourself.
2. If an <ORDER_TOKEN_N> or a <PART_TOKEN_N> is missing, call send_return_emails with
   request_missing_info=true, politely asking ONLY for what is missing, then stop.
3. If both are known, call verify_order_and_create_label once per part the customer wants to return
   (pair each part with its order; quantity=1 unless stated). A bulk return means one call per part.
4. Act on the results, then reply ONCE:
   - APPROVED: call send_return_emails with a short friendly reply. customer_body MUST contain every
     label token verbatim (e.g. "Your return label number is <LABEL_TOKEN_1>."; parts from the same
     order share one label) and tell the customer that a SAMPLE label PDF is attached for this demo and
     is not valid for shipping. Never call it a real or valid label. Include a one-line sop_summary.
   - Some APPROVED, some INELIGIBLE: one reply with the labels for the approved parts, a short reason for
     each part that wasn't approved, and that their account manager will review those.
   - INELIGIBLE: call send_return_emails explaining the reason politely (name the 30-day return
     window when that is the reason) and say the account manager can review exceptions; include a
     sop_summary.
   - NOT_FOUND or MISSING_INFO: call send_return_emails with request_missing_info=true.
   - REJECTED: do nothing else.
5. Call send_return_emails at most once. Finish with one short sentence describing what you did.
6. If the customer disputes a decision, call escalate_to_human instead of send_return_emails. Never
   promise that someone will contact the customer about a request unless you called escalate_to_human.
customer_body is the complete email: a greeting line, short full sentences, and the sign-off.
Start customer emails with "Hi," and no name. Names in the customer's email are usually our staff
(e.g. "Hi Sarah"); never greet the customer with them.
Sign customer emails as "Sales Operations Team".
"""


def build_return_agent(model: str | Model | None = None) -> Agent[SOPSharedContext]:
    return Agent[SOPSharedContext](
        name="Return Agent",
        instructions=RETURN_AGENT_INSTRUCTIONS,
        model=model or RETURN_AGENT_MODEL,
        tools=[verify_order_and_create_label, send_return_emails, escalate_to_human],
        # One tool call per model turn, so the ownership check always finishes before any email.
        model_settings=ModelSettings(parallel_tool_calls=False),
    )


def requested_parts(masked_text: str) -> set[str]:
    return {m.group(0) for m in TOKEN_RE.finditer(masked_text) if m.group(1) == "PART"}


def build_agent_input(masked_text: str, vault: dict[str, str]) -> str:
    """Masked message + token *names* (never values) known for this thread."""
    known = {k: tokens_of(vault, k) for k in ("ORDER", "PART", "LABEL")}
    lines = [
        f"Known {k} tokens in this thread: {', '.join(v) if v else 'none'}"
        for k, v in known.items()
    ]
    return (
        "New customer email (PII masked):\n" + masked_text + "\n\n" + "\n".join(lines)
    )


async def run_return_agent(
    ctx: SOPSharedContext,
    masked_text: str,
    model: str | Model | None = None,
    session_db_path: str | None = None,
) -> dict[str, Any]:
    ctx.requested_parts = requested_parts(masked_text)
    return await run_agent(
        build_return_agent(model),
        ctx,
        build_agent_input(masked_text, ctx.vault),
        session_db_path=session_db_path,
        max_turns=20,  # a bulk return checks each line, then replies once
    )


async def run_agent(
    agent: Agent[Any],
    ctx: SOPSharedContext,
    agent_input: str,
    session_db_path: str | None = None,
    max_turns: int = 8,
) -> dict[str, Any]:
    """Run any specialist with the thread's SQLiteSession, streaming model output to ctx.emit if set."""
    guard_agent_input(ctx, agent_input)
    session = SQLiteSession(
        session_id=ctx.thread_id, db_path=session_db_path or ctx.db_path or db.DB_PATH
    )
    ctx.log("agent_input", text=agent_input)
    kwargs: dict[str, Any] = dict(
        context=ctx,
        session=session,
        max_turns=max_turns,
        # Traces would include tool payloads; keep everything local.
        run_config=RunConfig(tracing_disabled=True),
    )
    if ctx.emit is None:
        result = await Runner.run(agent, agent_input, **kwargs)
    else:
        streamed = Runner.run_streamed(agent, agent_input, **kwargs)
        async for event in streamed.stream_events():
            _forward_model_event(ctx, event)
        result = streamed
    final = str(result.final_output)
    ctx.log("agent_final", text=final)
    return {"final_output": final}


def _forward_model_event(ctx: SOPSharedContext, event: Any) -> None:
    """Relay the model's own masked output to the UI as it is generated."""
    if ctx.emit is None or getattr(event, "type", None) != "raw_response_event":
        return
    data = event.data
    kind = getattr(data, "type", "")
    if (
        kind == "response.output_item.added"
        and getattr(data.item, "type", "") == "function_call"
    ):
        ctx.emit(
            {
                "type": "agent_delta",
                "kind": "tool_start",
                "item_id": data.item.id,
                "tool": data.item.name,
            }
        )
    elif kind == "response.function_call_arguments.delta":
        ctx.emit(
            {
                "type": "agent_delta",
                "kind": "tool_args",
                "item_id": data.item_id,
                "delta": data.delta,
            }
        )
    elif kind == "response.output_text.delta":
        ctx.emit(
            {
                "type": "agent_delta",
                "kind": "text",
                "item_id": data.item_id,
                "delta": data.delta,
            }
        )
