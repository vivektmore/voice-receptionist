from decimal import Decimal
from pathlib import Path

import pytest

from receptionist.config import Settings, load_settings

REQUIRED_ACCESS_KEY = "test-access-key-test-access-key-test"  # the one in conftest.py


def test_load_settings_names_missing_variable(full_env: pytest.MonkeyPatch) -> None:
    full_env.delenv("DATABASE_URL")

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    assert str(exc_info.value) == "Missing required environment variable: DATABASE_URL"


def test_load_settings_names_every_missing_variable(full_env: pytest.MonkeyPatch) -> None:
    full_env.delenv("DATABASE_URL")
    full_env.delenv("ACCESS_KEY")

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert message.startswith("Missing required environment variables:")
    assert "DATABASE_URL" in message
    assert "ACCESS_KEY" in message


def test_load_settings_names_invalid_variable(full_env: pytest.MonkeyPatch) -> None:
    full_env.setenv("MAX_CALL_SECONDS", "five minutes")

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    assert "Invalid environment variable: MAX_CALL_SECONDS" in str(exc_info.value)


@pytest.mark.parametrize("key", ["change-me", " " * 40, "k" * 31])
def test_a_short_access_key_stops_the_app_with_a_clear_message(
    full_env: pytest.MonkeyPatch, key: str
) -> None:
    full_env.setenv("ACCESS_KEY", key)

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "Invalid environment variable: ACCESS_KEY" in message
    assert "at least 32 characters" in message
    assert "secrets.token_urlsafe(32)" in message
    assert key.strip() == "" or key not in message  # the value itself is never shown


def test_a_32_character_access_key_is_enough(full_env: pytest.MonkeyPatch) -> None:
    full_env.setenv("ACCESS_KEY", "k" * 32)

    assert load_settings().access_key.get_secret_value() == "k" * 32


def test_max_call_seconds_cannot_exceed_five_minutes(full_env: pytest.MonkeyPatch) -> None:
    full_env.setenv("MAX_CALL_SECONDS", "301")

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    assert "MAX_CALL_SECONDS" in str(exc_info.value)


@pytest.mark.parametrize(
    ("max_call_seconds", "ring_seconds"), [("40", "20"), ("20", "20"), ("65", "45")]
)
def test_max_call_seconds_must_leave_room_for_the_time_limit_handoff(
    full_env: pytest.MonkeyPatch, max_call_seconds: str, ring_seconds: str
) -> None:
    full_env.setenv("MAX_CALL_SECONDS", max_call_seconds)
    full_env.setenv("HANDOFF_RING_SECONDS", ring_seconds)

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "Invalid environment variable: MAX_CALL_SECONDS" in message
    assert "HANDOFF_RING_SECONDS" in message


def test_the_shortest_call_that_fits_the_time_limit_handoff(
    full_env: pytest.MonkeyPatch,
) -> None:
    full_env.setenv("MAX_CALL_SECONDS", "41")

    assert load_settings().max_call_seconds == 41


def test_an_invalid_ring_time_is_reported_on_its_own(full_env: pytest.MonkeyPatch) -> None:
    full_env.setenv("HANDOFF_RING_SECONDS", "0")

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    assert str(exc_info.value).startswith("Invalid environment variable: HANDOFF_RING_SECONDS")


def test_load_settings_reads_environment(full_env: pytest.MonkeyPatch) -> None:
    settings = load_settings()

    assert settings.public_base_url == "https://receptionist.example.com"
    assert settings.access_key.get_secret_value() == "test-access-key-test-access-key-test"
    assert settings.max_call_seconds == 300
    assert settings.handoff_ring_seconds == 20
    assert settings.acs_phone_number is None
    assert settings.recording_storage_account_url is None
    assert settings.recording_container == "recordings"
    assert settings.allowed_caller_numbers == []


def test_allowed_caller_numbers_parsed_from_comma_separated_env(
    full_env: pytest.MonkeyPatch,
) -> None:
    full_env.setenv("ALLOWED_CALLER_NUMBERS", "+1-212-555-0142, +1-212-555-0143,")

    settings = load_settings()

    # Stored in E.164, the form incoming calls are compared in.
    assert settings.allowed_caller_numbers == ["+12125550142", "+12125550143"]


def test_empty_allowed_caller_numbers_means_an_empty_allow_list(
    full_env: pytest.MonkeyPatch,
) -> None:
    full_env.setenv("ALLOWED_CALLER_NUMBERS", "")

    assert load_settings().allowed_caller_numbers == []


