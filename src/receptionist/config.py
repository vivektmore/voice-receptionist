"""Application settings, read from environment variables (and a local .env file)."""

from decimal import Decimal
from typing import Annotated

from pydantic import Field, SecretStr, ValidationError, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from receptionist.phone_numbers import to_e164

MAX_CALL_SECONDS_CAP = 300
# Call Automation's own invitation timeout (the ring time) decides that the front desk did not
# answer. The app gives up on its own only this long after it, in case that word never comes.
HANDOFF_RING_GRACE_SECONDS = 5
# The time-limit handoff starts the longest a ring can take (the ring time and its grace) plus
# this many seconds before the end of the call: room to say the transfer line first and, if
# nobody answers, a closing line.
TIME_LIMIT_SLACK_SECONDS = 15
# The access key guards the app and the tokens derived from it, so it must be hard to guess.
MIN_ACCESS_KEY_LENGTH = 32


def time_limit_margin(handoff_ring_seconds: int) -> int:
    """How long before the end of the call the time-limit handoff starts."""
    return handoff_ring_seconds + HANDOFF_RING_GRACE_SECONDS + TIME_LIMIT_SLACK_SECONDS


class Settings(BaseSettings):
    """Every runtime setting; field names map to upper-case environment variables."""

    # Empty values (e.g. `ACS_PHONE_NUMBER=` in .env) mean "not set", so defaults apply.
    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    database_url: str
    access_key: SecretStr
    # Opens what a call saved to a tool that tests the receptionist (see `records`). Without it
    # that address is off.
    records_token: SecretStr | None = None

    acs_connection_string: SecretStr
    # The resource's id, which Call Automation names as the audience of the tokens it signs
    # its callbacks and media connections with. Without it no call is answered.
    acs_resource_id: str | None = None
    # The ACS identity the receptionist answers as. Without it each process makes its own;
    # set it when something else has to know the identity in advance, such as a test caller.
    acs_agent_identity: str | None = Field(default=None, pattern=r"^8:acs:[0-9A-Za-z_-]+$")
    # Phone calls are answered only to this number, and only from the allowed numbers: an
    # empty list lets no phone call through. Both are stored in E.164.
    acs_phone_number: str | None = None
    allowed_caller_numbers: Annotated[list[str], NoDecode] = []

    voice_live_endpoint: str
    voice_live_api_key: SecretStr
    voice_live_model: str
    voice_live_voice: str
    # Voice Live prices in US dollars per million tokens, for each call's cost. All three 0
    # (the default) means not priced: calls then record no cost.
    # Where the numbers come from: docs/adr/0002-model-and-voice-tier.md.
    voice_live_audio_input_usd_per_1m: Decimal = Field(default=Decimal("0"), ge=0)
    voice_live_audio_output_usd_per_1m: Decimal = Field(default=Decimal("0"), ge=0)
    voice_live_text_usd_per_1m: Decimal = Field(default=Decimal("0"), ge=0)

    # The ring time comes first so that `max_call_seconds` can be checked against it.
    handoff_ring_seconds: int = Field(default=20, gt=0)
    max_call_seconds: int = Field(default=MAX_CALL_SECONDS_CAP, gt=0, le=MAX_CALL_SECONDS_CAP)

    # Where call recordings are kept: a Blob Storage account's URL, reached with the app's
    # managed identity (no keys), and a container in it. Without the account calls are not
    # recorded.
    recording_storage_account_url: str | None = None
    recording_container: str = Field(default="recordings", min_length=3, max_length=63)
    public_base_url: str

    # Kill switch: true makes the receptionist answer no new calls, without a redeploy.
    automation_paused: bool = False
    # Requests per minute per client on the pages, tokens and MCP (not Event Grid or the health
    # checks). Behind Azure Container Apps ingress set TRUSTED_PROXY_HOPS=1; 0 ignores
    # X-Forwarded-For, so a client cannot spoof its rate-limit key.
    rate_limit_per_minute: int = Field(default=120, gt=0, le=10000)
    trusted_proxy_hops: int = Field(default=0, ge=0, le=5)

    @field_validator("access_key")
    @classmethod
    def _access_key_is_long_enough(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value().strip()) < MIN_ACCESS_KEY_LENGTH:
            raise ValueError(
                f"must be at least {MIN_ACCESS_KEY_LENGTH} characters; generate one with "
                'python -c "import secrets; print(secrets.token_urlsafe(32))"'
            )
        return value

    @field_validator("records_token")
    @classmethod
    def _records_token_is_a_strong_key_of_its_own(
        cls, value: SecretStr | None, info: ValidationInfo
    ) -> SecretStr | None:
        if value is None:
            return None
        if len(value.get_secret_value().strip()) < MIN_ACCESS_KEY_LENGTH:
            raise ValueError(f"must be at least {MIN_ACCESS_KEY_LENGTH} characters")
        if value == info.data.get("access_key"):
            raise ValueError("must not be the same as ACCESS_KEY")
        return value

    @field_validator("allowed_caller_numbers", mode="before")
    @classmethod
    def _split_comma_separated(cls, value: object) -> object:
        # Env vars hold a plain comma-separated list rather than JSON.
        if isinstance(value, str):
            return [number.strip() for number in value.split(",") if number.strip()]
        return value

    @field_validator("acs_phone_number")
    @classmethod
    def _clinic_number_in_e164(cls, value: str | None) -> str | None:
        return None if value is None else _e164(value)

    @field_validator("allowed_caller_numbers")
    @classmethod
    def _allowed_numbers_in_e164(cls, value: list[str]) -> list[str]:
        return [_e164(number) for number in value]

    @field_validator("max_call_seconds")
    @classmethod
    def _leaves_room_for_the_time_limit_handoff(cls, value: int, info: ValidationInfo) -> int:
        ring_seconds = info.data.get("handoff_ring_seconds")
        if ring_seconds is not None and value <= time_limit_margin(ring_seconds):
            raise ValueError(
                f"must be more than {time_limit_margin(ring_seconds)} s: the time-limit "
                f"handoff starts HANDOFF_RING_SECONDS + "
                f"{HANDOFF_RING_GRACE_SECONDS + TIME_LIMIT_SLACK_SECONDS} s before the end of "
                "the call"
            )
        return value


def _e164(raw: str) -> str:
    number = to_e164(raw)
    if number is None:
        raise ValueError("expected a phone number in E.164 form, such as +12125550100")
    return number


def load_settings() -> Settings:
    """Load settings, exiting with a message naming any missing or invalid variable."""
    try:
        return Settings()
    except ValidationError as exc:
        raise SystemExit(_describe_errors(exc)) from None


def _describe_errors(exc: ValidationError) -> str:
    missing: list[str] = []
    invalid: list[str] = []
    for error in exc.errors():
        name = str(error["loc"][0]).upper()
        if error["type"] == "missing":
            missing.append(name)
        else:
            invalid.append(f"Invalid environment variable: {name} ({error['msg']})")
    lines: list[str] = []
    if len(missing) == 1:
        lines.append(f"Missing required environment variable: {missing[0]}")
    elif missing:
        lines.append(f"Missing required environment variables: {', '.join(missing)}")
    return "\n".join(lines + invalid)
