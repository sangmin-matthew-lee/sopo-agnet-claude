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
    label_token: str | None = None  # token of the label issued/reused in this run
    label_pdf: mail.Attachment | None = None  # the sample label sent with the approval email (local only)
    verify_attempted: bool = False  # ownership/eligibility check has run in this turn
    customer_message: str = ""  # cleaned (unmasked) text of this email: escalations and the engineer's invite
    return_state: str | None = None  # DENIED | LABEL_ISSUED, saved to thread_vaults.return_state
    return_note: str | None = None  # short PII-free note for the thread history (e.g. why it was denied)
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


def _dispatch(
    ctx: SOPSharedContext, customer_subject: str, customer_body: str, sop_summary: str
) -> list[int]:
    """Token de-masking happens here, locally, right before the emails are written."""
    subject = unmask_text(customer_subject, ctx.vault)
    sent = [
        _send(
            ctx,
            CUSTOMER_INBOX,
            ctx.customer_email,
            subject,
            unmask_text(customer_body, ctx.vault),
            (ctx.label_pdf,) if ctx.label_pdf else (),  # the sample label goes to the customer only
        )
    ]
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
    order = db.find_order_for_customer(
        order_id, part_number, ctx.customer_email, ctx.db_path
    )
    if order is None:
        existing = db.find_order(order_id, part_number, ctx.db_path)
        if existing is not None:
            return _reject_spoof(ctx, existing, order_token, part_token)
        result = (
            f"NOT_FOUND: no order matches {order_token} with part {part_token}. "
            "Ask the customer to double-check both values (request_missing_info=true)."
        )
        ctx.log("tool_result", tool="verify_order_and_create_label", result=result)
        return result

    ctx.sop_owner_email = order["sop_owner_email"]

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
        ctx.thread_status = RETURN_DENIED
        ctx.return_state = RETURN_DENIED_STATE
        ctx.return_note = "; ".join(reasons)
        result = (
            f"INELIGIBLE: return for {part_token} on {order_token} denied: "
            + "; ".join(reasons)
            + ". Politely explain this to the customer and notify SOP via send_return_emails."
        )
        ctx.log("eligibility", passed=False, reasons=reasons)
        ctx.log("tool_result", tool="verify_order_and_create_label", result=result)
        return result
    ctx.log(
        "eligibility", passed=True, days_since_delivery=round(age, 1), quantity=quantity
    )

    # Pillar 6B — DB idempotency.
    if order["status"] == "RETURN_INITIATED" and order["return_label"]:
        label = order["return_label"]
        reused = True
    else:
        label = f"UPS-RMA-{order_id}"
        db.set_return_label(order_id, part_number, label, ctx.db_path)
        reused = False
    label_token = add_to_vault(ctx.vault, "LABEL", label)
    ctx.label_token = label_token
    ctx.label_pdf = mail.Attachment(
        labels.filename(order_id),
        "application/pdf",
        labels.sample_return_label_pdf(
            label, order_id, part_number, quantity, ctx.customer_email, db.now_iso()[:10]
        ),
    )
    ctx.thread_status = RETURN_LABEL_ISSUED
    ctx.return_state = RETURN_ISSUED_STATE
    ctx.log(
        "label",
        label_token=label_token,
        label=label,
        reused=reused,
        attachment=ctx.label_pdf.filename,
        local_only=True,
    )

    verb = "already existed and was reused" if reused else "was created"
    result = (
        f"APPROVED: return label {label_token} {verb} for part {part_token} on order {order_token}. "
        "Now call send_return_emails with the label token in the customer reply."
    )
    ctx.log("tool_result", tool="verify_order_and_create_label", result=result)
    return result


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

    # Deterministic backstop: an approved return email must always carry the label number.
    if ctx.label_token and ctx.label_token not in customer_body:
        customer_body = (
            customer_body.rstrip() + f"\n\nYour return label number: {ctx.label_token}"
        )
        ctx.log(
            "label_appended",
            label_token=ctx.label_token,
            note="LLM omitted the label token; appended locally",
        )

    sent = _dispatch(ctx, customer_subject, customer_body, sop_summary)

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
1. Look at the customer's message and the list of known tokens for this thread.
2. If an <ORDER_TOKEN_N> or a <PART_TOKEN_N> is missing, call send_return_emails with
   request_missing_info=true, politely asking ONLY for what is missing, then stop.
3. If both are known, call verify_order_and_create_label once (quantity=1 unless stated).
4. Act on its result:
   - APPROVED: call send_return_emails with a short friendly reply. customer_body MUST contain the
     label token verbatim (e.g. "Your return label number is <LABEL_TOKEN_1>.") and tell the customer
     that a SAMPLE label PDF is attached for this demo and is not valid for shipping. Never call it a
     real or valid label. Include a one-line sop_summary.
   - INELIGIBLE: call send_return_emails explaining the reason politely (name the 30-day return
     window when that is the reason) and say the account manager can review exceptions; include a
     sop_summary.
   - NOT_FOUND or MISSING_INFO: call send_return_emails with request_missing_info=true.
   - REJECTED: do nothing else.
5. Call send_return_emails at most once. Finish with one short sentence describing what you did.
6. If the customer asks for a person, disputes a decision, or asks for something you cannot do
   (e.g. technical troubleshooting), call escalate_to_human instead of send_return_emails.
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
    return await run_agent(
        build_return_agent(model),
        ctx,
        build_agent_input(masked_text, ctx.vault),
        session_db_path=session_db_path,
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
