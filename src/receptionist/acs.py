"""The Azure Communication Services boundary: what ACS sends us, and what we ask of it.

- Event Grid events (`IncomingCall`, `RecordingFileStatusUpdated`) and Call Automation
  callbacks (CloudEvents such as `CallConnected`), parsed into small typed values.
- The tokens Call Automation signs its callbacks and media connections with (RS256, issuer
  `ISSUER`, audience: the ACS resource id), checked against its published keys.
- The media WebSocket's JSON messages: caller audio in, agent audio and `StopAudio` out.
- `CallControl` (answer, reject, hang up or leave, ring someone in, record, fetch and
  delete a recording's files) and
  `IdentityIssuer` (ACS identities and VoIP tokens for the call page and the front desk),
  with implementations over the official SDKs.

Everything the rest of the app uses is typed here; the SDKs stay behind these classes.
"""

import base64
import binascii
import json
import logging
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import anyio
import jwt
from azure.communication.callautomation import (
    AudioFormat,
    CallRejectReason,
    CommunicationUserIdentifier,
    MediaStreamingAudioChannelType,
    MediaStreamingContentType,
    MediaStreamingOptions,
    RecordingChannel,
    RecordingContent,
    RecordingFormat,
    StreamingTransportType,
)
from azure.communication.callautomation.aio import CallAutomationClient
from azure.communication.identity import CommunicationTokenScope
from azure.communication.identity import CommunicationUserIdentifier as IdentityUser
from azure.communication.identity.aio import CommunicationIdentityClient
from azure.core.pipeline.transport import AsyncHttpTransport
from azure.core.rest import AsyncHttpResponse, HttpRequest
from pydantic import SecretStr

logger = logging.getLogger(__name__)

# The HTTP sender the SDK clients use; tests hand in one that answers locally.
type Transport = AsyncHttpTransport[HttpRequest, AsyncHttpResponse]

# --- Event types --------------------------------------------------------------------------

SUBSCRIPTION_VALIDATION = "Microsoft.EventGrid.SubscriptionValidationEvent"
INCOMING_CALL = "Microsoft.Communication.IncomingCall"
RECORDING_FILE_STATUS_UPDATED = "Microsoft.Communication.RecordingFileStatusUpdated"
CALLBACK_PREFIX = "Microsoft.Communication."

# --- Call Automation's signed tokens ------------------------------------------------------

ISSUER = "https://acscallautomation.communication.azure.com"
JWKS_URL = "https://acscallautomation.communication.azure.com/calling/keys"
ALGORITHMS = ["RS256"]

# --- Caller identities --------------------------------------------------------------------

VOIP_TOKEN_LIFETIME = timedelta(hours=1)  # the shortest ACS allows
# Server call ids are base64 text and may hold "/", so the id runs up to `/recordingId/`.
RECORDING_FILE_STATUS_SUBJECT = re.compile(
    r"/recording/call/[^/]+/serverCallId/(?P<server_call_id>.+)/recordingId/(?P<recording_id>[^/]+)"
)


# --- Events -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Party:
    """One end of a call: an ACS identity (raw id `8:...`) or a phone number (`4:+...`)."""

    raw_id: str
    phone_number: str | None

    @property
    def is_phone(self) -> bool:
        return self.phone_number is not None or self.raw_id.startswith("4:")


@dataclass(frozen=True, slots=True)
class IncomingCall:
    to: Party
    caller: Party
    incoming_call_context: str
    server_call_id: str | None
    correlation_id: str | None = None


@dataclass(frozen=True, slots=True)
class RecordingReady:
    """A recording's files are ready in Call Automation's own storage, to fetch and then
    delete through `CallControl`. `call_id` is ours, when this process answered the call; the
    locations are links to the recorded audio, so they are never logged."""

    call_id: int | None
    server_call_id: str
    recording_id: str
    content_locations: list[str]
    metadata_locations: list[str]
    duration_ms: int | None
    delete_locations: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CallbackEvent:
    """A Call Automation callback, such as `CallConnected` (the type without its
    `Microsoft.Communication.` prefix). `data` is the event's own payload."""

    type: str
    call_connection_id: str | None
    server_call_id: str | None
    data: Mapping[str, Any]


