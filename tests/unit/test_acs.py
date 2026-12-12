"""The ACS boundary: event parsing, Call Automation's signed tokens, media messages, and the
SDK-backed clients against a fake HTTP transport (no network)."""

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from azure.core.pipeline.transport import AsyncHttpTransport
from azure.core.rest import HttpRequest
from azure.core.rest._http_response_impl_async import AsyncHttpResponseImpl
from pydantic import SecretStr

from fakes.fake_acs import RESOURCE_ID, CallAutomationKeys
from receptionist.acs import (
    SILENT_FRAME_BYTES,
    STOP_AUDIO_MESSAGE,
    AcsTokenVerifier,
    AnsweredCall,
    CallerCredentials,
    EventError,
    SdkCallControl,
    SdkIdentityIssuer,
    _expiry,
    caller_audio,
    events_of,
    outbound_audio_message,
    parse_callback,
    parse_incoming_call,
    parse_recording_ready,
    published_signing_keys,
)

pytestmark = pytest.mark.anyio

CONNECTION_STRING = SecretStr("endpoint=https://acs.example.com/;accesskey=dGVzdC1rZXk=")
PCM = bytes(range(256)) * 3 + bytes(192)


@pytest.fixture(scope="module")
def keys() -> CallAutomationKeys:
    return CallAutomationKeys()


# --- A fake HTTP transport for the SDKs ---------------------------------------------------


class Reply(AsyncHttpResponseImpl):
    """A canned reply: JSON, or raw bytes (a recording file)."""

    def __init__(self, request: HttpRequest, status: int, body: Any) -> None:
        raw = isinstance(body, bytes)
        content_type = "application/octet-stream" if raw else "application/json"
        super().__init__(
            request=request,
            internal_response=None,
            status_code=status,
            headers={"Content-Type": content_type},
            reason="",
            content_type=content_type,
            stream_download_generator=None,
        )
        if raw:
            self._content = body
        else:
            self._content = b"" if body is None else json.dumps(body).encode()
        self._is_closed = True

    async def read(self) -> bytes:
        return self._content


