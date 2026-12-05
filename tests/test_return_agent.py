import pytest

from core import db
from sop_agents.return_agent import (
    SOPSharedContext,
    build_agent_input,
    build_return_agent,
    run_return_agent,
    send_return_emails_impl,
    verify_order_and_create_label_impl,
)
from core.masker import contains_raw_pii
from tests.fake_model import ScriptedModel

VAULT = {"<ORDER_TOKEN_1>": "ORD-9988", "<PART_TOKEN_1>": "AB-1234"}


def ctx_for(db_path, email="john@acmecorp.com", vault=None, thread_id="t1"):
    return SOPSharedContext(thread_id=thread_id, customer_email=email, vault=dict(vault or VAULT), db_path=db_path)


def inbox(db_path, kind):
    return [e for e in db.list_emails(db_path) if e["inbox_type"] == kind]


# ------------------------------------------------------- verify tool

def test_happy_path_creates_label_and_returns_masked_result(db_path):
    ctx = ctx_for(db_path)
    out = verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    assert out.startswith("APPROVED") and "<LABEL_TOKEN_1>" in out
    assert not contains_raw_pii(out)
    assert ctx.vault["<LABEL_TOKEN_1>"] == "UPS-RMA-ORD-9988"
    order = db.find_order("ORD-9988", "AB-1234", db_path)
    assert order["status"] == "RETURN_INITIATED" and order["return_label"] == "UPS-RMA-ORD-9988"
    assert ctx.thread_status == "RETURN_LABEL_ISSUED"


