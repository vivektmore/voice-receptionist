"""Calls coming in through Azure Communication Services: simulated Event Grid and Call
Automation events, the call page, and the media WebSocket bridged to a scripted voice
session. ACS is faked at its SDK boundary; the database is real."""

import base64
import faulthandler
import json
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, select
from starlette.websockets import WebSocketDisconnect

from fakes.fake_acs import (
    AGENT_ID,
    CALLER_ID,
    RESOURCE_ID,
    CallAutomationKeys,
    FakeCallControl,
    FakeIdentities,
)
from fakes.fake_clock import FakeClock
from fakes.fake_voice_session import FakeVoiceSession
from receptionist import tokens
from receptionist.acs import AcsTokenVerifier, RecordingReady
from receptionist.call import CallRecord, HandoffOutcome, HandoffSummary
from receptionist.calling import BRIDGE_TIMEOUT_SECONDS, CallContext, Calling
from receptionist.config import Settings
from receptionist.db import Call, session_scope
from receptionist.media_bridge import HANG_UP_GRACE_SECONDS
from receptionist.server import create_app
from receptionist.voice_session import (
    AgentTranscript,
    AudioOut,
    FunctionCall,
    SpeechStarted,
    VoiceEvent,
)

CLINIC_NUMBER = "+12125550100"
ALLOWED_CALLER = "+12125550142"
STRANGER = "+12125550199"
CONTAINER_URL = "https://storage.example.com/recordings"
NOTICE = (
    "Swanvik Dental Studio is a fictional dental clinic used as the reference business; "
    "all data is synthetic."
)
FRAME = bytes(range(256)) * 3 + bytes(192)  # 960 bytes: 20 ms of PCM16 at 24 kHz
WAIT = 30  # seconds of real time a test may take before it counts as hung


# --- Fixtures -----------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def never_hang() -> Iterator[None]:
    """The test client's socket calls block without a timeout, so a test that hangs ends
    the run with every thread's traceback instead."""
    faulthandler.dump_traceback_later(WAIT, exit=True)
    yield
    faulthandler.cancel_dump_traceback_later()


@pytest.fixture(scope="module")
def keys() -> CallAutomationKeys:
    return CallAutomationKeys()


@pytest.fixture
def calling_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"acs_resource_id": RESOURCE_ID, "recording_container_url": CONTAINER_URL}
    )


class Hooks:
    """Records what the calling hooks are given."""

    def __init__(self) -> None:
        self.finished: list[CallRecord] = []
        self.finished_contexts: list[CallContext] = []
        self.recordings: list[RecordingReady] = []
        self.handoffs: list[tuple[CallContext, HandoffSummary]] = []
        self.handoff_answer: HandoffOutcome = "missed"
        self.sessions: list[FakeVoiceSession] = []
        self.script: list[VoiceEvent] = []
        self.hang = False  # the session stays open after its script

    async def on_call_finished(self, record: CallRecord, context: CallContext) -> None:
        self.finished.append(record)
        self.finished_contexts.append(context)

    async def on_recording_ready(self, recording: RecordingReady) -> None:
        self.recordings.append(recording)

    def on_handoff(self, context: CallContext) -> Any:
        async def ring(summary: HandoffSummary) -> HandoffOutcome:
            self.handoffs.append((context, summary))
            return self.handoff_answer

        return ring

    async def voice_session(self, settings: Settings) -> FakeVoiceSession:
        session = WaitsForCaller(self.script, hang=self.hang)
        self.sessions.append(session)
        return session


class WaitsForCaller(FakeVoiceSession):
    """Says its script once the caller's first audio that is not silence has arrived."""

    def __init__(self, script: list[VoiceEvent], *, hang: bool) -> None:
        super().__init__(script)
        self.hang = hang
        self.heard = anyio.Event()

    async def send_audio(self, pcm16: bytes) -> None:
        await super().send_audio(pcm16)
        if any(pcm16):
            self.heard.set()

    async def events(self) -> AsyncIterator[VoiceEvent]:
        await self.heard.wait()
        async for event in super().events():
            yield event
        if self.hang:
            await anyio.sleep_forever()


def make_app(settings: Settings, engine: Engine, keys: CallAutomationKeys, hooks: Hooks) -> FastAPI:
    app = create_app(settings, engine)
    calling: Calling = app.state.calling
    calling.control = FakeCallControl()
    calling.identities = FakeIdentities()
    calling.verifier = AcsTokenVerifier(settings.acs_resource_id, keys=keys.find)
    calling.hooks.on_call_finished = hooks.on_call_finished
    calling.hooks.on_recording_ready = hooks.on_recording_ready
    calling.hooks.on_handoff = hooks.on_handoff
    calling.hooks.voice_session_factory = hooks.voice_session
    return app


