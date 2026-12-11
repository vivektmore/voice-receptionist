"""Signed, expiring tokens: one kind is never accepted as another."""

from datetime import UTC, datetime, timedelta

from pydantic import SecretStr

from receptionist import tokens

KEY = SecretStr("test-access-key")
NOW = datetime(2027, 1, 4, 14, 0, tzinfo=UTC)
LIFETIME = timedelta(minutes=10)


def test_token_is_valid_for_its_purpose_subject_and_call_until_it_expires() -> None:
    token = tokens.issue(KEY, "identity", "7", 3, LIFETIME, NOW)

    assert tokens.is_valid(KEY, token, "identity", "7", 3, NOW + LIFETIME - timedelta(seconds=1))
    assert not tokens.is_valid(KEY, token, "identity", "7", 3, NOW + LIFETIME)
    assert not tokens.is_valid(KEY, token, "identity", "8", 3, NOW)
    assert not tokens.is_valid(KEY, token, "identity", "7", None, NOW)
    assert not tokens.is_valid(SecretStr("another-key"), token, "identity", "7", 3, NOW)


def test_token_of_one_purpose_is_not_valid_for_another() -> None:
    token = tokens.issue(KEY, "confirm", "7", 3, LIFETIME, NOW)

    assert not tokens.is_valid(KEY, token, "identity", "7", 3, NOW)