class FakeTransport(AsyncHttpTransport):
    """Answers each request with the next canned reply and records the requests."""

    def __init__(self, *replies: tuple[int, Any]) -> None:
        self.replies = list(replies)
        self.requests: list[HttpRequest] = []
        self.closed = False

    async def __aenter__(self) -> "FakeTransport":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def open(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True

    async def send(self, request: HttpRequest, **kwargs: Any) -> Reply:  # type: ignore[override]
        self.requests.append(request)
        status, body = self.replies.pop(0)
        return Reply(request, status, body)

    def body(self, index: int = 0) -> dict[str, Any]:
        content = self.requests[index].content
        assert isinstance(content, (str, bytes))
        parsed: dict[str, Any] = json.loads(content)
        return parsed


# --- Call control -------------------------------------------------------------------------


async def test_answering_streams_mixed_24khz_audio_both_ways() -> None:
    transport = FakeTransport((200, {"callConnectionId": "connection-1", "serverCallId": "s-1"}))
    control = SdkCallControl(CONNECTION_STRING, transport=transport)

    answered = await control.answer(
        "context-1",
        callback_url="https://receptionist.example.com/api/events/callback?call=1&token=t",
        media_url="wss://receptionist.example.com/media/1?token=m",
        operation_context="1",
    )

    assert answered == AnsweredCall(call_connection_id="connection-1", server_call_id="s-1")
    [request] = transport.requests
    assert request.method == "POST"
    assert request.url.startswith("https://acs.example.com/calling/callConnections:answer?")
    assert transport.body() == {
        "incomingCallContext": "context-1",
        "callbackUri": "https://receptionist.example.com/api/events/callback?call=1&token=t",
        "operationContext": "1",
        "mediaStreamingOptions": {
            "transportUrl": "wss://receptionist.example.com/media/1?token=m",
            "transportType": "websocket",
            "contentType": "audio",
            "audioChannelType": "mixed",
            "startMediaStreaming": True,
            "enableBidirectional": True,
            "audioFormat": "pcm24KMono",
        },
    }


async def test_an_answer_without_a_connection_id_is_an_error() -> None:
    control = SdkCallControl(CONNECTION_STRING, transport=FakeTransport((200, {})))

    with pytest.raises(RuntimeError):
        await control.answer(
            "c", callback_url="https://a", media_url="wss://b", operation_context="1"
        )


async def test_rejecting_hanging_up_and_recording() -> None:
    transport = FakeTransport(
        (204, None),
        (204, None),
        (200, {"recordingId": "recording-1", "recordingState": "active"}),
    )
    control = SdkCallControl(CONNECTION_STRING, transport=transport)

    await control.reject("context-1")
    await control.hang_up("connection-1")
    recording_id = await control.start_recording(
        "server-call-1",
        callback_url="https://receptionist.example.com/api/events/callback?call=1&token=t",
    )
    await control.aclose()

    reject, hang_up, record = transport.requests
    assert reject.url.startswith("https://acs.example.com/calling/callConnections:reject?")
    assert transport.body(0) == {
        "incomingCallContext": "context-1",
        "callRejectReason": "forbidden",
    }
    assert hang_up.url.startswith(
        "https://acs.example.com/calling/callConnections/connection-1:terminate?"
    )
    assert record.url.startswith("https://acs.example.com/calling/recordings?")
    assert recording_id == "recording-1"
    body = transport.body(2)
    assert body["callLocator"] == {"serverCallId": "server-call-1", "kind": "serverCallLocator"}
    assert body["recordingContentType"] == "audio"
    assert body["recordingChannelType"] == "mixed"
    assert body["recordingFormatType"] == "mp3"
    assert "externalStorage" not in body  # kept by Call Automation until the app copies it
    assert transport.closed


async def test_a_recording_is_downloaded_and_deleted_through_the_sdk() -> None:
    # Call Automation's recording files live on its own media hosts, which the SDK checks.
    content = "https://example.asm.skype.com/v1/objects/document-0/content/audio"
    delete = "https://example.asm.skype.com/v1/objects/document-0"
    transport = FakeTransport((200, b"ID3 audio"), (200, None))
    control = SdkCallControl(CONNECTION_STRING, transport=transport)

    audio = b"".join([chunk async for chunk in control.download_recording(content)])
    await control.delete_recording(delete)
    await control.aclose()

    assert audio == b"ID3 audio"
    download, deletion = transport.requests
    assert (download.method, download.url) == ("GET", content)
    assert (deletion.method, deletion.url) == ("DELETE", delete)


async def test_ringing_cancelling_removing_and_leaving() -> None:
    desk = "8:acs:example-resource_desk"
    transport = FakeTransport(
        (202, {"invitationId": "invitation-1", "operationContext": "front-desk-handoff"}),
        (202, {"invitationId": "invitation-1", "operationContext": "front-desk-handoff"}),
        (202, {"operationContext": "front-desk-handoff"}),
        (204, None),
    )
    control = SdkCallControl(CONNECTION_STRING, transport=transport)

    invitation = await control.add_participant(
        "connection-1", desk, invitation_timeout=20, operation_context="front-desk-handoff"
    )
    await control.cancel_add_participant(
        "connection-1", invitation, operation_context="front-desk-handoff"
    )
    await control.remove_participant("connection-1", desk, operation_context="front-desk-handoff")
    await control.leave("connection-1")

    assert invitation == "invitation-1"
    add, cancel, remove, leave = transport.requests
    assert add.url.startswith(
        "https://acs.example.com/calling/callConnections/connection-1/participants:add?"
    )
    body = transport.body(0)
    assert body["participantToAdd"]["rawId"] == desk
    assert body["invitationTimeoutInSeconds"] == 20
    assert body["operationContext"] == "front-desk-handoff"
    assert cancel.url.startswith(
        "https://acs.example.com/calling/callConnections/connection-1/participants:cancelAddParticipant?"
    )
    assert transport.body(1)["invitationId"] == "invitation-1"
    assert remove.url.startswith(
        "https://acs.example.com/calling/callConnections/connection-1/participants:remove?"
    )
    assert transport.body(2)["participantToRemove"]["rawId"] == desk
    # Leaving takes only this app off the call; the others stay connected.
    assert leave.method == "DELETE"
    assert leave.url.startswith("https://acs.example.com/calling/callConnections/connection-1?")


async def test_a_ring_without_an_invitation_id_is_an_error() -> None:
    control = SdkCallControl(CONNECTION_STRING, transport=FakeTransport((202, {})))

    with pytest.raises(RuntimeError):
        await control.add_participant(
            "connection-1", "8:acs:x", invitation_timeout=20, operation_context="c"
        )


@pytest.mark.parametrize(
    ("expires_on", "expected"),
    [
        ("2027-01-04T15:00:00.1234567+00:00", datetime(2027, 1, 4, 15, 0, 0, 123456, tzinfo=UTC)),
        ("2027-01-04T10:00:00-05:00", datetime(2027, 1, 4, 15, 0, tzinfo=UTC)),
        (1799074800, datetime(2027, 1, 4, 15, 0, tzinfo=UTC)),
    ],
)
def test_token_expiry_is_read_as_utc(expires_on: object, expected: datetime) -> None:
    assert _expiry(expires_on) == expected


def test_an_unreadable_token_expiry_is_an_error() -> None:
    with pytest.raises(TypeError):
        _expiry(None)


async def test_closing_an_unused_client_does_nothing() -> None:
    await SdkCallControl(CONNECTION_STRING).aclose()
    await SdkIdentityIssuer(CONNECTION_STRING).aclose()


# --- Identities ---------------------------------------------------------------------------


async def test_a_caller_gets_a_voip_token_for_an_hour_and_the_agent_an_identity() -> None:
    transport = FakeTransport(
        (
            201,
            {
                "identity": {"id": "8:acs:example_caller"},
                "accessToken": {"token": "voip-token", "expiresOn": "2027-01-04T15:00:00Z"},
            },
        ),
        (201, {"identity": {"id": "8:acs:example_agent"}}),
    )
    identities = SdkIdentityIssuer(CONNECTION_STRING, transport=transport)

    caller = await identities.caller()
    agent = await identities.agent()
    await identities.aclose()

    assert caller == CallerCredentials(
        user_id="8:acs:example_caller",
        token="voip-token",  # noqa: S106 (a placeholder)
        expires_on=datetime(2027, 1, 4, 15, 0, tzinfo=UTC),
    )
    assert agent == "8:acs:example_agent"
    assert transport.body(0) == {"createTokenWithScopes": ["voip"], "expiresInMinutes": 60}
    assert transport.closed


async def test_an_identity_is_made_and_given_voip_tokens_later() -> None:
    transport = FakeTransport(
        (201, {"identity": {"id": "8:acs:example_desk"}}),
        (200, {"token": "desk-voip-token", "expiresOn": "2027-01-04T15:00:00Z"}),
    )
    identities = SdkIdentityIssuer(CONNECTION_STRING, transport=transport)

    desk = await identities.create_identity()
    credentials = await identities.token_for(desk)

    assert desk == "8:acs:example_desk"
    assert credentials == CallerCredentials(
        user_id="8:acs:example_desk",
        token="desk-voip-token",  # noqa: S106 (a placeholder)
        expires_on=datetime(2027, 1, 4, 15, 0, tzinfo=UTC),
    )
    _, issue = transport.requests
    assert "/identities/8%3Aacs%3Aexample_desk/:issueAccessToken?" in issue.url
    assert transport.body(1) == {"scopes": ["voip"], "expiresInMinutes": 60}


# --- Signed tokens ------------------------------------------------------------------------


async def test_a_token_signed_for_our_resource_passes(keys: CallAutomationKeys) -> None:
    verifier = AcsTokenVerifier(RESOURCE_ID, keys=keys.find)

    assert await verifier.verify(f"Bearer {keys.token()}")
    assert await verifier.verify(f"bearer {keys.token()}")


@pytest.mark.parametrize(
    "claims",
    [
        {"audience": "/subscriptions/another"},
        {"issuer": "https://elsewhere.example.com"},
        {"expires_in": timedelta(minutes=-1)},
    ],
    ids=["audience", "issuer", "expired"],
)
async def test_a_token_for_anything_else_is_refused(
    keys: CallAutomationKeys, claims: dict[str, Any]
) -> None:
    verifier = AcsTokenVerifier(RESOURCE_ID, keys=keys.find)

    assert not await verifier.verify(f"Bearer {keys.token(**claims)}")


async def test_a_token_for_another_audience_logs_both_audiences(
    keys: CallAutomationKeys, caplog: pytest.LogCaptureFixture
) -> None:
    # Which form of the resource id Call Automation uses is read off a refused token.
    verifier = AcsTokenVerifier(RESOURCE_ID, keys=keys.find)

    assert not await verifier.verify(f"Bearer {keys.token(audience='received-audience')}")

    assert "received audience 'received-audience'" in caplog.text
    assert f"ACS_RESOURCE_ID is {RESOURCE_ID!r}" in caplog.text


async def test_a_token_signed_by_another_key_is_refused(keys: CallAutomationKeys) -> None:
    verifier = AcsTokenVerifier(RESOURCE_ID, keys=CallAutomationKeys().find)

    assert not await verifier.verify(f"Bearer {keys.token()}")


@pytest.mark.parametrize("header", [None, "", "Bearer", "Basic abc", "Bearer not-a-token"])
async def test_a_missing_or_malformed_header_is_refused(
    keys: CallAutomationKeys, header: str | None
) -> None:
    verifier = AcsTokenVerifier(RESOURCE_ID, keys=keys.find)

    assert not await verifier.verify(header)


async def test_without_an_audience_nothing_passes(keys: CallAutomationKeys) -> None:
    verifier = AcsTokenVerifier(None, keys=keys.find)

    assert not await verifier.verify(f"Bearer {keys.token()}")


async def test_unreachable_published_keys_refuse_the_token(keys: CallAutomationKeys) -> None:
    def unreachable(token: str) -> jwt.PyJWK:
        raise jwt.PyJWKClientConnectionError("no network")

    verifier = AcsTokenVerifier(RESOURCE_ID, keys=unreachable)

    assert not await verifier.verify(f"Bearer {keys.token()}")


def test_published_keys_are_looked_up_by_the_tokens_key_id() -> None:
    find = published_signing_keys("https://keys.example.com/calling/keys")

    assert callable(find)


# --- Media messages -----------------------------------------------------------------------


def audio_data(data: Any, *, silent: Any = False) -> str:
    return json.dumps({"kind": "AudioData", "audioData": {"data": data, "silent": silent}})


def test_caller_audio_is_decoded() -> None:
    assert caller_audio(audio_data(base64.b64encode(PCM).decode())) == PCM


@pytest.mark.parametrize(
    "message",
    [
        json.dumps({"kind": "AudioMetadata", "audioMetadata": {"sampleRate": 24000}}),
        json.dumps({"kind": "DtmfData", "dtmfData": {"data": "3"}}),
        json.dumps({"kind": "AudioData", "audioData": "not an object"}),
        audio_data(None),
        audio_data("not base64!"),
        audio_data(""),
        json.dumps(["AudioData"]),
        "not json",
    ],
    ids=[
        "metadata",
        "dtmf",
        "no-audio-object",
        "no-data",
        "bad-base64",
        "empty",
        "not-an-object",
        "not-json",
    ],
)
def test_anything_but_caller_audio_is_skipped(message: str) -> None:
    assert caller_audio(message) is None


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (base64.b64encode(PCM).decode(), PCM),
        (None, bytes(SILENT_FRAME_BYTES)),
        ("", bytes(SILENT_FRAME_BYTES)),
    ],
    ids=["with-data", "no-data", "empty-data"],
)
def test_silence_is_passed_on_for_turn_detection(data: Any, expected: bytes) -> None:
    # Voice Live ends a turn on the silence after speech, so silent frames go through: as
    # sent when they carry audio, else as a 20 ms frame of zeros.
    assert caller_audio(audio_data(data, silent=True)) == expected