def test_label_idempotency_reuses_existing_label(db_path):
    verify_order_and_create_label_impl(ctx_for(db_path), "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    with db.get_conn(db_path) as conn:  # pretend the label was issued earlier with a different value
        conn.execute("UPDATE orders SET return_label='UPS-RMA-ORD-9988-ORIG' WHERE order_id='ORD-9988'")
    ctx2 = ctx_for(db_path, thread_id="t2")
    out = verify_order_and_create_label_impl(ctx2, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    assert "reused" in out
    assert ctx2.vault["<LABEL_TOKEN_1>"] == "UPS-RMA-ORD-9988-ORIG"
    assert db.find_order("ORD-9988", "AB-1234", db_path)["return_label"] == "UPS-RMA-ORD-9988-ORIG"


def test_spoofed_sender_rejected_and_escalated(db_path):
    ctx = ctx_for(db_path, email="hacker@gmail.com")
    out = verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    assert out.startswith("REJECTED") and not contains_raw_pii(out)
    assert ctx.locked and ctx.thread_status == "ESCALATED_TO_HUMAN"
    assert db.find_order("ORD-9988", "AB-1234", db_path)["return_label"] is None
    sop = inbox(db_path, "SOP_EMPLOYEE_INBOX")
    assert len(sop) == 1 and "hacker@gmail.com" in sop[0]["body"] and "ORD-9988" in sop[0]["body"]
    cust = inbox(db_path, "CUSTOMER_INBOX")
    assert len(cust) == 1 and "ORD-9988" not in cust[0]["body"]
    # A locked thread can't be used to send more mail to the attacker.
    assert send_return_emails_impl(ctx, "Label <ORDER_TOKEN_1>", "x", "", False).startswith("SKIPPED")
    assert len(inbox(db_path, "CUSTOMER_INBOX")) == 1


def test_expired_order_ineligible(db_path):
    ctx = ctx_for(db_path, vault={"<ORDER_TOKEN_1>": "ORD-1111", "<PART_TOKEN_1>": "CD-5678"})
    out = verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    assert out.startswith("INELIGIBLE") and "30-day" in out
    assert ctx.thread_status == "RETURN_DENIED"
    assert db.find_order("ORD-1111", "CD-5678", db_path)["return_label"] is None


def test_quantity_over_purchased_ineligible(db_path):
    out = verify_order_and_create_label_impl(ctx_for(db_path), "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 99)
    assert out.startswith("INELIGIBLE") and "quantity" in out


def test_not_delivered_ineligible(db_path):
    ctx = ctx_for(db_path, email="mary@betaindustries.com",
                  vault={"<ORDER_TOKEN_1>": "ORD-7777", "<PART_TOKEN_1>": "EF-9012"})
    out = verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    assert out.startswith("INELIGIBLE") and "SHIPPED" in out


def test_unknown_token_and_unknown_order(db_path):
    out = verify_order_and_create_label_impl(ctx_for(db_path), "<ORDER_TOKEN_7>", "<PART_TOKEN_1>", 1)
    assert out.startswith("MISSING_INFO")
    out = verify_order_and_create_label_impl(ctx_for(db_path), "ORD-9988", "<PART_TOKEN_1>", 1)
    assert out.startswith("MISSING_INFO")  # raw values are not accepted as tokens
    ctx = ctx_for(db_path, vault={"<ORDER_TOKEN_1>": "ORD-0000", "<PART_TOKEN_1>": "AB-1234"})
    assert verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1).startswith("NOT_FOUND")


# ------------------------------------------------------- send tool

def test_send_emails_unmasks_tokens(db_path):
    ctx = ctx_for(db_path)
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    out = send_return_emails_impl(ctx, "Return for <ORDER_TOKEN_1>",
                                  "Use label <LABEL_TOKEN_1> for <PART_TOKEN_1>.", "Label <LABEL_TOKEN_1> issued.", False)
    assert out.startswith("SENT: 2")
    cust = inbox(db_path, "CUSTOMER_INBOX")[0]
    assert cust["subject"] == "Return for ORD-9988"
    assert cust["body"] == "Hi,\n\nUse label UPS-RMA-ORD-9988 for AB-1234.\n\nA SAMPLE label PDF is attached for this demo. It is not valid for shipping.\n\nSales Operations Team"
    assert cust["recipient_email"] == "john@acmecorp.com"
    sop = inbox(db_path, "SOP_EMPLOYEE_INBOX")[0]
    assert sop["body"] == "Label UPS-RMA-ORD-9988 issued." and sop["recipient_email"] == db.AM_JOHN
    assert ctx.thread_status == "RETURN_LABEL_ISSUED"


def test_send_missing_info_sets_awaiting(db_path):
    ctx = ctx_for(db_path, vault={"<PART_TOKEN_1>": "AB-1234"})
    out = send_return_emails_impl(ctx, "Need your order number", "Which order was <PART_TOKEN_1> on?", "", True)
    assert out.startswith("SENT: 1")
    assert ctx.thread_status == "AWAITING_CUSTOMER_INFO"
    assert inbox(db_path, "CUSTOMER_INBOX")[0]["body"] == "Hi,\n\nWhich order was AB-1234 on?\n\nSales Operations Team"


# ------------------------------------------------------- SDK wiring

def test_agent_definition():
    agent = build_return_agent()
    assert agent.model == "gpt-4o-mini"
    names = {t.name for t in agent.tools}
    assert names == {"verify_order_and_create_label", "send_return_emails", "escalate_to_human"}
    for t in agent.tools:  # ctx must be hidden from the schema sent to OpenAI
        assert "ctx" not in t.params_json_schema["properties"]


def test_agent_input_lists_token_names_not_values():
    text = build_agent_input("return <PART_TOKEN_1>", VAULT)
    assert "<ORDER_TOKEN_1>" in text and "ORD-9988" not in text and "AB-1234" not in text


async def test_end_to_end_runner_with_session_never_leaks_pii(db_path):
    model = ScriptedModel([
        ("tool", "verify_order_and_create_label",
         {"order_token": "<ORDER_TOKEN_1>", "part_token": "<PART_TOKEN_1>", "quantity": 1}),
        ("tool", "send_return_emails", {
            "customer_subject": "Your return for <ORDER_TOKEN_1>",
            "customer_body": "Attach label <LABEL_TOKEN_1> to <PART_TOKEN_1>.",
            "sop_summary": "Label <LABEL_TOKEN_1> issued.", "request_missing_info": False}),
        ("text", "Issued label and emailed customer."),
    ])
    ctx = ctx_for(db_path)
    out = await run_return_agent(ctx, "return <PART_TOKEN_1> from <ORDER_TOKEN_1>", model=model)
    assert out["final_output"] == "Issued label and emailed customer."
    assert ctx.thread_status == "RETURN_LABEL_ISSUED"
    assert inbox(db_path, "CUSTOMER_INBOX")[0]["body"] == "Hi,\n\nAttach label UPS-RMA-ORD-9988 to AB-1234.\n\nA SAMPLE label PDF is attached for this demo. It is not valid for shipping.\n\nSales Operations Team"
    # Nothing the model saw contained raw order/part/label values.
    for seen in model.seen_inputs:
        assert not contains_raw_pii(seen), seen
    # SQLiteSession persisted history for the thread in the same DB.
    with db.get_conn(db_path) as conn:
        n = conn.execute("SELECT COUNT(*) FROM agent_messages WHERE session_id='t1'").fetchone()[0]
    assert n >= 4


async def test_multi_turn_session_history_carries_over(db_path):
    m1 = ScriptedModel([
        ("tool", "send_return_emails", {"customer_subject": "Order number needed",
         "customer_body": "Which order was <PART_TOKEN_1> on?", "sop_summary": "", "request_missing_info": True}),
        ("text", "Asked for order."),
    ])
    ctx1 = ctx_for(db_path, vault={"<PART_TOKEN_1>": "AB-1234"})
    await run_return_agent(ctx1, "return <PART_TOKEN_1>", model=m1)
    assert ctx1.thread_status == "AWAITING_CUSTOMER_INFO"

    m2 = ScriptedModel([("text", "ok")])
    ctx2 = ctx_for(db_path)
    await run_return_agent(ctx2, "it was <ORDER_TOKEN_1>", model=m2)
    # Second turn's model input includes turn-1 history from SQLiteSession.
    assert "Asked for order." in m2.seen_inputs[0]
    assert not contains_raw_pii(m2.seen_inputs[0])


def test_label_appended_when_llm_omits_it(db_path):
    ctx = ctx_for(db_path)
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    send_return_emails_impl(ctx, "Your return", "Your label is ready for <PART_TOKEN_1>.", "", False)
    body = inbox(db_path, "CUSTOMER_INBOX")[0]["body"]
    assert body.endswith("Your return label number: UPS-RMA-ORD-9988\n\nA SAMPLE label PDF is attached for this demo. It is not valid for shipping.\n\nSales Operations Team")
    assert any(s["step"] == "label_appended" for s in ctx.step_logs)


def test_label_not_duplicated_when_present(db_path):
    ctx = ctx_for(db_path)
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    send_return_emails_impl(ctx, "Your return", "Label: <LABEL_TOKEN_1>.", "", False)
    assert inbox(db_path, "CUSTOMER_INBOX")[0]["body"] == "Hi,\n\nLabel: UPS-RMA-ORD-9988.\n\nA SAMPLE label PDF is attached for this demo. It is not valid for shipping.\n\nSales Operations Team"


def test_instructions_describe_the_sample_attachment():
    from sop_agents.return_agent import RETURN_AGENT_INSTRUCTIONS
    assert "SAMPLE label PDF is attached" in RETURN_AGENT_INSTRUCTIONS
    assert "not valid for shipping" in RETURN_AGENT_INSTRUCTIONS and "MUST contain every" in RETURN_AGENT_INSTRUCTIONS


def test_approved_return_attaches_a_sample_label_pdf_for_the_customer_only(db_path):
    ctx = ctx_for(db_path)
    out = verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    assert "pdf" not in out.lower()  # the LLM is not told about the file; no new data reaches it
    send_return_emails_impl(ctx, "Your return", "Label: <LABEL_TOKEN_1>.", "Approved.", False)
    [cust] = inbox(db_path, "CUSTOMER_INBOX")
    [sop] = inbox(db_path, "SOP_EMPLOYEE_INBOX")
    assert [a["filename"] for a in cust["attachments"]] == ["SAMPLE-return-label-ORD-9988.pdf"]
    assert sop["attachments"] == []
    pdf = db.get_attachment(cust["attachments"][0]["id"], db_path)
    assert pdf["content_type"] == "application/pdf" and pdf["data"].startswith(b"%PDF")
    assert b"SAMPLE" in pdf["data"] and b"UPS-RMA-ORD-9988" in pdf["data"]


@pytest.mark.parametrize("email,vault", [
    ("hacker@gmail.com", VAULT),  # spoofed
    ("john@acmecorp.com", {"<ORDER_TOKEN_1>": "ORD-1111", "<PART_TOKEN_1>": "CD-5678"}),  # expired
])
def test_no_label_pdf_without_an_approved_return(db_path, email, vault):
    ctx = ctx_for(db_path, email=email, vault=vault)
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    send_return_emails_impl(ctx, "Your return", "Sorry.", "Denied.", False)
    from sop_agents.return_agent import label_pdfs
    assert ctx.labels == {} and label_pdfs(ctx) == ()
    assert all(e["attachments"] == [] for e in db.list_emails(db_path))


def test_parallel_tool_calls_disabled():
    assert build_return_agent().model_settings.parallel_tool_calls is False


def test_send_blocked_before_verify_when_both_tokens_known(db_path):
    ctx = ctx_for(db_path, email="hacker@gmail.com")
    out = send_return_emails_impl(ctx, "Return", "About <ORDER_TOKEN_1> / <PART_TOKEN_1>", "", True)
    assert out.startswith("BLOCKED")
    assert db.list_emails(db_path) == []


def test_send_allowed_without_verify_when_a_token_is_missing(db_path):
    ctx = ctx_for(db_path, vault={"<PART_TOKEN_1>": "AB-1234"})
    assert send_return_emails_impl(ctx, "Need order", "Which order for <PART_TOKEN_1>?", "", True).startswith("SENT")


async def test_spoof_send_first_then_verify_never_reaches_attacker(db_path):
    """Replays the live failure: the model emails first, then verifies."""
    model = ScriptedModel([
        ("tool", "send_return_emails", {"customer_subject": "Return Label Request",
         "customer_body": "Checking <ORDER_TOKEN_1> and <PART_TOKEN_1>.", "sop_summary": "",
         "request_missing_info": True}),
        ("tool", "verify_order_and_create_label",
         {"order_token": "<ORDER_TOKEN_1>", "part_token": "<PART_TOKEN_1>", "quantity": 1}),
        ("text", "escalated"),
    ])
    ctx = ctx_for(db_path, email="hacker@gmail.com", thread_id="t-spoof")
    await run_return_agent(ctx, "return <PART_TOKEN_1> from <ORDER_TOKEN_1>", model=model)
    attacker_mail = [e for e in db.list_emails(db_path) if e["recipient_email"] == "hacker@gmail.com"]
    assert [e["subject"] for e in attacker_mail] == ["Your return request is under review"]
    assert "ORD-9988" not in attacker_mail[0]["body"]


# ------------------------------------------------------- OpenAI privacy guard


from sop_agents.return_agent import guard_agent_input, guard_tool_result, run_agent  # noqa: E402
from core.jev_router import PIILeakError  # noqa: E402


async def test_raw_data_in_agent_input_never_reaches_openai(db_path):
    model = ScriptedModel([("text", "should not run")])
    ctx = ctx_for(db_path)
    with pytest.raises(PIILeakError):
        await run_agent(build_return_agent(model), ctx, "Return AB-1234 from ORD-9988")
    assert model.calls == 0
    assert ctx.step_logs[-1]["step"] == "guard" and ctx.step_logs[-1]["where"] == "agent_input"


@pytest.mark.parametrize("leak", [
    "label UPS-RMA-ORD-9988", "part AB-1234", "https://meet.axmattsupply.com/TS-12ab34cd",
    "ask alex.chen@axmattsupply.com", "Sarah Kim will join", "sent to john@acmecorp.com",
    "write to sales@axmattsupply.com",
])
def test_tool_result_guard_blocks_local_data(db_path, leak):
    with pytest.raises(PIILeakError):
        guard_tool_result(ctx_for(db_path), "some_tool", f"APPROVED: {leak}")


def test_guards_pass_masked_text(db_path):
    ctx = ctx_for(db_path)
    text = "APPROVED: label <LABEL_TOKEN_1> for <PART_TOKEN_1>; the engineer and the account manager were invited."
    assert guard_tool_result(ctx, "t", text) == text
    assert guard_agent_input(ctx, "Return <PART_TOKEN_1> from <ORDER_TOKEN_1>") .startswith("Return")


async def test_tool_result_leak_aborts_the_run(db_path, monkeypatch):
    from sop_agents import return_agent as agent_mod
    monkeypatch.setattr(agent_mod, "verify_order_and_create_label_impl",
                        lambda ctx, o, p, q: "APPROVED: label UPS-RMA-ORD-9988")  # a buggy tool
    model = ScriptedModel([
        ("tool", "verify_order_and_create_label",
         {"order_token": "<ORDER_TOKEN_1>", "part_token": "<PART_TOKEN_1>", "quantity": 1}),
        ("text", "never reached"),
    ])
    with pytest.raises(Exception) as err:  # the SDK wraps tool exceptions in UserError
        await run_return_agent(ctx_for(db_path), "Return <PART_TOKEN_1> from <ORDER_TOKEN_1>", model=model)
    assert isinstance(err.value.__cause__, PIILeakError)
    assert model.calls == 1  # the leaking result was never sent back to the model


# ------------------------------------------------------- bulk returns (one RMA per order)

def _add_line(db_path, order_id, part, days=5, qty=2, email="john@acmecorp.com"):
    with db.get_conn(db_path) as conn:
        conn.execute(
            "INSERT INTO orders (order_id, part_number, customer_email, sop_owner_email, purchased_qty, status, "
            "delivered_at, return_label) VALUES (?,?,?,?,?, 'DELIVERED', ?, NULL)",
            (order_id, part, email, db.AM_JOHN, qty, db.days_ago(days)),
        )


def _pdf(db_path, email):
    return [db.get_attachment(a["id"], db_path)["data"] for a in email["attachments"]]


def test_two_parts_from_one_order_share_one_rma_and_one_pdf(db_path):
    _add_line(db_path, "ORD-9988", "XY-2222")
    ctx = ctx_for(db_path, vault={**VAULT, "<PART_TOKEN_2>": "XY-2222"})
    ctx.requested_parts = {"<PART_TOKEN_1>", "<PART_TOKEN_2>"}
    assert verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 2).startswith("APPROVED")
    out = verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_2>", 1)
    assert out.startswith("APPROVED") and "<LABEL_TOKEN_1>" in out
    assert db.rma_lines("UPS-RMA-ORD-9988", db_path) == [("AB-1234", 2), ("XY-2222", 1)]
    send_return_emails_impl(ctx, "Your return", "Label: <LABEL_TOKEN_1>.", "Approved.", False)
    [cust] = inbox(db_path, "CUSTOMER_INBOX")
    [pdf] = _pdf(db_path, cust)
    assert b"AB-1234" in pdf and b"XY-2222" in pdf
    assert ctx.thread_status == "RETURN_LABEL_ISSUED" and ctx.return_state == "LABEL_ISSUED"


def test_parts_from_two_orders_get_two_rmas_and_two_pdfs(db_path):
    _add_line(db_path, "ORD-4444", "XY-2222")
    vault = {**VAULT, "<ORDER_TOKEN_2>": "ORD-4444", "<PART_TOKEN_2>": "XY-2222"}
    ctx = ctx_for(db_path, vault=vault)
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_2>", "<PART_TOKEN_2>", 1)
    send_return_emails_impl(ctx, "Your returns", "Labels attached.", "", False)
    [cust] = inbox(db_path, "CUSTOMER_INBOX")
    assert [a["filename"] for a in cust["attachments"]] == [
        "SAMPLE-return-label-ORD-9988.pdf", "SAMPLE-return-label-ORD-4444.pdf"]
    assert cust["body"].endswith("Your return label numbers: UPS-RMA-ORD-9988, UPS-RMA-ORD-4444\n\nA SAMPLE label PDF is attached for this demo. It is not valid for shipping.\n\nSales Operations Team")


def test_part_paired_with_wrong_order_is_matched_to_its_own_order(db_path):
    _add_line(db_path, "ORD-4444", "XY-2222")
    vault = {**VAULT, "<ORDER_TOKEN_2>": "ORD-4444", "<PART_TOKEN_2>": "XY-2222"}
    ctx = ctx_for(db_path, vault=vault)
    out = verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_2>", 1)  # wrong order
    assert out.startswith("APPROVED") and "<ORDER_TOKEN_2>" in out
    assert db.find_order("ORD-4444", "XY-2222", db_path)["return_label"] == "UPS-RMA-ORD-4444"


def test_partial_eligibility_labels_good_lines_and_escalates_the_rest(db_path):
    """Seed ORD-5555: GH-3456 delivered 8 days ago, JK-7890 45 days ago."""
    vault = {"<ORDER_TOKEN_1>": "ORD-5555", "<PART_TOKEN_1>": "GH-3456", "<PART_TOKEN_2>": "JK-7890"}
    ctx = ctx_for(db_path, vault=vault)
    ctx.requested_parts = {"<PART_TOKEN_1>", "<PART_TOKEN_2>"}
    assert verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1).startswith("APPROVED")
    assert verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_2>", 1).startswith("INELIGIBLE")
    assert ctx.thread_status == "RETURN_LABEL_ISSUED"  # a later denial doesn't undo the approval
    send_return_emails_impl(ctx, "Your return", "Label <LABEL_TOKEN_1>; <PART_TOKEN_2> is past the window.",
                            "Partial return.", False)
    [cust] = inbox(db_path, "CUSTOMER_INBOX")
    assert [a["filename"] for a in cust["attachments"]] == ["SAMPLE-return-label-ORD-5555.pdf"]
    [pdf] = _pdf(db_path, cust)
    assert b"GH-3456" in pdf and b"JK-7890" not in pdf
    esc = [e for e in inbox(db_path, "SOP_EMPLOYEE_INBOX") if "[ESCALATION]" in e["subject"]]
    assert len(esc) == 1 and esc[0]["recipient_email"] == db.AM_JOHN
    assert "JK-7890" in esc[0]["body"] and "30-day return window" in esc[0]["body"]
    assert db.find_order("ORD-5555", "JK-7890", db_path)["return_label"] is None
    out = verify_order_and_create_label_impl(ctx_for(db_path, vault=vault), "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    assert "approved 1 part(s): <PART_TOKEN_1> (label <LABEL_TOKEN_1>)" in out
    from sop_agents.return_agent import outcome_note
    assert outcome_note(ctx).startswith("1 line(s) approved, 1 not eligible: delivered")


def test_ineligible_lines_go_to_their_own_orders_account_manager(db_path):
    _add_line(db_path, "ORD-4444", "XY-2222", days=45)
    with db.get_conn(db_path) as conn:
        conn.execute("UPDATE orders SET sop_owner_email = 'other.am@axmattsupply.com' WHERE order_id = 'ORD-4444'")
    ctx = ctx_for(db_path, vault={**VAULT, "<ORDER_TOKEN_2>": "ORD-4444", "<PART_TOKEN_2>": "XY-2222"})
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_2>", "<PART_TOKEN_2>", 1)  # ineligible, other AM
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)  # approved, verified last
    send_return_emails_impl(ctx, "Your return", "Label <LABEL_TOKEN_1>.", "", False)
    [esc] = [e for e in inbox(db_path, "SOP_EMPLOYEE_INBOX") if "[ESCALATION]" in e["subject"]]
    assert esc["recipient_email"] == "other.am@axmattsupply.com" and "XY-2222" in esc["body"]