@pytest.fixture
def hooks() -> Hooks:
    return Hooks()


@pytest.fixture
def app(
    calling_settings: Settings, engine: Engine, keys: CallAutomationKeys, hooks: Hooks
) -> FastAPI:
    return make_app(calling_settings, engine, keys, hooks)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client


def control(app: FastAPI) -> FakeCallControl:
    fake: FakeCallControl = app.state.calling.control
    return fake


def fake_clock(client: TestClient) -> FakeClock:
    """A fake clock for the app's calls; set it before the call is answered."""
    clock = FakeClock()
    client.app.state.calling.clock = clock  # type: ignore[attr-defined]
    return clock


def advance(client: TestClient, clock: FakeClock, seconds: float) -> None:
    """Move the app's fake clock on, from the test's thread, and let the app settle."""
    assert client.portal is not None
    client.portal.call(clock.advance, seconds)


# --- Events as Azure sends them -----------------------------------------------------------


def event_grid_url(settings: Settings, secret: str | None = None) -> str:
    token = secret if secret is not None else tokens.webhook_secret(settings.access_key)
    return f"/api/events/incoming?token={token}"


def acs_user(raw_id: str) -> dict[str, Any]:
    return {"kind": "communicationUser", "rawId": raw_id, "communicationUser": {"id": raw_id}}


def phone(number: str) -> dict[str, Any]:
    return {"kind": "phoneNumber", "rawId": f"4:{number}", "phoneNumber": {"value": number}}


def incoming_call(
    to: dict[str, Any], from_: dict[str, Any], context: str = "incoming-context-1"
) -> list[dict[str, Any]]:
    return [
        {
            "id": "event-1",
            "topic": "/subscriptions/example",
            "subject": "/caller/example/recipient/example",
            "eventType": "Microsoft.Communication.IncomingCall",
            "eventTime": "2027-01-04T14:00:00Z",
            "dataVersion": "1.0",
            "metadataVersion": "1",
            "data": {
                "to": to,
                "from": from_,
                "serverCallId": "server-call-1",
                "callerDisplayName": "",
                "incomingCallContext": context,
                "correlationId": "correlation-1",
            },
        }
    ]


def callback_event(kind: str, connection_id: str = "connection-1") -> list[dict[str, Any]]:
    return [
        {
            "id": "callback-1",
            "source": f"calling/callConnections/{connection_id}",
            "type": f"Microsoft.Communication.{kind}",
            "specversion": "1.0",
            "datacontenttype": "application/json",
            "time": "2027-01-04T14:00:01Z",
            "subject": f"calling/callConnections/{connection_id}",
            "data": {
                "callConnectionId": connection_id,
                "serverCallId": "server-call-1",
                "correlationId": "correlation-1",
            },
        }
    ]


def query_of(url: str) -> dict[str, str]:
    _, _, query = url.partition("?")
    return dict(part.split("=", 1) for part in query.split("&"))


def path_of(url: str) -> str:
    return url.split("://", 1)[1].split("/", 1)[1].split("?", 1)[0]


def answer_browser_call(client: TestClient, settings: Settings) -> dict[str, str]:
    response = client.post(
        event_grid_url(settings), json=incoming_call(acs_user(AGENT_ID), acs_user(CALLER_ID))
    )
    assert response.status_code == 200
    [answer] = control(client.app).answers  # type: ignore[arg-type]
    return answer


def media_message(pcm16: bytes, *, silent: bool = False) -> str:
    return json.dumps(
        {
            "kind": "AudioData",
            "audioData": {
                "timestamp": "2027-01-04T14:00:02.000Z",
                "participantRawID": CALLER_ID,
                "data": base64.b64encode(pcm16).decode(),
                "silent": silent,
            },
        }
    )


AUDIO_METADATA = json.dumps(
    {
        "kind": "AudioMetadata",
        "audioMetadata": {
            "subscriptionId": "subscription-1",
            "encoding": "PCM",
            "sampleRate": 24000,
            "channels": 1,
            "length": 960,
        },
    }
)


# --- The brief's tests --------------------------------------------------------------------


