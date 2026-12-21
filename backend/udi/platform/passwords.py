"""Password policy. Length first (12+), then the things attackers actually try: very common passwords, the account's own name, trivial
patterns (one repeated character, runs like 123456789012 or abcdefghijkl, keyboard rows). No composition rules ("one symbol, one capital"):
they push people to predictable substitutions and do not make a long passphrase stronger."""
from __future__ import annotations

import re

MIN_LENGTH = 12
# The most common passwords of 12+ characters (and short ones people pad: matched after removing digits/punctuation too). Lower-cased.
COMMON = {
    "password", "password1", "password12", "password123", "password1234", "passw0rd", "p@ssw0rd", "p@ssword", "letmein", "welcome", "welcome1", "welcome123",
    "administrator", "administrator1", "admin", "admin123", "admin1234", "adminadmin", "qwerty", "qwertyuiop", "qwerty123", "qwertyuiop123", "qwertyuiopasdfghjkl",
    "asdfghjkl", "zxcvbnm", "iloveyou", "monkey", "dragon", "football", "baseball", "sunshine", "princess", "trustno1", "superman", "batman", "master", "shadow",
    "changeme", "changeme123", "changethis", "secret", "secret123", "default", "test", "test1234", "testtest", "testing123", "guest", "login", "abc123", "abcdef",
    "internet", "computer", "whatever", "freedom", "starwars", "summer", "winter", "spring", "autumn", "january", "monday", "company", "enterprise", "security",
    "correcthorsebatterystaple", "thequickbrownfox", "123456789", "1234567890", "12345678901", "123456789012", "1234567890123", "000000000000", "111111111111",
    "udi", "edvenswa", "edvenswatech", "universal", "integrator", "universaldataintegrator", "integration", "dataintegrator",
}
_ROWS = "qwertyuiopasdfghjklzxcvbnm" + "|" + "1234567890" + "|" + "abcdefghijklmnopqrstuvwxyz"
_KEYBOARD = (_ROWS, _ROWS[::-1])


def _run(pw: str) -> bool:
    """True if the whole password is one ascending/descending run (abcdefghijkl, 987654321098, ...)."""
    if len(pw) < 8:
        return False
    d = {ord(b) - ord(a) for a, b in zip(pw, pw[1:])}
    return d in ({1}, {-1})


def problems(pw: str, email: str = "", name: str = "") -> list[str]:
    out: list[str] = []
    p = pw.lower()
    squashed = re.sub(r"[^a-z]", "", p)
    if len(pw) < MIN_LENGTH:
        out.append(f"must be at least {MIN_LENGTH} characters")
    if p in COMMON or squashed in COMMON or re.sub(r"[^a-z0-9]", "", p) in COMMON:
        out.append("is a very common password")
    if len(set(pw)) < 5:
        out.append("is too repetitive")
    if _run(p) or (len(p) >= 8 and any(p in k for k in _KEYBOARD)):
        out.append("is a simple keyboard or alphabet/number run")
    for word in {w for w in re.split(r"[^a-z0-9]+", (email.split("@")[0] + " " + name).lower()) if len(w) >= 4}:
        if word in p:
            out.append("must not contain your name or e-mail name")
            break
    return out
