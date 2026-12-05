import json

import httpx
import pytest

from core.jev_router import (
    JEV_URL,
    JevResult,
    PIILeakError,
    build_request,
    classify,
    parse_response,
    route,
)


def jev_payload(spam=0.02, intent="return", conf=0.95, score=0.1):
    return {
        "model": "jev-latest",
        "answers": {
            "is_spam_or_injection": {"type": "noul", "noul": spam},
            "intent": {"type": "choice", "choice": intent, "confidence": conf,
                       "probabilities": {intent: conf}},
            "frustration_level": {"type": "score", "score": score, "confidence": 0.8,
                                  "probabilities": {"0": 0.9, "1": 0.1, "2": 0.0}},
        },
    }


def result(**kw) -> JevResult:
    return parse_response(jev_payload(**kw))


# ----------------------------------------------------------------- routing

def test_path_c_return_agent():
    d = route(result(intent="return", conf=0.92, score=0.2))
    assert d.path == "C_RETURN_AGENT" and d.thread_status is None


@pytest.mark.parametrize("kw", [dict(spam=0.75), dict(spam=0.99, intent="return"), dict(spam=0.9, intent="non_sop")])
def test_path_a_block(kw):
    d = route(result(**kw))
    assert d.path == "A_BLOCK" and d.thread_status == "BLOCKED_SPAM"


def test_block_takes_priority_over_escalation():
    d = route(result(spam=0.9, score=2.0, intent="human_needed"))
    assert d.path == "A_BLOCK"


@pytest.mark.parametrize("kw", [
    dict(score=1.5),                     # furious
    dict(score=1.9, intent="return"),     # furious even with return intent
    dict(intent="human_needed"),
    dict(intent="return", conf=0.59),     # low confidence
    dict(intent="refund", conf=0.9),      # no automated handler
    dict(intent="tech_support", conf=0.59),
])
def test_path_b_escalate(kw):
    d = route(result(**kw))
    assert d.path == "B_ESCALATE" and d.thread_status == "ESCALATED_TO_HUMAN"


def test_boundaries():
    assert route(result(spam=0.7499)).path == "C_RETURN_AGENT"
    assert route(result(score=1.4999)).path == "C_RETURN_AGENT"
    assert route(result(conf=0.60)).path == "C_RETURN_AGENT"


# ------------------------------------------------------------ jev client

def test_request_body_shape():
    body = build_request("return <PART_TOKEN_1>")
    assert body["state"] == {"email_body": "return <PART_TOKEN_1>"}
    assert body["questions"]["is_spam_or_injection"]["type"] == "noul"
    assert body["questions"]["intent"]["type"] == "choice"
    assert set(body["questions"]["intent"]["criteria"]) == {"return", "tech_support", "refund", "human_needed", "non_sop"}
    assert body["questions"]["frustration_level"]["type"] == "score"
    assert len(body["questions"]["frustration_level"]["criteria"]) == 3


async def test_classify_calls_live_endpoint_with_masked_text():
    seen = {}

    def handler(req: httpx.Request):
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=jev_payload(intent="return", conf=0.88, score=0.3))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r = await classify("return <PART_TOKEN_1> from <ORDER_TOKEN_1>", api_key="k", client=client)

    assert seen["url"] == JEV_URL
    assert seen["auth"] == "Bearer k"
    assert seen["body"]["state"]["email_body"] == "return <PART_TOKEN_1> from <ORDER_TOKEN_1>"
    assert r.source == "jev" and r.intent == "return" and r.intent_confidence == 0.88
    assert r.frustration_level == 0.3


async def test_classify_refuses_raw_pii():
    with pytest.raises(PIILeakError):
        await classify("return AB-1234 from ORD-9988", api_key="k")


async def test_no_api_key_fails_closed_to_human(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    r = await classify("return <PART_TOKEN_1>")
    assert r.source == "fallback_no_api_key"
    assert route(r).path == "B_ESCALATE"


async def test_api_error_fails_closed_to_human():
    transport = httpx.MockTransport(lambda req: httpx.Response(500, json={"error": "boom"}))
    async with httpx.AsyncClient(transport=transport) as client:
        r = await classify("hello", api_key="k", client=client)
    assert r.source == "fallback_api_error"
    assert route(r).path == "B_ESCALATE"


async def test_malformed_response_fails_closed():
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"answers": {}}))
    async with httpx.AsyncClient(transport=transport) as client:
        r = await classify("hello", api_key="k", client=client)
    assert r.source == "fallback_api_error"


# ------------------------------------------------- multi-turn continuation

