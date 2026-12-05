"""Customer greetings are written locally, never by the model.

The model doesn't know the customer's name, and the names it can see in the email are usually our own
staff ("Hi Sarah, could you help me…"), so an agent reply once opened with "Hi Sarah,". The first line
of an agent email, if it is a greeting, is rewritten to "Hi <first name>," (from the email's From
display name, kept locally) or to a plain "Hi,". An email with no greeting at all gets one.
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
