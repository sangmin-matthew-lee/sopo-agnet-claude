"""Customer greetings are fixed locally: never a staff name, the customer's first name when known."""

from core import db, mail
from core.mail.base import AGENT
from core.mail.greeting import first_name, fix_greeting, fix_sign_off, strip_html


def test_greeting_uses_the_customer_name_or_none():
    assert fix_greeting("Hi Sarah,\n\nYour label is ready.", "Matthew") == "Hi Matthew,\n\nYour label is ready."
    assert fix_greeting("Hi Sarah,\n\nYour label is ready.", None) == "Hi,\n\nYour label is ready."
    assert fix_greeting("Dear Customer,\nThanks.", "Matthew") == "Hi Matthew,\nThanks."
    assert fix_greeting("\nHello John!\nOk", "Matthew") == "\nHi Matthew,\nOk"


def test_openings_that_already_greet_are_left_alone():
    for body in ("Hi, I checked your order and it is eligible.",
                 "Hello and thank you for reaching out to us today.", ""):
        assert fix_greeting(body, "Matthew") == body


def test_an_email_without_a_greeting_gets_one():
    """Real run: the agent's reply started 'Your return label number is …' with no greeting."""
    assert fix_greeting("Your return label is ready.", "Matthew") == "Hi Matthew,\n\nYour return label is ready."
    assert fix_greeting("\nThank you for reaching out.", None) == "Hi,\n\nThank you for reaching out."


def test_first_name_only_from_a_real_looking_name():
    assert first_name("Matthew Lee") == "Matthew"
    assert first_name('"matthew lee"') == "Matthew"
    for bad in (None, "", "workformatthew@gmail.com", "123 Corp", "J"):
        assert first_name(bad) is None


def test_sandbox_agent_reply_drops_a_staff_name_but_staff_replies_keep_theirs(db_path):
    db.save_thread("t1", "john@acmecorp.com", {}, "PROCESSING", db_path)
    mail.send("t1", "CUSTOMER_INBOX", "john@acmecorp.com", "Re", "Hi Sarah,\n\nDone.", db_path, author=AGENT)
    mail.send("t1", "CUSTOMER_INBOX", "john@acmecorp.com", "Re", "Hi John,\n\nSarah here.", db_path,
              author="Sarah Kim (Account Manager)")
    bodies = [e["body"] for e in sorted(db.list_emails(db_path), key=lambda e: e["id"])]
    assert bodies == ["Hi,\n\nDone.\n\nSales Operations Team", "Hi John,\n\nSarah here."]  # staff replies: untouched


def test_sign_off_added_only_when_missing():
    assert fix_sign_off("Hi,\n\nYour label is ready.") == "Hi,\n\nYour label is ready.\n\nSales Operations Team"
    assert fix_sign_off("Hi,\n\nDone.\n\nThank you!") == "Hi,\n\nDone.\n\nThank you!\nSales Operations Team"
    assert fix_sign_off("Hi,\n\nDone.\n\nBest regards,\n") == "Hi,\n\nDone.\n\nBest regards,\nSales Operations Team"
    for signed in ("Hi,\n\nDone.\n\nBest regards,\nSales Operations Team", "Hi,\n\nDone.\n\nSOPO", ""):
        assert fix_sign_off(signed) == signed


def test_html_tags_are_removed_from_plain_text_email():
    """Real run: 'Your return label number is UPS-RMA-ORD-5555 for the two parts…<br>'."""
    assert strip_html("Label UPS-RMA-ORD-5555.<br>\n\nThanks") == "Label UPS-RMA-ORD-5555.\n\nThanks"
    assert strip_html("One<br/>Two</p>Three") == "One\nTwo\nThree"
    assert strip_html("See <b>this</b> and <a href=\"x\">link</a>.") == "See this and link."
    for plain in ("Returns within < 30 days.", "a<b and c>d", "Score: 3 < 5 > 1"):
        assert strip_html(plain) == plain