class EventError(ValueError):
    """An event body that is not what ACS sends."""


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _party(value: object) -> Party:
    if not isinstance(value, Mapping):
        raise EventError("a call party is missing")
    raw_id = _text(value.get("rawId"))
    if raw_id is None:
        raise EventError("a call party has no raw id")
    phone = value.get("phoneNumber")
    number = _text(phone.get("value")) if isinstance(phone, Mapping) else None
    if number is None and (value.get("kind") == "phoneNumber" or raw_id.startswith("4:")):
        number = raw_id.removeprefix("4:")
    return Party(raw_id=raw_id, phone_number=number)


def parse_incoming_call(data: Mapping[str, Any]) -> IncomingCall:
    context = _text(data.get("incomingCallContext"))
    if context is None:
        raise EventError("an incoming call has no context")
    return IncomingCall(
        to=_party(data.get("to")),
        caller=_party(data.get("from")),
        incoming_call_context=context,
        server_call_id=_text(data.get("serverCallId")),
        correlation_id=_text(data.get("correlationId")),
    )


def _chunk_index(chunk: Mapping[str, Any]) -> int:
    index = chunk.get("index")
    return index if isinstance(index, int) else 0


def parse_recording_ready(
    subject: str, data: Mapping[str, Any], call_ids: Mapping[str, int]
) -> RecordingReady:
    """`call_ids` maps the server call ids this process answered to our call ids."""
    match = RECORDING_FILE_STATUS_SUBJECT.fullmatch(subject)
    if match is None:
        raise EventError("a recording event has an unexpected subject")
    storage = data.get("recordingStorageInfo")
    chunks = storage.get("recordingChunks") if isinstance(storage, Mapping) else None
    if not isinstance(chunks, list):
        raise EventError("a recording event lists no files")
    ordered = sorted(
        (chunk for chunk in chunks if isinstance(chunk, Mapping)),
        key=_chunk_index,
    )
    duration = data.get("recordingDurationMs")
    server_call_id = match["server_call_id"]
    return RecordingReady(
        call_id=call_ids.get(server_call_id),
        server_call_id=server_call_id,
        recording_id=match["recording_id"],
        content_locations=[
            location for chunk in ordered if (location := _text(chunk.get("contentLocation")))
        ],
        metadata_locations=[
            location for chunk in ordered if (location := _text(chunk.get("metadataLocation")))
        ],
        duration_ms=duration if isinstance(duration, int) else None,
        delete_locations=[
            location for chunk in ordered if (location := _text(chunk.get("deleteLocation")))
        ],
    )


def parse_callback(event: Mapping[str, Any]) -> CallbackEvent | None:
    """A callback CloudEvent, or None for anything that is not one."""
    kind = _text(event.get("type"))
    data = event.get("data")
    if kind is None or not kind.startswith(CALLBACK_PREFIX) or not isinstance(data, Mapping):
        return None
    return CallbackEvent(
        type=kind.removeprefix(CALLBACK_PREFIX),
        call_connection_id=_text(data.get("callConnectionId")),
        server_call_id=_text(data.get("serverCallId")),
        data=data,
    )


# --- Signed tokens ------------------------------------------------------------------------


class SigningKeys(Protocol):
    """The published key that signed `token` (blocking: it may fetch the key set)."""

    def __call__(self, token: str) -> jwt.PyJWK: ...


def published_signing_keys(url: str = JWKS_URL) -> SigningKeys:
    """Call Automation's published keys, fetched on first use and cached."""
    client = jwt.PyJWKClient(url, cache_keys=True)
    return client.get_signing_key_from_jwt


