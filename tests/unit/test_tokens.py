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


def test_call_tokens_of_each_kind_are_bound_to_their_call() -> None:
    media = tokens.issue(KEY, "media", "media", 3, LIFETIME, NOW)
    callback = tokens.issue(KEY, "callback", "callback", 3, LIFETIME, NOW)

    assert tokens.is_valid(KEY, media, "media", "media", 3, NOW)
    assert not tokens.is_valid(KEY, media, "media", "media", 4, NOW)
    assert not tokens.is_valid(KEY, media, "callback", "media", 3, NOW)
    assert not tokens.is_valid(KEY, callback, "media", "callback", 3, NOW)


def test_the_webhook_secret_is_derived_from_the_key_and_never_is_the_key() -> None:
    secret = tokens.webhook_secret(KEY)

    assert secret == tokens.webhook_secret(SecretStr("test-access-key"))
    assert secret != tokens.webhook_secret(SecretStr("another-key"))
    assert KEY.get_secret_value() not in secret
    assert tokens.is_webhook_secret(KEY, secret)
    assert not tokens.is_webhook_secret(KEY, "")
    assert not tokens.is_webhook_secret(KEY, KEY.get_secret_value())


def test_no_webhook_secret_matches_an_empty_key() -> None:
    blank = SecretStr(" ")

    assert not tokens.is_webhook_secret(blank, tokens.webhook_secret(blank))
