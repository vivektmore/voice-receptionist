"""Phone numbers in E.164 (`+` and up to 15 digits), the form calls are compared in."""

import re

_PUNCTUATION = re.compile(r"[\s().-]")
_E164 = re.compile(r"\+[1-9]\d{6,14}")


def to_e164(raw: str) -> str | None:
    """`raw` without spaces, dots, dashes or brackets, if that is an E.164 number."""
    number = _PUNCTUATION.sub("", raw)
    return number if _E164.fullmatch(number) else None