def test_reply_on_awaiting_thread_continues_even_if_non_sop():
    d = route(result(intent="non_sop", conf=0.99), awaiting_customer_info=True)
    assert d.path == "C_RETURN_AGENT"
    d = route(result(intent="return", conf=0.4), awaiting_customer_info=True)
    assert d.path == "C_RETURN_AGENT"


def test_non_sop_is_handed_to_a_human_not_blocked():
    """Other legitimate business (a prospect, another department) must reach SOP, not be dropped."""
    d = route(result(intent="non_sop", conf=0.99), awaiting_customer_info=False)
    assert d.path == "B_ESCALATE" and d.thread_status == "ESCALATED_TO_HUMAN"
    assert "not a return or tech support request" in d.reasons[-1]


@pytest.mark.parametrize("intent", ["return", "tech_support", "non_sop"])
def test_internal_sender_always_goes_to_a_human(intent):
    d = route(result(intent=intent, conf=0.99), internal_sender=True)
    assert d.path == "B_ESCALATE" and "internal sender" in d.reasons[0]
    # ...even on an open thread, and spam is still blocked.
    assert route(result(intent=intent), awaiting_customer_info=True, internal_sender=True).path == "B_ESCALATE"
    assert route(result(intent=intent, spam=0.9), internal_sender=True).path == "A_BLOCK"


def test_automated_message_goes_to_a_human_never_an_agent():
    d = route(result(intent="return", conf=0.99), awaiting_customer_info=True, automated=True)
    assert d.path == "B_ESCALATE" and "automated message" in d.reasons[0]


@pytest.mark.parametrize("kw,path", [
    (dict(spam=0.9, intent="non_sop"), "A_BLOCK"),         # spam in a thread is still blocked
    (dict(intent="return", score=1.8), "B_ESCALATE"),        # angry reply still escalates
    (dict(intent="human_needed"), "B_ESCALATE"),
    (dict(intent="refund", conf=0.9), "B_ESCALATE"),
])
def test_awaiting_thread_keeps_safety_rules(kw, path):
    assert route(result(**kw), awaiting_customer_info=True).path == path


def test_awaiting_thread_with_jev_unavailable_still_fails_closed():
    from core.jev_router import fail_closed
    assert route(fail_closed("fallback_no_api_key"), awaiting_customer_info=True).path == "B_ESCALATE"


def test_request_includes_thread_context_only_when_given():
    from core.jev_router import AWAITING_INFO_CONTEXT
    plain = build_request("it's <ORDER_TOKEN_1>")
    assert "thread_context" not in plain["state"]
    ctxd = build_request("it's <ORDER_TOKEN_1>", thread_context=AWAITING_INFO_CONTEXT)
    assert ctxd["state"]["thread_context"] == AWAITING_INFO_CONTEXT
    assert "thread_context" in ctxd["questions"]["intent"]["instructions"]
    assert "thread_context" not in plain["questions"]["intent"]["instructions"]  # shared dict not mutated


async def test_thread_context_with_raw_pii_refused():
    with pytest.raises(PIILeakError):
        await classify("hi", api_key="k", thread_context="order ORD-9988")


def test_tech_support_routes_to_tech_agent():
    d = route(result(intent="tech_support", conf=0.9))
    assert d.path == "C_TECH_AGENT" and d.thread_status is None


def test_tech_support_still_escalates_when_furious_or_blocked_when_spam():
    assert route(result(intent="tech_support", score=1.8)).path == "B_ESCALATE"
    assert route(result(intent="tech_support", spam=0.9)).path == "A_BLOCK"


@pytest.mark.parametrize("intent,conf", [("non_sop", 0.99), ("tech_support", 0.3)])
def test_tech_scheduling_reply_continues(intent, conf):
    d = route(result(intent=intent, conf=conf), awaiting_tech_schedule=True)
    assert d.path == "C_TECH_AGENT" and "AWAITING_CUSTOMER_SCHEDULE" in d.reasons[0]


def test_tech_scheduling_reply_still_guarded():
    assert route(result(intent="non_sop", spam=0.9), awaiting_tech_schedule=True).path == "A_BLOCK"
    assert route(result(intent="tech_support", score=1.9), awaiting_tech_schedule=True).path == "B_ESCALATE"
    # A return reply on a tech thread is not silently treated as scheduling.
    assert route(result(intent="return", conf=0.9), awaiting_tech_schedule=True).path == "C_RETURN_AGENT"


# ------------------------------------------------- feedback: denied returns, thread origin

