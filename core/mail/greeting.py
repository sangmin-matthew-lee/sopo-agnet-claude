"""Customer greetings are written locally, never by the model.

The model doesn't know the customer's name, and the names it can see in the email are usually our own
staff ("Hi Sarah, could you help me…"), so an agent reply once opened with "Hi Sarah,". The first line
of an agent email, if it is a greeting, is rewritten to "Hi <first name>," (from the email's From
display name, kept locally) or to a plain "Hi,". An email with no greeting at all gets one, and one
with no sign-off gets "Sales Operations Team" (the model sometimes drops both). Emails are plain text,
so HTML tags the model slips in ("<br>") are removed.
"""

from __future__ import annotations

import re

# A whole line that is only a greeting plus up to three name-like words: "Hi Sarah,", "Dear Customer,".
_GREETING_RE = re.compile(r"^(?:hi|hello|hey|dear|greetings)(?:\s+[A-Za-z.'-]+){0,3}\s*[,!]?\s*$", re.IGNORECASE)
_OPENS_WITH_GREETING = re.compile(r"^(?:hi|hello|hey|dear|greetings|good (?:morning|afternoon|evening))\b",
                                  re.IGNORECASE)
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z'-]+$")


def first_name(display_name: str | None) -> str | None:
    """'Matthew Lee' -> 'Matthew'. None if the display name doesn't look like a person's name."""
    words = (display_name or "").strip().strip('"').split()
    if not words or "@" in words[0] or not _NAME_RE.match(words[0]):
        return None
    return words[0][0].upper() + words[0][1:]


def fix_greeting(body: str, name: str | None) -> str:
    """Rewrite a greeting-only first line; add one if the email has no greeting at all."""
    greeting = f"Hi {name}," if name else "Hi,"
    lines = body.split("\n")
    i = next((n for n, line in enumerate(lines) if line.strip()), None)
    if i is None:
        return body
    if _GREETING_RE.match(lines[i].strip()):
        lines[i] = greeting
        return "\n".join(lines)
    if _OPENS_WITH_GREETING.match(lines[i].strip()):  # "Hi, I checked your order…": leave it
        return body
    return f"{greeting}\n\n{body.lstrip()}"


SIGN_OFF = "Sales Operations Team"
# Already signed by us (agent sign-off, holding replies' "SOPO").
_SIGNED_RE = re.compile(r"\b(sales operations team|sopo|axmatt supply)\b", re.IGNORECASE)
# A closing line the sign-off goes right under: "Thank you,", "Best regards", "Thanks!".
_CLOSING_RE = re.compile(
    r"^(?:thanks|thank you|many thanks|best|best regards|kind regards|regards|sincerely|cheers|warm regards)"
    r"(?:\s+[A-Za-z]+){0,3}\s*[,.!]?\s*$",
    re.IGNORECASE,
)


def fix_sign_off(body: str) -> str:
    """Add our sign-off unless one of the last lines already carries it."""
    lines = [ln.strip() for ln in body.rstrip().split("\n")]
    if not any(lines) or any(_SIGNED_RE.search(ln) for ln in lines[-3:]):
        return body
    if _CLOSING_RE.match(lines[-1]):
        return f"{body.rstrip()}\n{SIGN_OFF}"
    return f"{body.rstrip()}\n\n{SIGN_OFF}"


# Common HTML tags only ("<br>", "</p>", '<a href="…">'), never "< 30 days" or "a<b and c>d".
_BREAK_TAG_RE = re.compile(r"<\s*(?:br|/p|/div|/li)\s*/?\s*>[ \t]*\n?", re.IGNORECASE)
_HTML_TAG_RE = re.compile(
    r"</?(?:br|p|div|span|b|i|u|em|strong|a|ul|ol|li|h[1-6]|table|tr|td|th|font|html|body)"
    r"""(?:\s+[A-Za-z-]+=(?:"[^"<>]*"|'[^'<>]*'|[^\s<>]+))*\s*/?>""",  # attributes only as name=value
    re.IGNORECASE,
)


def strip_html(body: str) -> str:
    """Plain-text emails only: line-break tags become newlines, any other tag is dropped."""
    return _HTML_TAG_RE.sub("", _BREAK_TAG_RE.sub("\n", body))