class AcsTokenVerifier:
    """Checks `Authorization: Bearer <token>` on callbacks and media connections: signed by
    Call Automation (RS256), for our resource (`audience`), not expired. Without an audience
    nothing passes."""

    def __init__(self, audience: str | None, keys: SigningKeys | None = None) -> None:
        self._audience = audience
        self._keys = keys or published_signing_keys()

    async def verify(self, authorization: str | None) -> bool:
        if not self._audience or not authorization:
            return False
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return False
        try:
            key = await anyio.to_thread.run_sync(self._keys, token)
            jwt.decode(
                token,
                key,
                algorithms=ALGORITHMS,
                issuer=ISSUER,
                audience=self._audience,
                options={"require": ["exp", "iss", "aud"]},
            )
        except jwt.InvalidAudienceError:
            # The signature checked out (it is checked first), so the audience Call Automation
            # uses is shown: it is no secret, and it is the value ACS_RESOURCE_ID needs.
            logger.warning(
                "Refused a Call Automation token: received audience %r, but ACS_RESOURCE_ID is %r",
                _audience_of(token),
                self._audience,
            )
            return False
        except jwt.PyJWTError as exc:
            logger.warning("Refused a Call Automation token: %s", type(exc).__name__)
            return False
        return True


def _audience_of(token: str) -> object:
    claims = jwt.decode(token, options={"verify_signature": False})
    return claims.get("aud")


# --- Media WebSocket messages -------------------------------------------------------------

STOP_AUDIO_MESSAGE = json.dumps({"Kind": "StopAudio", "AudioData": None, "StopAudio": {}})
# One media message carries 20 ms of PCM16 at 24 kHz mono.
SILENT_FRAME_BYTES = 960


def caller_audio(message: str) -> bytes | None:
    """The PCM16 in an `AudioData` message; None for metadata, DTMF and anything that cannot
    be read. Silence is passed on too, because Voice Live's turn detection ends a turn on the
    silence after speech: as sent when the frame carries audio, else as 20 ms of zeros."""
    try:
        parsed = json.loads(message)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or parsed.get("kind") != "AudioData":
        return None
    audio = parsed.get("audioData")
    if not isinstance(audio, dict):
        return None
    silent = audio.get("silent") is True
    data = audio.get("data")
    pcm16 = None
    if isinstance(data, str):
        try:
            pcm16 = base64.b64decode(data, validate=True) or None
        except binascii.Error:
            pcm16 = None
    if pcm16 is None and silent:
        return bytes(SILENT_FRAME_BYTES)
    return pcm16


def outbound_audio_message(pcm16: bytes) -> str:
    """Agent audio to play into the call, in the documented outbound shape."""
    return json.dumps(
        {
            "Kind": "AudioData",
            "AudioData": {"Data": base64.b64encode(pcm16).decode()},
            "StopAudio": None,
        }
    )


# --- Call control -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AnsweredCall:
    call_connection_id: str
    server_call_id: str | None


class CallControl(Protocol):
    async def answer(
        self,
        incoming_call_context: str,
        *,
        callback_url: str,
        media_url: str,
        operation_context: str,
    ) -> AnsweredCall:
        """Answer, streaming mixed PCM16 24 kHz mono audio both ways over `media_url`."""
        ...

    async def reject(self, incoming_call_context: str) -> None: ...

    async def hang_up(self, call_connection_id: str) -> None:
        """End the call for everyone on it."""
        ...

    async def leave(self, call_connection_id: str) -> None:
        """Take this app off a call that has others on it; they stay connected."""
        ...

    async def add_participant(
        self,
        call_connection_id: str,
        target_raw_id: str,
        *,
        invitation_timeout: int,
        operation_context: str,
    ) -> str:
        """Ring an ACS identity into the call for at most `invitation_timeout` seconds;
        returns the invitation id. `AddParticipantSucceeded` or `AddParticipantFailed` follows
        on the call's callback address, carrying `operation_context`."""
        ...

    async def cancel_add_participant(
        self, call_connection_id: str, invitation_id: str, *, operation_context: str
    ) -> None:
        """Stop ringing; `CancelAddParticipantSucceeded` or, if it was already answered,
        `CancelAddParticipantFailed` follows."""
        ...

    async def remove_participant(
        self, call_connection_id: str, target_raw_id: str, *, operation_context: str
    ) -> None: ...

    async def start_recording(self, server_call_id: str, *, callback_url: str) -> str:
        """Record the call's mixed audio as MP3, kept by Call Automation until the app has
        copied it; returns the recording id. `RecordingFileStatusUpdated` says when the
        file is ready."""
        ...

    def download_recording(self, location: str) -> AsyncIterator[bytes]:
        """The bytes of a recording file, from a location `RecordingFileStatusUpdated`
        gave."""
        ...

    async def delete_recording(self, location: str) -> None:
        """Delete a recording from Call Automation's storage, by its delete location."""
        ...

    async def aclose(self) -> None: ...