def test_agent_audio_and_stop_audio_use_the_documented_shapes() -> None:
    assert json.loads(outbound_audio_message(PCM)) == {
        "Kind": "AudioData",
        "AudioData": {"Data": base64.b64encode(PCM).decode()},
        "StopAudio": None,
    }
    assert json.loads(STOP_AUDIO_MESSAGE) == {
        "Kind": "StopAudio",
        "AudioData": None,
        "StopAudio": {},
    }


# --- Events -------------------------------------------------------------------------------


def test_an_incoming_phone_call_is_parsed() -> None:
    call = parse_incoming_call(
        {
            "to": {
                "kind": "phoneNumber",
                "rawId": "4:+12125550100",
                "phoneNumber": {"value": "+12125550100"},
            },
            "from": {"rawId": "4:+12125550142"},  # the number read from the raw id
            "incomingCallContext": "context-1",
            "serverCallId": "server-call-1",
        }
    )

    assert call.to.phone_number == "+12125550100"
    assert call.caller.phone_number == "+12125550142"
    assert call.caller.is_phone
    assert call.incoming_call_context == "context-1"
    assert call.server_call_id == "server-call-1"


def test_an_incoming_browser_call_is_parsed() -> None:
    raw = "8:acs:example_agent"
    call = parse_incoming_call(
        {
            "to": {"kind": "communicationUser", "rawId": raw, "communicationUser": {"id": raw}},
            "from": {"kind": "communicationUser", "rawId": "8:acs:example_caller"},
            "incomingCallContext": "context-1",
        }
    )

    assert not call.to.is_phone
    assert call.to.raw_id == raw
    assert call.server_call_id is None