def test_incoming_browser_call_answered_with_media_streaming(
    client: TestClient, calling_settings: Settings, engine: Engine
) -> None:
    answer = answer_browser_call(client, calling_settings)

    assert answer["incoming_call_context"] == "incoming-context-1"
    callback = answer["callback_url"]
    media = answer["media_url"]
    assert callback.startswith("https://receptionist.example.com/api/events/callback?call=1&")
    assert media.startswith("wss://receptionist.example.com/media/1?token=")
    access_key = calling_settings.access_key.get_secret_value()
    assert access_key not in callback
    assert access_key not in media
    with session_scope(engine) as session:
        [row] = session.scalars(select(Call)).all()
    assert (row.id, row.channel) == (1, "browser")
    assert control(client.app).rejects == []  # type: ignore[arg-type]


def test_phone_call_rejected_when_number_not_configured(
    client: TestClient, calling_settings: Settings, engine: Engine
) -> None:
    assert calling_settings.acs_phone_number is None

    response = client.post(
        event_grid_url(calling_settings),
        json=incoming_call(phone(CLINIC_NUMBER), phone(ALLOWED_CALLER)),
    )

    assert response.status_code == 200
    fake = control(client.app)  # type: ignore[arg-type]
    assert fake.rejects == ["incoming-context-1"]
    assert fake.answers == []
    with session_scope(engine) as session:
        assert session.scalars(select(Call)).all() == []


@pytest.mark.parametrize("allowed", [[STRANGER], []], ids=["other-caller", "empty-allowlist"])
def test_phone_call_rejected_when_caller_not_allowlisted(
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
    hooks: Hooks,
    allowed: list[str],
) -> None:
    settings = calling_settings.model_copy(
        update={"acs_phone_number": CLINIC_NUMBER, "allowed_caller_numbers": allowed}
    )
    app = make_app(settings, engine, keys, hooks)

    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            event_grid_url(settings),
            json=incoming_call(phone(CLINIC_NUMBER), phone(ALLOWED_CALLER)),
        )

    assert response.status_code == 200
    assert control(app).rejects == ["incoming-context-1"]
    assert control(app).answers == []


def test_phone_call_answered_when_allowlisted(
    calling_settings: Settings, engine: Engine, keys: CallAutomationKeys, hooks: Hooks
) -> None:
    settings = calling_settings.model_copy(
        update={"acs_phone_number": CLINIC_NUMBER, "allowed_caller_numbers": [ALLOWED_CALLER]}
    )
    app = make_app(settings, engine, keys, hooks)

    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            event_grid_url(settings),
            # The caller's number as the network formats it, compared in E.164.
            json=incoming_call(phone(CLINIC_NUMBER), phone("+1 (212) 555-0142")),
        )
        [answer] = control(app).answers
        media = (
            "/" + path_of(answer["media_url"]) + "?token=" + query_of(answer["media_url"])["token"]
        )
        with client.websocket_connect(media, headers=keys.header()) as socket:
            socket.send_text(media_message(FRAME))
            with pytest.raises(WebSocketDisconnect):
                socket.receive_text()

    assert response.status_code == 200
    assert [record.channel for record in hooks.finished] == ["phone"]
    assert answer["media_url"].startswith("wss://receptionist.example.com/media/1?token=")
    assert control(app).rejects == []
    with session_scope(engine) as session:
        [row] = session.scalars(select(Call)).all()
    assert row.channel == "phone"


def test_call_page_requires_access_key(client: TestClient, calling_settings: Settings) -> None:
    access_key = calling_settings.access_key.get_secret_value()

    assert client.get("/").status_code == 401
    assert client.get("/?key=wrong-key").status_code == 401
    assert client.post("/api/token").status_code == 401

    entry = client.get(f"/?key={access_key}", follow_redirects=False)
    assert entry.status_code == 303
    assert entry.headers["location"] == "/"  # the key leaves the address bar
    cookie = entry.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=strict" in cookie
    assert access_key not in cookie

    page = client.get("/")
    assert page.status_code == 200
    assert "Call Swanvik Dental Studio" in page.text
    assert NOTICE in page.text
    assert client.get("/call.js").status_code == 200

    token = client.post("/api/token")
    assert token.status_code == 200
    assert token.json() == {
        "token": "caller-voip-token",
        "userId": CALLER_ID,
        "targetId": AGENT_ID,
        "expiresOn": "2027-01-04T15:00:00Z",
    }