def media_streaming(media_url: str) -> MediaStreamingOptions:
    return MediaStreamingOptions(
        transport_url=media_url,
        transport_type=StreamingTransportType.WEBSOCKET,
        content_type=MediaStreamingContentType.AUDIO,
        audio_channel_type=MediaStreamingAudioChannelType.MIXED,
        start_media_streaming=True,
        enable_bidirectional=True,
        audio_format=AudioFormat.PCM24_K_MONO,
    )


class SdkCallControl:
    """`CallControl` over the Call Automation SDK. The client is made on first use."""

    def __init__(self, connection_string: SecretStr, *, transport: Transport | None = None) -> None:
        self._connection_string = connection_string
        self._transport = transport
        self._client: CallAutomationClient | None = None

    def _calls(self) -> CallAutomationClient:
        if self._client is None:
            options: dict[str, Any] = (
                {} if self._transport is None else {"transport": self._transport}
            )
            self._client = CallAutomationClient.from_connection_string(
                self._connection_string.get_secret_value(), **options
            )
        return self._client

    async def answer(
        self,
        incoming_call_context: str,
        *,
        callback_url: str,
        media_url: str,
        operation_context: str,
    ) -> AnsweredCall:
        properties = await self._calls().answer_call(
            incoming_call_context,
            callback_url,
            operation_context=operation_context,
            media_streaming=media_streaming(media_url),
        )
        if not properties.call_connection_id:
            raise RuntimeError("Call Automation answered without a call connection id.")
        return AnsweredCall(
            call_connection_id=properties.call_connection_id,
            server_call_id=properties.server_call_id,
        )

    async def reject(self, incoming_call_context: str) -> None:
        await self._calls().reject_call(
            incoming_call_context, call_reject_reason=CallRejectReason.FORBIDDEN
        )

    async def hang_up(self, call_connection_id: str) -> None:
        connection = self._calls().get_call_connection(call_connection_id)
        await connection.hang_up(is_for_everyone=True)

    async def leave(self, call_connection_id: str) -> None:
        connection = self._calls().get_call_connection(call_connection_id)
        await connection.hang_up(is_for_everyone=False)

    async def add_participant(
        self,
        call_connection_id: str,
        target_raw_id: str,
        *,
        invitation_timeout: int,
        operation_context: str,
    ) -> str:
        connection = self._calls().get_call_connection(call_connection_id)
        result = await connection.add_participant(
            CommunicationUserIdentifier(target_raw_id),
            invitation_timeout=invitation_timeout,
            operation_context=operation_context,
        )
        if not result.invitation_id:
            raise RuntimeError("Call Automation rang without an invitation id.")
        return result.invitation_id

    async def cancel_add_participant(
        self, call_connection_id: str, invitation_id: str, *, operation_context: str
    ) -> None:
        connection = self._calls().get_call_connection(call_connection_id)
        await connection.cancel_add_participant_operation(
            invitation_id, operation_context=operation_context
        )

    async def remove_participant(
        self, call_connection_id: str, target_raw_id: str, *, operation_context: str
    ) -> None:
        connection = self._calls().get_call_connection(call_connection_id)
        await connection.remove_participant(
            CommunicationUserIdentifier(target_raw_id), operation_context=operation_context
        )

    async def start_recording(self, server_call_id: str, *, callback_url: str) -> str:
        properties = await self._calls().start_recording(
            server_call_id=server_call_id,
            recording_state_callback_url=callback_url,
            recording_content_type=RecordingContent.AUDIO,
            recording_channel_type=RecordingChannel.MIXED,
            recording_format_type=RecordingFormat.MP3,
        )
        return str(properties.recording_id)

    async def download_recording(self, location: str) -> AsyncIterator[bytes]:
        # The SDK types its result as the bytes, but hands back the streamed HTTP response.
        response: Any = await self._calls().download_recording(location)
        try:
            async for chunk in response.iter_bytes():
                yield chunk
        finally:
            await response.close()

    async def delete_recording(self, location: str) -> None:
        await self._calls().delete_recording(location)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()


