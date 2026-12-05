"""The 4-phase orchestration pipeline. Return and Tech Support"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable

Emit = Callable[[dict[str, Any]], None]

from core import db, escalation, mail
from core.escalation import HOLDING_REPLY, NEW_CONTACT_REPLY, Sender
from core.mail import usage
from core import scheduling as sch
from core.jev_router import (
    INTENT_CONFIDENCE_THRESHOLD,
    NON_SOP,
    RETURN_APPEAL,
    RETURN_APPEAL_STATE,
    SPAM_THRESHOLD,
    JevResult,
    RouteDecision,
    build_thread_context,
    classify,
    confident_defect,
    route,
)
from core.masker import mask_text
from sop_agents.return_agent import (
    AWAITING_CUSTOMER_INFO,
    CUSTOMER_INBOX,
    ESCALATED_TO_HUMAN,
    SOP_EMPLOYEE_INBOX,
    SOPSharedContext,
    run_return_agent,
)
from sop_agents.tech_agent import (
    AWAITING_CUSTOMER_SCHEDULE,
    ENGINEER_INBOX,
    MEETING_CONFIRMED,
    TechSupportContext,
    run_tech_agent,
)

# Re-exported: the sender facts and holding replies live in core.escalation (shared with the agents).
__all__ = ["HOLDING_REPLY", "NEW_CONTACT_REPLY", "Sender", "process_email", "process_email_stream"]


class Trace:
    def __init__(self, emit: Emit | None = None) -> None:
        self.steps: list[dict[str, Any]] = []
        self.emit = emit
        self._t0 = time.perf_counter()

    def _ms(self) -> int:
        return round((time.perf_counter() - self._t0) * 1000)

    def add(self, phase: str, title: str, **data: Any) -> None:
        step = {"phase": phase, "title": title, "ms": self._ms(), **data}
        self.steps.append(step)
        if self.emit:
            self.emit({"type": "step", **step})

    def start(self, phase: str, title: str) -> None:
        """To show external API call step-by-step in UI (X-ray)"""

        if self.emit:
            self.emit(
                {
                    "type": "phase_start",
                    "phase": phase,
                    "title": title,
                    "ms": self._ms(),
                }
            )


def _escalate(
    thread_id: str,
    sender: Sender,
    clean_text: str,
    reasons: list[str],
    trace: Trace,
    other_inquiry: bool = False,
    title: str | None = None,
    recipient: str | None = None,
) -> None:
    """Unmasked alert to SOP AM inbox (+ holding reply to a human sender). No OpenAI call."""
    inboxes, subject = escalation.escalate(
        thread_id, sender, clean_text, reasons, other_inquiry=other_inquiry, title=title, recipient=recipient
    )
    trace.add("phase2", "Escalated to human", inboxes=inboxes, subject=subject)


def _forward_to_staff(thread_id: str, sender_email: str, clean_text: str, roles: str | None, trace: Trace) -> None:
    """The customer replied on a thread a person is handling: forward it to the AM and any engineer who replied."""
    staff = db.thread_staff(thread_id)
    subject = f"[HUMAN] Customer replied: {sender_email}"
    body = (
        f"{sender_email} replied on thread {thread_id}, which you are handling (the agent is paused).\n"
        "Reply from the dashboard, or hand the thread back to the agent.\n\n"
        f"--- Customer message ---\n{clean_text}"
    )
    inboxes = [SOP_EMPLOYEE_INBOX]
    mail.send(thread_id, SOP_EMPLOYEE_INBOX, staff["AM"], subject, body, best_effort=True)
    if "ENGINEER" in (roles or "").split(","):
        mail.send(thread_id, ENGINEER_INBOX, staff["ENGINEER"], subject, body, best_effort=True)
        inboxes.append(ENGINEER_INBOX)
    trace.add("phase1", "Thread is handled by a person — forwarded, agent not called", inboxes=inboxes)


async def process_email(
    sender_email: str,
    thread_id: str,
    message_id: str,
    body: str,
    emit: Emit | None = None,
    source: str = db.SIMULATED_SOURCE,
) -> dict[str, Any]:
    """`source` is fixed when the thread is created: 'live' threads (real email) are answered through
    Resend, every other thread only ever writes to the sandbox inboxes."""
    before = db.load_thread(thread_id)
    result = await _process(sender_email, thread_id, message_id, body, emit, source)
    if result["status"] != "DUPLICATE_IGNORED":
        if source == db.LIVE_SOURCE:
            db.save_trace(thread_id, message_id, result["trace"])  # the tester page's X-Ray
        after = db.load_thread(thread_id)
        if after is not None:  # the thread's own timeline: intents, routes, statuses (no PII)
            db.add_thread_event(
                thread_id,
                message_id,
                intent=result.get("intent"),
                intent_conf=result.get("intent_confidence"),
                route=result.get("route"),
                status_before=before["thread_status"] if before else None,
                status_after=after["thread_status"],
                note=result.get("note"),
            )
    return result


async def _process(
    sender_email: str,
    thread_id: str,
    message_id: str,
    body: str,
    emit: Emit | None,
    source: str,
) -> dict[str, Any]:
    trace = Trace(emit)
    sender_email = sender_email.strip().lower()

    # Phase 1: idempotency, vault load, preprocessing, masking
    if not db.mark_message_processed(message_id, thread_id):
        trace.add("phase1", "Duplicate message_id — aborted", message_id=message_id)
        return {
            "status": "DUPLICATE_IGNORED",
            "thread_status": None,
            "trace": trace.steps,
        }
    trace.add("phase1", "Idempotency check passed", message_id=message_id)

    existing = db.load_thread(thread_id)
    if existing and existing["customer_email"].lower() != sender_email:
        """Hijacking attempt"""
        reasons = [
            f"sender {sender_email} does not own thread (owner: {existing['customer_email']})"
        ]
        trace.add("phase1", "Thread hijack attempt", reasons=reasons)
        clean = mask_text(body).clean_text
        _escalate(thread_id, Sender.of(sender_email, clean), clean, reasons, trace)
        return {
            "status": ESCALATED_TO_HUMAN,
            "thread_status": existing["thread_status"],
            "trace": trace.steps,
            "note": "message from someone other than the thread owner",
        }

    prior_vault = existing["vault"] if existing else {}
    trace.add(
        "phase1",
        "Thread vault loaded" if existing else "New thread vault initialized",
        thread_id=thread_id,
        prior_vault=prior_vault,
    )

    m = mask_text(body, vault=prior_vault)
    trace.add(
        "phase1",
        "Preprocess + PII masking",
        raw_text=m.raw_text,
        clean_text=m.clean_text,
        masked_text=m.masked_text,
        new_tokens=m.new_tokens,
        vault=m.vault,
    )
    if existing and existing["thread_status"] == db.HUMAN_HANDLING:
        # A person took this thread over: no Jev, no agent, no auto-reply. Forward it to them.
        db.save_thread(thread_id, sender_email, m.vault, db.HUMAN_HANDLING, source=source)
        _forward_to_staff(thread_id, sender_email, m.clean_text, existing["human_roles"], trace)
        return {"status": db.HUMAN_HANDLING, "thread_status": db.HUMAN_HANDLING, "thread_id": thread_id,
                "route": None, "jev_source": None, "trace": trace.steps, "note": "forwarded to the person handling it"}
    db.save_thread(thread_id, sender_email, m.vault, "PROCESSING", source=source)
    sender = Sender.of(sender_email, m.clean_text)
    if db.thread_source(thread_id) == db.LIVE_SOURCE and not usage.can_send():
        # Real email, but no quota left to answer it: a person takes over (nothing is sent).
        reasons = ["Resend email quota used up; no reply can be sent today"]
        trace.add("phase1", "Email quota used up — failing closed", reasons=reasons, local_only=True)
        _escalate(thread_id, sender, m.clean_text, reasons, trace)
        db.set_thread_status(thread_id, ESCALATED_TO_HUMAN)
        return {"status": ESCALATED_TO_HUMAN, "thread_status": ESCALATED_TO_HUMAN, "thread_id": thread_id,
                "route": None, "jev_source": None, "trace": trace.steps, "note": "email quota used up"}
    if sender.internal or sender.automated or not sender.has_orders:
        trace.add(
            "phase1",
            "Sender checked locally",
            internal=sender.internal,
            automated=sender.automated,
            has_orders=sender.has_orders,
            local_only=True,
        )

    # Phase 2: Triage - Jev gatekeeper + deterministic router
    prior_status = existing["thread_status"] if existing else None
    original_intent = existing.get("original_intent") if existing else None
    return_state = existing.get("return_state") if existing else None
    awaiting = prior_status == AWAITING_CUSTOMER_INFO

    # A booked meeting keeps the thread open too: "that time doesn't work" is a reschedule, not spam.
    awaiting_tech = prior_status in (AWAITING_CUSTOMER_SCHEDULE, MEETING_CONFIRMED)
    if (
        not awaiting
        and not awaiting_tech
        and original_intent != "return"  # a return thread stays a return thread
        and db.has_upcoming_meeting(sender_email, sch.to_utc_iso(sch.now_local()))
    ):
        # A NEW email from someone with a booked meeting ("I can't make our call") is about that meeting.
        awaiting_tech = True
        trace.add(
            "phase2",
            "Sender has an upcoming tech support meeting → scheduling context",
            local_only=True,
        )
    thread_context = build_thread_context(
        awaiting_info=awaiting,
        awaiting_tech=awaiting_tech,
        original_intent=original_intent,
        return_state=return_state,
        prior_status=prior_status,
    )
    trace.start("phase2", "Calling Jev…")
    jev: JevResult = await classify(m.masked_text, thread_context=thread_context)
    trace.add(
        "phase2",
        "Jev classification",
        sent_to_jev=m.masked_text,
        thread_context=thread_context,
        jev=jev.to_dict(),
    )
    if (
        original_intent is None
        and jev.source == "jev"
        and jev.spam_probability < SPAM_THRESHOLD
        and jev.intent_confidence >= INTENT_CONFIDENCE_THRESHOLD
        and jev.intent in ("return", "tech_support", "refund")
        and not (sender.internal or sender.automated)
    ):
        # What the customer first asked for. Kept for the whole thread, whatever happens next.
        original_intent = jev.intent
        db.set_original_intent(thread_id, original_intent)
        trace.add("phase2", f"Original request recorded: {original_intent}", local_only=True)
    decision: RouteDecision = route(
        jev,
        awaiting_customer_info=awaiting,
        awaiting_tech_schedule=awaiting_tech,
        internal_sender=sender.internal,
        automated=sender.automated,
        original_intent=original_intent,
        return_state=return_state,
    )
    trace.add("phase2", f"Route → {decision.path}", decision=decision.to_dict())

    if decision.path == "A_BLOCK":
        db.set_thread_status(thread_id, "BLOCKED_SPAM")
        trace.add("phase2", "Blocked. Zero OpenAI tokens spent.")
        return _done("BLOCKED_SPAM", thread_id, trace, decision, jev)

    if decision.path == "B_ESCALATE":
        other = jev.source == "jev" and jev.intent == NON_SOP
        if decision.kind == RETURN_APPEAL:
            _escalate(thread_id, sender, m.clean_text, decision.reasons, trace,
                      title="[ESCALATION] Return appeal after denial", recipient=db.thread_staff(thread_id)["AM"])
            db.set_return_state(thread_id, RETURN_APPEAL_STATE)
            db.set_thread_status(thread_id, ESCALATED_TO_HUMAN)
            return _done(ESCALATED_TO_HUMAN, thread_id, trace, decision, jev, note="return appeal → account manager")
        _escalate(thread_id, sender, m.clean_text, decision.reasons, trace, other_inquiry=other)
        # An auto-reply (e.g. out-of-office) on an open thread must not end that conversation.
        keep = sender.automated and prior_status is not None and prior_status != "PROCESSING"
        db.set_thread_status(thread_id, prior_status if keep and prior_status else ESCALATED_TO_HUMAN)
        return _done(ESCALATED_TO_HUMAN, thread_id, trace, decision, jev)

    # Phase 3 & 4: specialist agent + local tools
    tech = (
        decision.path == "C_TECH_AGENT"
    )  # Need to update once refund agent is added later.
    agent_name = "Tech Support Agent" if tech else "Return Agent"
    if not os.environ.get("OPENAI_API_KEY"):
        reasons = [f"OPENAI_API_KEY is not set; {agent_name} unavailable"]
        trace.add(
            "phase3", f"{agent_name} unavailable — failing closed", reasons=reasons
        )
        _escalate(thread_id, sender, m.clean_text, reasons, trace)
        db.set_thread_status(thread_id, ESCALATED_TO_HUMAN)
        return _done(ESCALATED_TO_HUMAN, thread_id, trace, decision, jev)

    ctx: SOPSharedContext
    if tech:
        tech_ctx = TechSupportContext(
            thread_id=thread_id,
            customer_email=sender_email,
            vault=dict(m.vault),
            emit=emit,
            customer_message=m.clean_text,
            defect_category=confident_defect(jev),
        )
        ctx, run_agent = tech_ctx, lambda: run_tech_agent(tech_ctx, m.masked_text)
    else:
        return_ctx = SOPSharedContext(
            thread_id=thread_id,
            customer_email=sender_email,
            vault=dict(m.vault),
            emit=emit,
            customer_message=m.clean_text,
        )
        ctx, run_agent = return_ctx, lambda: run_return_agent(return_ctx, m.masked_text)
    trace.start("phase3", f"{agent_name} (gpt-4o-mini) thinking…")

    try:
        out = await run_agent()
        trace.add(
            "phase3",
            f"{agent_name} finished",
            final_output=out["final_output"],
            agent=agent_name,
        )
    except Exception as exc:
        trace.add(
            "phase3",
            f"{agent_name} error — failing closed",
            error=f"{type(exc).__name__}: {exc}",
            agent=agent_name,
        )
        if not ctx.locked and ctx.thread_status != ESCALATED_TO_HUMAN:
            _escalate(
                thread_id,
                sender,
                m.clean_text,
                [f"agent error: {type(exc).__name__}"],
                trace,
            )
        ctx.thread_status = ctx.thread_status or ESCALATED_TO_HUMAN
    finally:
        trace.add(
            "phase4", "Agent tool calls & local de-masking", agent_steps=ctx.step_logs
        )

    status = ctx.thread_status
    if status is None:
        _escalate(
            thread_id,
            sender,
            m.clean_text,
            [f"{agent_name} took no action"],
            trace,
        )
        status = ESCALATED_TO_HUMAN

    db.save_thread(thread_id, sender_email, ctx.vault, status)
    if ctx.return_state:
        db.set_return_state(thread_id, ctx.return_state)
    trace.add("phase4", "Thread vault saved", vault=ctx.vault, thread_status=status)
    return _done(status, thread_id, trace, decision, jev, note=ctx.return_note)


def _done(
    status: str,
    thread_id: str,
    trace: Trace,
    decision: RouteDecision,
    jev: JevResult,
    note: str | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "thread_status": status,
        "thread_id": thread_id,
        "route": decision.path,
        "jev_source": jev.source,
        "intent": jev.intent if jev.source == "jev" else None,
        "intent_confidence": jev.intent_confidence if jev.source == "jev" else None,
        "note": note,
        "trace": trace.steps,
    }


# Strong refs so a pipeline keeps running (and finishes its DB writes) if the client disconnects.
_BACKGROUND: set[asyncio.Task[None]] = set()


async def process_email_stream(
    sender_email: str, thread_id: str, message_id: str, body: str
) -> AsyncIterator[dict[str, Any]]:
    """Make sure pipeline events live: phase_start -> step -> agent_log -> agent_delta -> done/error."""
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def run() -> None:
        try:
            result = await process_email(
                sender_email, thread_id, message_id, body, emit=queue.put_nowait
            )
            queue.put_nowait({"type": "done", "result": result})
        except Exception as exc:
            queue.put_nowait({"type": "error", "error": f"{type(exc).__name__}: {exc}"})

    task = asyncio.create_task(run())
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)

    while True:
        event = await queue.get()
        yield event
        if event["type"] in ("done", "error"):
            return