def test_event_webhook_rejects_bad_validation_token(
    client: TestClient, calling_settings: Settings
) -> None:
    handshake = [
        {
            "id": "validation-1",
            "topic": "/subscriptions/example",
            "subject": "",
            "data": {"validationCode": "512d38b6-c7b8-40c8-89fe-f46f9e9622b6"},
            "eventType": "Microsoft.EventGrid.SubscriptionValidationEvent",
            "eventTime": "2027-01-04T14:00:00Z",
            "metadataVersion": "1",
            "dataVersion": "1",
        }
    ]
    access_key = calling_settings.access_key.get_secret_value()

    for url in (
        "/api/events/incoming",
        event_grid_url(calling_settings, secret="wrong-secret"),  # noqa: S106 (a placeholder)
        event_grid_url(calling_settings, secret=access_key),  # the key itself is never it
    ):
        response = client.post(url, json=handshake)
        assert response.status_code == 401
        assert "validationResponse" not in response.text
        rejected_call = client.post(
            url, json=incoming_call(acs_user(AGENT_ID), acs_user(CALLER_ID))
        )
        assert rejected_call.status_code == 401
    assert control(client.app).answers == []  # type: ignore[arg-type]

    accepted = client.post(event_grid_url(calling_settings), json=handshake)
    assert accepted.status_code == 200
    assert accepted.json() == {"validationResponse": "512d38b6-c7b8-40c8-89fe-f46f9e9622b6"}


@pytest.mark.parametrize("data", [{}, {"validationCode": 512}, {"validationCode": ""}])
def test_a_handshake_without_a_validation_code_is_a_bad_request(
    client: TestClient, calling_settings: Settings, data: dict[str, Any]
) -> None:
    handshake = [
        {
            "id": "validation-1",
            "data": data,
            "eventType": "Microsoft.EventGrid.SubscriptionValidationEvent",
        }
    ]

    response = client.post(event_grid_url(calling_settings), json=handshake)

    assert response.status_code == 400
    assert "validationResponse" not in response.text


# --- Admission ----------------------------------------------------------------------------


def test_calls_to_other_identities_are_left_alone(
    client: TestClient, calling_settings: Settings
) -> None:
    # A call to another ACS identity (the front desk's, say) is not the agent's to answer.
    response = client.post(
        event_grid_url(calling_settings),
        json=incoming_call(acs_user("8:acs:example-resource_desk"), acs_user(CALLER_ID)),
    )

    assert response.status_code == 200
    assert control(client.app).answers == []  # type: ignore[arg-type]
    assert control(client.app).rejects == []  # type: ignore[arg-type]


def test_a_redelivered_incoming_call_is_answered_once(
    client: TestClient, calling_settings: Settings
) -> None:
    body = incoming_call(acs_user(AGENT_ID), acs_user(CALLER_ID))

    client.post(event_grid_url(calling_settings), json=body)
    client.post(event_grid_url(calling_settings), json=body)

    assert len(control(client.app).answers) == 1  # type: ignore[arg-type]


def test_calls_are_rejected_while_the_callback_audience_is_not_set(
    settings: Settings, engine: Engine, keys: CallAutomationKeys, hooks: Hooks
) -> None:
    assert settings.acs_resource_id is None
    app = make_app(settings, engine, keys, hooks)

    with TestClient(app, base_url="https://testserver") as client:
        client.post(
            event_grid_url(settings), json=incoming_call(acs_user(AGENT_ID), acs_user(CALLER_ID))
        )

    assert control(app).answers == []
    assert control(app).rejects == ["incoming-context-1"]


# --- Callbacks ----------------------------------------------------------------------------


def test_callbacks_need_call_automations_signature_and_the_calls_own_token(
    client: TestClient, calling_settings: Settings, keys: CallAutomationKeys
) -> None:
    clock = FakeClock()
    client.app.state.calling.clock = clock  # type: ignore[attr-defined]
    answer = answer_browser_call(client, calling_settings)
    clock.jump(30)  # the call connects a little later; its callback address stays the same
    callback = "/" + path_of(answer["callback_url"])
    query = query_of(answer["callback_url"])
    good = f"{callback}?call={query['call']}&token={query['token']}"
    body = callback_event("CallConnected")

    assert client.post(good, json=body).status_code == 401  # no signature
    assert client.post(good, json=body, headers=keys.header(audience="other")).status_code == 401
    forged = f"{callback}?call=2&token={query['token']}"
    assert client.post(forged, json=body, headers=keys.header()).status_code == 401
    assert control(client.app).recordings == []  # type: ignore[arg-type]

    assert client.post(good, json=body, headers=keys.header()).status_code == 200
    assert control(client.app).recordings == [  # type: ignore[arg-type]
        {
            "server_call_id": "server-call-1",
            "callback_url": answer["callback_url"],
            "container_url": CONTAINER_URL,
        }
    ]