# --- Identities for the call page ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CallerCredentials:
    """A new ACS identity and its VoIP token, for one visit to the call page."""

    user_id: str
    token: str
    expires_on: datetime


class IdentityIssuer(Protocol):
    async def caller(self) -> CallerCredentials: ...

    async def agent(self) -> str:
        """A new identity for the agent: the target the call page calls."""
        ...

    async def create_identity(self) -> str:
        """A new identity, kept by the caller (the front desk's)."""
        ...

    async def token_for(self, user_id: str) -> CallerCredentials:
        """A VoIP token for an identity made earlier."""
        ...

    async def aclose(self) -> None: ...


class SdkIdentityIssuer:
    """`IdentityIssuer` over the ACS Identity SDK. The client is made on first use."""

    def __init__(self, connection_string: SecretStr, *, transport: Transport | None = None) -> None:
        self._connection_string = connection_string
        self._transport = transport
        self._client: CommunicationIdentityClient | None = None

    def _identities(self) -> CommunicationIdentityClient:
        if self._client is None:
            options: dict[str, Any] = (
                {} if self._transport is None else {"transport": self._transport}
            )
            self._client = CommunicationIdentityClient.from_connection_string(
                self._connection_string.get_secret_value(), **options
            )
        return self._client

    async def caller(self) -> CallerCredentials:
        user, token = await self._identities().create_user_and_token(
            [CommunicationTokenScope.VOIP], token_expires_in=VOIP_TOKEN_LIFETIME
        )
        return CallerCredentials(
            user_id=user.raw_id, token=token.token, expires_on=_expiry(token.expires_on)
        )

    async def agent(self) -> str:
        return await self.create_identity()

    async def create_identity(self) -> str:
        user = await self._identities().create_user()
        return user.raw_id

    async def token_for(self, user_id: str) -> CallerCredentials:
        token = await self._identities().get_token(
            IdentityUser(user_id),
            [CommunicationTokenScope.VOIP],
            token_expires_in=VOIP_TOKEN_LIFETIME,
        )
        return CallerCredentials(
            user_id=user_id, token=token.token, expires_on=_expiry(token.expires_on)
        )

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()


_LONG_FRACTION = re.compile(r"(\.\d{6})\d+")


def _expiry(value: object) -> datetime:
    """The SDK types a token's expiry as epoch seconds, but hands back the service's ISO 8601
    text (whose fractions of a second may run past microseconds)."""
    if isinstance(value, int):
        return datetime.fromtimestamp(value, tz=UTC)
    if isinstance(value, str):
        return datetime.fromisoformat(_LONG_FRACTION.sub(r"\1", value)).astimezone(UTC)
    raise TypeError("a token expiry that is neither text nor epoch seconds")


# --- Helpers for callers of this module ---------------------------------------------------


def events_of(body: object) -> Sequence[Mapping[str, Any]]:
    """The events in a delivery: Event Grid and Call Automation both send a JSON array."""
    if not isinstance(body, list):
        raise EventError("expected a JSON array of events")
    return [event for event in body if isinstance(event, Mapping)]