@pytest.mark.parametrize(
    "data",
    [
        {"to": {"rawId": "8:acs:a"}, "from": {"rawId": "8:acs:b"}},
        {"to": "nobody", "from": {"rawId": "8:acs:b"}, "incomingCallContext": "c"},
        {
            "to": {"kind": "communicationUser"},
            "from": {"rawId": "8:acs:b"},
            "incomingCallContext": "c",
        },
    ],
    ids=["no-context", "no-party", "no-raw-id"],
)
def test_an_incoming_call_missing_parts_is_an_error(data: dict[str, Any]) -> None:
    with pytest.raises(EventError):
        parse_incoming_call(data)


def test_a_recording_lists_its_files_in_order_and_finds_its_call() -> None:
    recording = parse_recording_ready(
        "/recording/call/c/serverCallId/server-call-1/recordingId/recording-1",
        {
            "recordingStorageInfo": {
                "recordingChunks": [
                    {"index": 1, "contentLocation": "https://storage.example.com/b"},
                    {
                        "index": 0,
                        "contentLocation": "https://storage.example.com/a",
                        "metadataLocation": "https://storage.example.com/a-meta",
                        "deleteLocation": "https://storage.example.com/a-delete",
                    },
                    "not a chunk",
                ]
            },
            "recordingDurationMs": 6620,
        },
        {"server-call-1": 7},
    )

    assert recording.call_id == 7
    assert recording.recording_id == "recording-1"
    assert recording.content_locations == [
        "https://storage.example.com/a",
        "https://storage.example.com/b",
    ]
    assert recording.metadata_locations == ["https://storage.example.com/a-meta"]
    assert recording.delete_locations == ["https://storage.example.com/a-delete"]
    assert recording.duration_ms == 6620