def test_recording_ready_goes_to_its_hook_without_logging_locations(
    client: TestClient,
    calling_settings: Settings,
    hooks: Hooks,
    caplog: pytest.LogCaptureFixture,
) -> None:
    answer_browser_call(client, calling_settings)
    location = "https://storage.example.com/recordings/chunk-0"
    event = [
        {
            "id": "recording-event-1",
            "topic": "/subscriptions/example",
            "subject": "/recording/call/call-1/serverCallId/server-call-1/recordingId/recording-1",
            "eventType": "Microsoft.Communication.RecordingFileStatusUpdated",
            "eventTime": "2027-01-04T14:05:00Z",
            "dataVersion": "1.0",
            "metadataVersion": "1",
            "data": {
                "recordingStorageInfo": {
                    "recordingChunks": [
                        {
                            "documentId": "document-0",
                            "index": 0,
                            "endReason": "SessionEnded",
                            "contentLocation": location,
                            "metadataLocation": f"{location}/metadata",
                            "deleteLocation": f"{location}/delete",
                        }
                    ]
                },
                "recordingStartTime": "2027-01-04T14:00:01Z",
                "recordingDurationMs": 6620,
                "sessionEndReason": "CallEnded",
            },
        }
    ]

    with caplog.at_level(logging.DEBUG):
        response = client.post(event_grid_url(calling_settings), json=event)

    assert response.status_code == 200
    [recording] = hooks.recordings
    assert recording.call_id == 1
    assert recording.recording_id == "recording-1"
    assert recording.content_locations == [location]
    assert recording.duration_ms == 6620
    assert "storage.example.com" not in caplog.text


# --- The media bridge ---------------------------------------------------------------------


def connect_call(
    client: TestClient, settings: Settings, keys: CallAutomationKeys
) -> tuple[str, dict[str, str]]:
    answer = answer_browser_call(client, settings)
    callback = answer["callback_url"].removeprefix("https://receptionist.example.com")
    client.post(callback, json=callback_event("CallConnected"), headers=keys.header())
    return "/" + path_of(answer["media_url"]) + "?token=" + query_of(answer["media_url"])[
        "token"
    ], answer


def test_the_media_socket_bridges_caller_and_agent_audio(
    client: TestClient,
    calling_settings: Settings,
    keys: CallAutomationKeys,
    hooks: Hooks,
) -> None:
    hooks.script = [AudioOut(FRAME), AgentTranscript("Thanks for calling Swanvik Dental Studio.")]
    media, _ = connect_call(client, calling_settings, keys)

    with client.websocket_connect(media, headers=keys.header()) as socket:
        socket.send_text(AUDIO_METADATA)
        socket.send_text(media_message(b"", silent=True))  # passed on as 20 ms of zeros
        socket.send_text(media_message(FRAME))
        outbound = json.loads(socket.receive_text())
        with pytest.raises(WebSocketDisconnect):
            socket.receive_text()  # the call ends once the line has played

    assert outbound == {
        "Kind": "AudioData",
        "AudioData": {"Data": base64.b64encode(FRAME).decode()},
        "StopAudio": None,
    }
    [session] = hooks.sessions
    assert session.audio_sent == [bytes(960), FRAME]  # the turn detector needs the silence
    assert session.closed
    [record] = hooks.finished
    assert (record.call_id, record.channel, record.outcome) == (1, "browser", "completed")
    [context] = hooks.finished_contexts
    assert context.recording == "started"
    assert [turn.text for turn in record.transcript] == [
        "Thanks for calling Swanvik Dental Studio."
    ]
    assert control(client.app).hang_ups == ["connection-1"]  # type: ignore[arg-type]


def test_a_barge_in_stops_audio_already_sent_to_the_call(
    client: TestClient, calling_settings: Settings, keys: CallAutomationKeys, hooks: Hooks
) -> None:
    hooks.script = [AudioOut(FRAME), SpeechStarted()]
    media, _ = connect_call(client, calling_settings, keys)

    messages: list[dict[str, Any]] = []
    with client.websocket_connect(media, headers=keys.header()) as socket:
        socket.send_text(media_message(FRAME))
        with pytest.raises(WebSocketDisconnect):
            while True:
                messages.append(json.loads(socket.receive_text()))

    assert {"Kind": "StopAudio", "AudioData": None, "StopAudio": {}} in messages


