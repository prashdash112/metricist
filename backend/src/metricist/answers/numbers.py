"""The numeric check: every number in an answer must come from the evidence.

A number passes if some number the writer was shown (an evidence value,
or a number in the evidence text or the question) rounds to it at the
precision it was written with. "1,235" passes for 1234.5678; "1,300"
does not. Numbers spelled out in words aren't checked, and small numbers
can pass by matching a date or time in the evidence text.
"""

import re

# Numbers as people write them: 1234, 1,234, 0.23. Digits inside a word
# (p95, 5xx) are part of a name, not a number.
_WRITTEN = re.compile(r"(?<![\w.])\d+(?:,\d{3})*(?:\.\d+)?")
_ANY = re.compile(r"\d+(?:\.\d+)?")


def written(text: str) -> list[str]:
    """The numbers in an answer, as written."""
    return _WRITTEN.findall(text)


def shown(texts: list[str], values: list[float]) -> set[float]:
    """Every number the writer was given."""
    found = {abs(v) for v in values}
    for text in texts:
        found.update(float(n) for n in _ANY.findall(text))
    return found


def matches(number: str, allowed: set[float]) -> bool:
    plain = number.replace(",", "")
    decimals = len(plain.partition(".")[2])
    value = float(plain)
    # Half a unit in the last written place, so 2.5 may be written 2 or 3.
    half = 0.5 * 10**-decimals + 1e-9
    return any(abs(a - value) <= half for a in allowed)


def unsupported(text: str, allowed: set[float]) -> list[str]:
    """Numbers in `text` that no allowed number rounds to, in order, once each."""
    bad = [n for n in written(text) if not matches(n, allowed)]
    return list(dict.fromkeys(bad))