def test_reused_label_records_the_new_quantity(db_path):
    verify_order_and_create_label_impl(ctx_for(db_path, thread_id="t1"), "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    out = verify_order_and_create_label_impl(ctx_for(db_path, thread_id="t2"), "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 2)
    assert "reused" in out and db.rma_lines("UPS-RMA-ORD-9988", db_path) == [("AB-1234", 2)]


def test_all_lines_ineligible_is_a_plain_denial_without_extra_escalation(db_path):
    vault = {"<ORDER_TOKEN_1>": "ORD-5555", "<PART_TOKEN_1>": "JK-7890"}
    ctx = ctx_for(db_path, vault=vault)
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    send_return_emails_impl(ctx, "Your return", "Sorry.", "Denied.", False)
    assert ctx.thread_status == "RETURN_DENIED" and ctx.return_state == "DENIED"
    assert not [e for e in inbox(db_path, "SOP_EMPLOYEE_INBOX") if "[ESCALATION]" in e["subject"]]


def test_later_part_of_same_order_joins_the_existing_rma(db_path):
    _add_line(db_path, "ORD-9988", "XY-2222")
    first = ctx_for(db_path, thread_id="t1")
    verify_order_and_create_label_impl(first, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    later = ctx_for(db_path, vault={"<ORDER_TOKEN_1>": "ORD-9988", "<PART_TOKEN_1>": "XY-2222"}, thread_id="t2")
    out = verify_order_and_create_label_impl(later, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    assert "added to the existing return" in out
    assert db.rma_lines("UPS-RMA-ORD-9988", db_path) == [("AB-1234", 1), ("XY-2222", 1)]


def test_spoofed_line_in_a_bulk_return_locks_the_thread(db_path):
    vault = {**VAULT, "<ORDER_TOKEN_2>": "ORD-7777", "<PART_TOKEN_2>": "EF-9012"}  # ORD-7777 is mary's
    ctx = ctx_for(db_path, vault=vault)
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    assert verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_2>", "<PART_TOKEN_2>", 1).startswith("REJECTED")
    assert ctx.locked and ctx.thread_status == "ESCALATED_TO_HUMAN"
    assert send_return_emails_impl(ctx, "x", "y", "", False).startswith("SKIPPED")


def test_reply_blocked_until_every_requested_part_is_checked(db_path):
    _add_line(db_path, "ORD-9988", "XY-2222")
    ctx = ctx_for(db_path, vault={**VAULT, "<PART_TOKEN_2>": "XY-2222"})
    ctx.requested_parts = {"<PART_TOKEN_1>", "<PART_TOKEN_2>"}
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    out = send_return_emails_impl(ctx, "Your return", "Label <LABEL_TOKEN_1>.", "", False)
    assert out.startswith("BLOCKED") and "<PART_TOKEN_2>" in out
    assert inbox(db_path, "CUSTOMER_INBOX") == []


def test_part_the_customer_is_keeping_gets_no_label(db_path):
    """'Return AB-1234; the XY-2222 is fine.' One reminder, then the reply goes out without a second label."""
    _add_line(db_path, "ORD-9988", "XY-2222")
    ctx = ctx_for(db_path, vault={**VAULT, "<PART_TOKEN_2>": "XY-2222"})
    ctx.requested_parts = {"<PART_TOKEN_1>", "<PART_TOKEN_2>"}
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    assert send_return_emails_impl(ctx, "Your return", "Label <LABEL_TOKEN_1>.", "", False).startswith("BLOCKED")
    assert send_return_emails_impl(ctx, "Your return", "Label <LABEL_TOKEN_1>.", "", False).startswith("SENT")
    assert db.find_order("ORD-9988", "XY-2222", db_path)["return_label"] is None
    assert db.rma_lines("UPS-RMA-ORD-9988", db_path) == [("AB-1234", 1)]


def test_no_label_or_reply_after_a_hand_off_to_a_person(db_path):
    from sop_agents.return_agent import escalate_to_human_impl
    ctx = ctx_for(db_path)
    assert escalate_to_human_impl(ctx, "customer wants a manager").startswith("ESCALATED")
    assert verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1).startswith("SKIPPED")
    assert send_return_emails_impl(ctx, "Your return", "Label.", "", False).startswith("SKIPPED")
    assert db.find_order("ORD-9988", "AB-1234", db_path)["return_label"] is None
    assert ctx.thread_status == "ESCALATED_TO_HUMAN"
    assert [e["subject"] for e in inbox(db_path, "CUSTOMER_INBOX")] == ["We've received your message"]


def test_later_ineligible_line_keeps_an_issued_label(db_path):
    ctx = ctx_for(db_path, vault={**VAULT, "<ORDER_TOKEN_2>": "ORD-1111", "<PART_TOKEN_2>": "CD-5678"})
    ctx.return_state = "LABEL_ISSUED"  # an earlier message got a label
    assert verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_2>", "<PART_TOKEN_2>", 1).startswith("INELIGIBLE")
    assert ctx.return_state == "LABEL_ISSUED"


async def test_bulk_return_end_to_end_with_scripted_model(db_path):
    vault = {"<ORDER_TOKEN_1>": "ORD-5555", "<PART_TOKEN_1>": "GH-3456", "<PART_TOKEN_2>": "JK-7890"}
    ctx = ctx_for(db_path, vault=vault)
    model = ScriptedModel([
        ("tool", "verify_order_and_create_label",
         {"order_token": "<ORDER_TOKEN_1>", "part_token": "<PART_TOKEN_1>", "quantity": 2}),
        ("tool", "verify_order_and_create_label",
         {"order_token": "<ORDER_TOKEN_1>", "part_token": "<PART_TOKEN_2>", "quantity": 1}),
        ("tool", "send_return_emails", {
            "customer_subject": "Your return", "customer_body": "Hi,\n\nLabel: <LABEL_TOKEN_1>.",
            "sop_summary": "Partial.", "request_missing_info": False}),
        ("text", "done"),
    ])
    await run_return_agent(ctx, "Return <PART_TOKEN_1> x2 and <PART_TOKEN_2> from <ORDER_TOKEN_1>.",
                           model=model, session_db_path=db_path)
    assert ctx.thread_status == "RETURN_LABEL_ISSUED"
    assert db.rma_lines("UPS-RMA-ORD-5555", db_path) == [("GH-3456", 2)]


def test_sample_notice_added_after_the_label_paragraph_when_missing(db_path):
    ctx = ctx_for(db_path)
    verify_order_and_create_label_impl(ctx, "<ORDER_TOKEN_1>", "<PART_TOKEN_1>", 1)
    send_return_emails_impl(ctx, "Your return", "Hi,\n\nYour label is <LABEL_TOKEN_1>.\n\nBest regards,\nSales Operations Team",
                            "", False)
    [cust] = inbox(db_path, "CUSTOMER_INBOX")
    assert cust["body"] == ("Hi,\n\nYour label is UPS-RMA-ORD-9988.\n\nA SAMPLE label PDF is attached for this demo. "
                            "It is not valid for shipping.\n\nBest regards,\nSales Operations Team")