def test_the_media_socket_hands_off_through_the_hook(
    client: TestClient, calling_settings: Settings, keys: CallAutomationKeys, hooks: Hooks
) -> None:
    hooks.handoff_answer = "answered"
    hooks.hang = True
    hooks.script = [
        AudioOut(FRAME),
        # The model asks for a person; the agent has spoken, so no transfer line is said.
        FunctionCall(
            "c1",
            "transfer_to_front_desk",
            {"reason": "asked_for_person", "summary": "Wants a person.", "urgency": "routine"},
        ),
    ]
    media, _ = connect_call(client, calling_settings, keys)

    with client.websocket_connect(media, headers=keys.header()) as socket:
        socket.send_text(media_message(FRAME))
        socket.receive_text()
        with pytest.raises(WebSocketDisconnect):
            socket.receive_text()

    [(context, summary)] = hooks.handoffs
    assert (context.call_id, context.channel, context.call_connection_id) == (
        1,
        "browser",
        "connection-1",
    )
    assert summary.reason == "asked_for_person"
    [record] = hooks.finished
    assert record.outcome == "handed_off"
    # The front desk has the caller now: the agent does not hang up on them.
    assert control(client.app).hang_ups == []  # type: ignore[arg-type]


def test_a_caller_who_hangs_up_is_not_hung_up_on(
    client: TestClient, calling_settings: Settings, keys: CallAutomationKeys, hooks: Hooks
) -> None:
    hooks.hang = True
    media, _ = connect_call(client, calling_settings, keys)

    with client.websocket_connect(media, headers=keys.header()) as socket:
        socket.send_text(media_message(FRAME))
        socket.close()

    [record] = hooks.finished
    assert record.outcome == "completed"
    assert control(client.app).hang_ups == []  # type: ignore[arg-type]


@pytest.mark.parametrize("problem", ["no-signature", "bad-token", "unknown-call", "second"])
def test_the_media_socket_is_refused_without_proof(
    client: TestClient,
    calling_settings: Settings,
    keys: CallAutomationKeys,
    hooks: Hooks,
    problem: str,
) -> None:
    hooks.script = []
    clock = fake_clock(client)
    media, _ = connect_call(client, calling_settings, keys)
    path, _, token = media.partition("?token=")
    headers = keys.header()
    if problem == "no-signature":
        headers = {}
    elif problem == "bad-token":
        media = f"{path}?token=0.bad"
    elif problem == "unknown-call":
        media = f"/media/2?token={token}"
    else:  # the call already had its media connection, which ended
        with client.websocket_connect(media, headers=headers) as socket:
            socket.send_text(media_message(FRAME))

    with pytest.raises(WebSocketDisconnect), client.websocket_connect(media, headers=headers) as s:
        s.receive_text()

    if problem != "second":
        assert control(client.app).hang_ups == []  # type: ignore[arg-type]
        assert client.app.state.calling.calls.get(1) is not None  # type: ignore[attr-defined]
    # Nothing bridges the call within the timeout, so the caller is not left in silence.
    advance(client, clock, BRIDGE_TIMEOUT_SECONDS)
    assert control(client.app).hang_ups == ["connection-1"]  # type: ignore[arg-type]
    assert client.app.state.calling.calls.get(1) is None  # type: ignore[attr-defined]


def test_the_call_is_hung_up_only_after_the_agents_last_words_have_played(
    client: TestClient, calling_settings: Settings, keys: CallAutomationKeys, hooks: Hooks
) -> None:
    clock = fake_clock(client)
    hooks.script = [AudioOut(FRAME * 50)]  # one second of agent audio, sent at once
    media, _ = connect_call(client, calling_settings, keys)

    with client.websocket_connect(media, headers=keys.header()) as socket:
        socket.send_text(media_message(FRAME))
        socket.receive_text()
        advance(client, clock, 1.0)  # the audio has played; the line's own buffer has not
        assert control(client.app).hang_ups == []  # type: ignore[arg-type]
        advance(client, clock, HANG_UP_GRACE_SECONDS / 2)
        assert control(client.app).hang_ups == []  # type: ignore[arg-type]

        advance(client, clock, HANG_UP_GRACE_SECONDS / 2)

        assert control(client.app).hang_ups == ["connection-1"]  # type: ignore[arg-type]
        with pytest.raises(WebSocketDisconnect):
            socket.receive_text()


