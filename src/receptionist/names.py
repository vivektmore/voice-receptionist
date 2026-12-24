"""Whether two spellings are the same spoken name.

On a phone call the caller says a name and the voice model picks a spelling: "Marlow" may
arrive as "Marlowe". `sounds_like` accepts such spellings of one sound, and only those: names
that merely resemble each other ("Fenn" and "Finn", "Erin" and "Eric") stay different. It is
evidence only next to other proof of who is calling (see `patients`).
"""

import re
import unicodedata

# Applied in order to a lower-case name in plain letters.
_SPELLINGS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), sound)
    for pattern, sound in (
        (r"(ey|ie|ee|y)$", "i"),  # Hartley, Hartly
        (r"^kn", "n"),
        (r"^wr", "r"),
        (r"^wh", "w"),
        (r"ph", "f"),
        (r"c(?=[eiy])", "s"),
        (r"[cq]", "k"),  # Clark, Klark
        (r"x", "ks"),
        (r"z", "s"),
        (r"y", "i"),  # Smyth, Smith
        (r"(?<=.)h", ""),  # Jon, John; Sara, Sarah
        (r"(.)\1+", r"\1"),  # Philip, Phillip
        (r"(?<=..)e$", ""),  # Marlow, Marlowe
    )
)


def sounds_like(one: str, other: str) -> bool:
    """Whether the two full names have the same words, each spelled for the same sound."""
    sounds = _sounds(one)
    return bool(sounds) and sounds == _sounds(other)


def _sounds(name: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", name.casefold())
    words = [re.sub(r"[^a-z]", "", word) for word in re.split(r"[\s-]+", plain)]
    return [_sound(word) for word in words if word]


def _sound(word: str) -> str:
    for pattern, sound in _SPELLINGS:
        word = pattern.sub(sound, word)
    return word
