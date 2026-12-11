"""Phone numbers compared in E.164."""

import pytest

from receptionist.phone_numbers import to_e164


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+12125550142", "+12125550142"),
        ("+1-212-555-0142", "+12125550142"),
        ("+1 (212) 555-0142", "+12125550142"),
        (" +1.212.555.0142 ", "+12125550142"),
        ("+442079460018", "+442079460018"),
    ],
)
def test_numbers_are_written_in_e164(raw: str, expected: str) -> None:
    assert to_e164(raw) == expected


@pytest.mark.parametrize(
    "raw", ["", "2125550142", "+0123456789", "+1 212 555 01x2", "+123", "+1234567890123456"]
)
def test_anything_else_is_not_a_number(raw: str) -> None:
    assert to_e164(raw) is None
