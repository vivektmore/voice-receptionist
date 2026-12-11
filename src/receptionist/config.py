"""Application settings, read from environment variables (and a local .env file)."""

from decimal import Decimal
from typing import Annotated

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MAX_CALL_SECONDS_CAP = 300


class Settings(BaseSettings):
    """Every runtime setting; field names map to upper-case environment variables."""

    # Empty values (e.g. `ACS_PHONE_NUMBER=` in .env) mean "not set", so defaults apply.
    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    database_url: str
    access_key: SecretStr

    acs_connection_string: SecretStr
    acs_phone_number: str | None = None
    allowed_caller_numbers: Annotated[list[str], NoDecode] = []

    voice_live_endpoint: str
    voice_live_api_key: SecretStr
    voice_live_model: str
    voice_live_voice: str
    # Voice Live prices in US dollars per million tokens, for each call's cost; 0 until set.
    # Where the numbers come from: docs/adr/0002-model-and-voice-tier.md.
    voice_live_audio_input_usd_per_1m: Decimal = Field(default=Decimal("0"), ge=0)
    voice_live_audio_output_usd_per_1m: Decimal = Field(default=Decimal("0"), ge=0)
    voice_live_text_usd_per_1m: Decimal = Field(default=Decimal("0"), ge=0)

    max_call_seconds: int = Field(default=MAX_CALL_SECONDS_CAP, gt=0, le=MAX_CALL_SECONDS_CAP)
    handoff_ring_seconds: int = Field(default=20, gt=0)

    recording_container_url: str | None = None
    public_base_url: str

    @field_validator("allowed_caller_numbers", mode="before")
    @classmethod
    def _split_comma_separated(cls, value: object) -> object:
        # Env vars hold a plain comma-separated list rather than JSON.
        if isinstance(value, str):
            return [number.strip() for number in value.split(",") if number.strip()]
        return value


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