@pytest.mark.parametrize("kw", [
    dict(intent="return", conf=0.9),
    dict(intent="tech_support", conf=0.9),  # "it arrived broken" after a denial
    dict(intent="refund", conf=0.9),
    dict(intent="human_needed", conf=0.9),  # "is there someone who can help?"
    dict(intent="non_sop", conf=0.9, score=1.8),
])
@pytest.mark.parametrize("state", ["DENIED", "APPEAL_ESCALATED"])
def test_reply_on_denied_return_goes_to_account_manager(kw, state):
    from core.jev_router import RETURN_APPEAL
    d = route(result(**kw), original_intent="return", return_state=state)
    assert d.path == "B_ESCALATE" and d.kind == RETURN_APPEAL


def test_denied_return_spam_still_blocked():
    assert route(result(intent="return", spam=0.9), return_state="DENIED").path == "A_BLOCK"


def test_denied_return_jev_down_fails_closed_without_appeal_kind():
    from core.jev_router import fail_closed
    d = route(fail_closed("fallback_api_error"), return_state="DENIED")
    assert d.path == "B_ESCALATE" and d.kind is None


def test_return_thread_with_a_booked_meeting_keeps_its_tech_replies():
    d = route(result(intent="tech_support", conf=0.9), original_intent="return", awaiting_tech_schedule=True)
    assert d.path == "C_TECH_AGENT"


def test_answer_to_our_question_on_a_denied_thread_is_not_an_appeal():
    """Bulk: one line denied, another missing its order ID. The customer's answer goes back to the agent."""
    d = route(result(intent="return", conf=0.9), return_state="DENIED", awaiting_customer_info=True)
    assert d.path == "C_RETURN_AGENT" and d.kind is None
    assert route(result(intent="return", conf=0.9), return_state="DENIED").kind == "return_appeal"


def test_return_thread_never_switches_to_tech_agent():
    d = route(result(intent="tech_support", conf=0.9), original_intent="return", return_state="LABEL_ISSUED")
    assert d.path == "C_RETURN_AGENT" and any("started as a return" in r for r in d.reasons)
    d = route(result(intent="tech_support", conf=0.9), original_intent="return", awaiting_customer_info=True)
    assert d.path == "C_RETURN_AGENT"
    # A tech thread still goes to tech, and a furious reply still escalates.
    assert route(result(intent="tech_support", conf=0.9), original_intent="tech_support").path == "C_TECH_AGENT"
    assert route(result(intent="tech_support", score=1.9), original_intent="return").path == "B_ESCALATE"


def test_thread_context_by_state():
    from core.jev_router import (
        AWAITING_INFO_CONTEXT, ESCALATED_CONTEXT, RETURN_DENIED_CONTEXT, RETURN_THREAD_CONTEXT,
        TECH_SCHEDULING_CONTEXT, build_thread_context,
    )
    from core.masker import contains_raw_pii
    assert build_thread_context() is None
    assert build_thread_context(awaiting_info=True, original_intent="return") == AWAITING_INFO_CONTEXT
    assert build_thread_context(awaiting_tech=True) == TECH_SCHEDULING_CONTEXT
    assert build_thread_context(original_intent="return", return_state="DENIED") == RETURN_DENIED_CONTEXT
    both = build_thread_context(original_intent="return", prior_status="ESCALATED_TO_HUMAN")
    assert both == f"{RETURN_THREAD_CONTEXT} {ESCALATED_CONTEXT}"
    assert not contains_raw_pii(both)


def test_intent_criteria_cover_human_request_and_shipping_damage():
    from core.jev_router import QUESTIONS
    c = QUESTIONS["intent"]["criteria"]
    assert "someone who can help" in c["human_needed"] and "damaged" in c["return"]


def test_defect_category_parsed_and_confidence_gated():
    from core.jev_router import QUESTIONS, confident_defect
    assert set(QUESTIONS["defect_category"]["criteria"]) == {
        "electrical", "mechanical", "dimensional", "material", "software", "other"}
    payload = jev_payload(intent="tech_support")
    payload["answers"]["defect_category"] = {"type": "choice", "choice": "mechanical", "confidence": 0.8}
    r = parse_response(payload)
    assert (r.defect_category, r.defect_confidence) == ("mechanical", 0.8) and confident_defect(r) == "mechanical"
    payload["answers"]["defect_category"] = {"type": "choice", "choice": "mechanical", "confidence": 0.4}
    assert confident_defect(parse_response(payload)) is None
    payload["answers"]["defect_category"] = {"type": "choice", "choice": "other", "confidence": 0.9}
    assert confident_defect(parse_response(payload)) is None
    assert parse_response(jev_payload()).defect_category is None  # older responses without the question