@pytest.mark.parametrize("broken_part", ["handoff-hook", "run-call"])
def test_a_call_whose_bridge_fails_is_hung_up(
    client: TestClient,
    calling_settings: Settings,
    keys: CallAutomationKeys,
    hooks: Hooks,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    broken_part: str,
) -> None:
    def broken_hook(context: CallContext) -> Any:
        raise RuntimeError("the front desk hook broke")

    async def broken_run_call(*args: Any) -> CallRecord:
        raise RuntimeError("the call broke")

    if broken_part == "handoff-hook":
        client.app.state.calling.hooks.on_handoff = broken_hook  # type: ignore[attr-defined]
    else:
        monkeypatch.setattr("receptionist.calling.run_call", broken_run_call)
    media, _ = connect_call(client, calling_settings, keys)

    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(media, headers=keys.header()) as socket,
    ):
        socket.receive_text()

    assert control(client.app).hang_ups == ["connection-1"]  # type: ignore[arg-type]
    assert "Call 1: the call failed: RuntimeError" in caplog.text
    assert client.app.state.calling.calls.get(1) is None  # type: ignore[attr-defined]
    [session] = hooks.sessions
    assert session.closed
    assert hooks.finished == []


def test_proof_is_checked_before_call_automations_keys_are_fetched(
    client: TestClient, calling_settings: Settings, keys: CallAutomationKeys
) -> None:
    lookups: list[str] = []

    def counted(token: str) -> Any:
        lookups.append(token)
        return keys.find(token)

    client.app.state.calling.verifier = AcsTokenVerifier(RESOURCE_ID, keys=counted)  # type: ignore[attr-defined]
    answer = answer_browser_call(client, calling_settings)
    callback = "/" + path_of(answer["callback_url"])
    media = "/" + path_of(answer["media_url"])

    refused = client.post(
        f"{callback}?call=1&token=0.bad",
        json=callback_event("CallConnected"),
        headers=keys.header(),
    )
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(f"{media}?token=0.bad", headers=keys.header()),
    ):
        pass

    assert refused.status_code == 401
    assert lookups == []  # no key lookup for a request without the call's own token


def test_a_voice_service_that_cannot_be_reached_ends_the_call(
    client: TestClient, calling_settings: Settings, keys: CallAutomationKeys, hooks: Hooks
) -> None:
    async def unreachable(settings: Settings) -> FakeVoiceSession:
        raise OSError("unreachable")

    client.app.state.calling.hooks.voice_session_factory = unreachable  # type: ignore[attr-defined]
    media, _ = connect_call(client, calling_settings, keys)

    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(media, headers=keys.header()) as socket,
    ):
        socket.receive_text()

    assert control(client.app).hang_ups == ["connection-1"]  # type: ignore[arg-type]
    assert hooks.finished == []


def test_an_empty_access_key_never_opens_the_page(
    calling_settings: Settings, engine: Engine, keys: CallAutomationKeys, hooks: Hooks
) -> None:
    settings = calling_settings.model_copy(update={"access_key": SecretStr(" ")})
    app = make_app(settings, engine, keys, hooks)

    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/?key=%20").status_code == 401


# --- What goes wrong ----------------------------------------------------------------------


def test_call_automation_saying_the_call_disconnected_ends_it(
    client: TestClient, calling_settings: Settings, keys: CallAutomationKeys, hooks: Hooks
) -> None:
    hooks.hang = True
    media, answer = connect_call(client, calling_settings, keys)
    callback = answer["callback_url"].removeprefix("https://receptionist.example.com")

    with client.websocket_connect(media, headers=keys.header()) as socket:
        socket.send_text(media_message(FRAME))
        client.post(callback, json=callback_event("CallDisconnected"), headers=keys.header())
        with pytest.raises(WebSocketDisconnect):
            socket.receive_text()

    [record] = hooks.finished
    assert record.outcome == "completed"
    assert control(client.app).hang_ups == []  # type: ignore[arg-type]


def test_a_call_that_ends_before_its_media_connects_is_forgotten(
    client: TestClient,
    calling_settings: Settings,
    keys: CallAutomationKeys,
    caplog: pytest.LogCaptureFixture,
) -> None:
    media, answer = connect_call(client, calling_settings, keys)
    callback = answer["callback_url"].removeprefix("https://receptionist.example.com")

    client.post(callback, json=callback_event("CallDisconnected"), headers=keys.header())
    with caplog.at_level(logging.DEBUG, logger="receptionist.calling"):
        late = client.post(callback, json=callback_event("CallConnected"), headers=keys.header())

    assert late.status_code == 200
    assert "Call 1: CallConnected after the call ended" in caplog.text
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(media, headers=keys.header()):
        pass