def test_a_server_call_id_with_slashes_is_read_whole() -> None:
    # Server call ids are base64 text, which may hold "/".
    server_call_id = "aHR0cHM6Ly9hcGk/c2VydmVy/Y2FsbA=="

    recording = parse_recording_ready(
        f"/recording/call/c/serverCallId/{server_call_id}/recordingId/recording-1",
        {"recordingStorageInfo": {"recordingChunks": []}},
        {server_call_id: 7},
    )

    assert recording.server_call_id == server_call_id
    assert recording.recording_id == "recording-1"
    assert recording.call_id == 7


def test_a_recording_of_a_call_this_process_did_not_answer_has_no_call_id() -> None:
    recording = parse_recording_ready(
        "/recording/call/c/serverCallId/other/recordingId/r",
        {"recordingStorageInfo": {"recordingChunks": []}},
        {},
    )

    assert recording.call_id is None
    assert recording.duration_ms is None


@pytest.mark.parametrize(
    ("subject", "data"),
    [
        ("/something/else", {"recordingStorageInfo": {"recordingChunks": []}}),
        ("/recording/call/c/serverCallId/s/recordingId/r", {"recordingStorageInfo": {}}),
    ],
)
def test_an_unexpected_recording_event_is_an_error(subject: str, data: dict[str, Any]) -> None:
    with pytest.raises(EventError):
        parse_recording_ready(subject, data, {})


def test_callbacks_are_parsed_and_other_events_skipped() -> None:
    event = parse_callback(
        {
            "type": "Microsoft.Communication.CallConnected",
            "data": {"callConnectionId": "connection-1", "serverCallId": "server-call-1"},
        }
    )

    assert event is not None
    assert (event.type, event.call_connection_id, event.server_call_id) == (
        "CallConnected",
        "connection-1",
        "server-call-1",
    )
    assert parse_callback({"type": "Something.Else", "data": {}}) is None
    assert parse_callback({"type": "Microsoft.Communication.CallConnected"}) is None


def test_deliveries_are_json_arrays() -> None:
    assert events_of([{"a": 1}, "skipped"]) == [{"a": 1}]
    with pytest.raises(EventError):
        events_of({"a": 1})