def test_the_clinic_number_is_stored_in_e164(full_env: pytest.MonkeyPatch) -> None:
    full_env.setenv("ACS_PHONE_NUMBER", "+1 (212) 555-0100")

    assert load_settings().acs_phone_number == "+12125550100"


@pytest.mark.parametrize(
    ("name", "value"),
    [("ACS_PHONE_NUMBER", "555-0100"), ("ALLOWED_CALLER_NUMBERS", "+12125550142, 555-0143")],
)
def test_a_number_that_is_not_e164_is_rejected(
    full_env: pytest.MonkeyPatch, name: str, value: str
) -> None:
    full_env.setenv(name, value)

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    assert f"Invalid environment variable: {name}" in str(exc_info.value)


def test_the_callback_audience_is_read_and_optional(full_env: pytest.MonkeyPatch) -> None:
    assert load_settings().acs_resource_id is None

    full_env.setenv("ACS_RESOURCE_ID", "/subscriptions/example/resourceGroups/example")

    assert load_settings().acs_resource_id == "/subscriptions/example/resourceGroups/example"


def test_secrets_not_in_repr(settings: Settings) -> None:
    assert "secret" not in repr(settings)
    assert "secret" not in str(settings)


def test_empty_values_in_dotenv_fall_back_to_defaults(
    clean_env: pytest.MonkeyPatch, required_env: dict[str, str]
) -> None:
    lines = [f"{name}={value}" for name, value in required_env.items()]
    lines += ["ACS_PHONE_NUMBER=", "RECORDING_STORAGE_ACCOUNT_URL=", "MAX_CALL_SECONDS="]
    Path(".env").write_text("\n".join(lines) + "\n")

    settings = load_settings()

    assert settings.database_url == required_env["DATABASE_URL"]
    assert settings.acs_phone_number is None
    assert settings.recording_storage_account_url is None
    assert settings.max_call_seconds == 300


def test_empty_required_variable_counts_as_missing(full_env: pytest.MonkeyPatch) -> None:
    full_env.setenv("PUBLIC_BASE_URL", "")

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    assert str(exc_info.value) == "Missing required environment variable: PUBLIC_BASE_URL"


def test_voice_live_prices_default_to_zero_and_read_exact_decimals(
    full_env: pytest.MonkeyPatch,
) -> None:
    assert load_settings().voice_live_text_usd_per_1m == Decimal("0")

    full_env.setenv("VOICE_LIVE_AUDIO_INPUT_USD_PER_1M", "11.10")
    full_env.setenv("VOICE_LIVE_AUDIO_OUTPUT_USD_PER_1M", "22")
    full_env.setenv("VOICE_LIVE_TEXT_USD_PER_1M", "0.66")

    settings = load_settings()

    assert settings.voice_live_audio_input_usd_per_1m == Decimal("11.10")
    assert settings.voice_live_audio_output_usd_per_1m == Decimal("22")
    assert settings.voice_live_text_usd_per_1m == Decimal("0.66")


def test_negative_price_is_rejected(full_env: pytest.MonkeyPatch) -> None:
    full_env.setenv("VOICE_LIVE_TEXT_USD_PER_1M", "-1")

    with pytest.raises(SystemExit) as exc_info:
        load_settings()

    assert "VOICE_LIVE_TEXT_USD_PER_1M" in str(exc_info.value)


def test_the_agent_identity_and_the_records_token_are_optional(
    full_env: pytest.MonkeyPatch,
) -> None:
    settings = load_settings()

    assert settings.acs_agent_identity is None
    assert settings.records_token is None


@pytest.mark.parametrize("identity", ["4:+12125550100", "someone", "8:acs:", "8:acs:a b"])
def test_an_agent_identity_that_is_not_one_stops_the_app(
    full_env: pytest.MonkeyPatch, identity: str
) -> None:
    full_env.setenv("ACS_AGENT_IDENTITY", identity)

    with pytest.raises(SystemExit, match="Invalid environment variable: ACS_AGENT_IDENTITY"):
        load_settings()


def test_the_records_token_must_be_long_and_not_the_access_key(
    full_env: pytest.MonkeyPatch,
) -> None:
    for token in ("k" * 31, REQUIRED_ACCESS_KEY):
        full_env.setenv("RECORDS_TOKEN", token)
        with pytest.raises(SystemExit) as exc_info:
            load_settings()
        assert "Invalid environment variable: RECORDS_TOKEN" in str(exc_info.value)
        assert token not in str(exc_info.value)