def test_a_failed_answer_leaves_nothing_behind(
    client: TestClient, calling_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    async def failing_answer(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("ACS said no")

    control(client.app).answer = failing_answer  # type: ignore[arg-type, method-assign]

    response = client.post(
        event_grid_url(calling_settings),
        json=incoming_call(acs_user(AGENT_ID), acs_user(CALLER_ID)),
    )

    assert response.status_code == 200
    assert client.app.state.calling.calls.get(1) is None  # type: ignore[attr-defined]
    assert "Call 1: answering failed: RuntimeError" in caplog.text


def test_recording_stays_off_without_a_container(
    settings: Settings, engine: Engine, keys: CallAutomationKeys, hooks: Hooks
) -> None:
    app = make_app(
        settings.model_copy(update={"acs_resource_id": RESOURCE_ID}), engine, keys, hooks
    )

    with TestClient(app, base_url="https://testserver") as client:
        connect_call(client, app.state.calling.settings, keys)

    assert control(app).recordings == []


def test_a_recording_that_fails_to_start_does_not_end_the_call(
    client: TestClient,
    calling_settings: Settings,
    keys: CallAutomationKeys,
    hooks: Hooks,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def failing_recording(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("no storage access")

    control(client.app).start_recording = failing_recording  # type: ignore[arg-type, method-assign]

    media, _ = connect_call(client, calling_settings, keys)

    assert "Call 1: recording did not start: RuntimeError" in caplog.text
    assert client.app.state.calling.calls.get(1) is not None  # type: ignore[attr-defined]
    with client.websocket_connect(media, headers=keys.header()) as socket:
        socket.send_text(media_message(FRAME))
        with pytest.raises(WebSocketDisconnect):
            socket.receive_text()
    [context] = hooks.finished_contexts  # the call went on, marked as not recorded
    assert context.recording == "failed"


def test_failures_after_the_call_are_logged_not_raised(
    client: TestClient,
    calling_settings: Settings,
    keys: CallAutomationKeys,
    hooks: Hooks,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def failing_hang_up(call_connection_id: str) -> None:
        raise RuntimeError("already gone")

    async def failing_finish(record: CallRecord, context: CallContext) -> None:
        raise RuntimeError("database down")

    control(client.app).hang_up = failing_hang_up  # type: ignore[method-assign]
    client.app.state.calling.hooks.on_call_finished = failing_finish  # type: ignore[attr-defined]
    media, _ = connect_call(client, calling_settings, keys)

    with client.websocket_connect(media, headers=keys.header()) as socket:
        socket.send_text(media_message(FRAME))
        with pytest.raises(WebSocketDisconnect):
            socket.receive_text()

    assert "Call 1: hanging up failed: RuntimeError" in caplog.text
    assert "Call 1: finishing the call failed: RuntimeError" in caplog.text


@pytest.mark.parametrize("body", ["not json", '{"not": "an array"}'])
def test_deliveries_that_are_not_event_arrays_are_bad_requests(
    client: TestClient, calling_settings: Settings, keys: CallAutomationKeys, body: str
) -> None:
    answer = answer_browser_call(client, calling_settings)
    callback = answer["callback_url"].removeprefix("https://receptionist.example.com")

    assert client.post(event_grid_url(calling_settings), content=body).status_code == 400
    assert client.post(callback, content=body, headers=keys.header()).status_code == 400


def test_callback_events_that_are_not_call_automations_are_skipped(
    client: TestClient, calling_settings: Settings, keys: CallAutomationKeys
) -> None:
    answer = answer_browser_call(client, calling_settings)
    callback = answer["callback_url"].removeprefix("https://receptionist.example.com")
    body = [
        {"type": "Something.Else", "data": {}},
        {"type": "Microsoft.Communication.CallConnected"},
    ]

    assert client.post(callback, json=body, headers=keys.header()).status_code == 200
    assert control(client.app).recordings == []  # type: ignore[arg-type]


def test_unexpected_events_are_skipped(
    client: TestClient, calling_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    body = [
        {"eventType": "Microsoft.Communication.IncomingCall", "data": "not an object"},
        {"eventType": "Microsoft.Communication.IncomingCall", "data": {"to": {}}},
        {"eventType": "Microsoft.Communication.SomethingElse", "data": {}},
    ]

    response = client.post(event_grid_url(calling_settings), json=body)

    assert response.status_code == 200
    assert "Ignored an unexpected Microsoft.Communication.IncomingCall event" in caplog.text
    assert control(client.app).answers == []  # type: ignore[arg-type]
