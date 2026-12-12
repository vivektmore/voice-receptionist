"""Azure Communication Services events and requests as Azure sends them, for tests that
drive the calling routes through a test client. Placeholders only: never a real resource."""

import base64
import json
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from fakes.fake_acs import AGENT_ID, CALLER_ID, CallAutomationKeys, FakeCallControl
from receptionist import tokens
from receptionist.config import Settings

FRAME = bytes(range(256)) * 3 + bytes(192)  # 960 bytes: 20 ms of PCM16 at 24 kHz


def control(app: FastAPI) -> FakeCallControl:
    fake: FakeCallControl = app.state.calling.control
    return fake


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


def callback_event(
    kind: str, connection_id: str = "connection-1", **data: Any
) -> list[dict[str, Any]]:
    """One Call Automation callback; `data` adds to its payload (`operationContext`...)."""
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
                **data,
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


def connect_call(
    client: TestClient, settings: Settings, keys: CallAutomationKeys
) -> tuple[str, dict[str, str]]:
    answer = answer_browser_call(client, settings)
    callback = answer["callback_url"].removeprefix("https://receptionist.example.com")
    client.post(callback, json=callback_event("CallConnected"), headers=keys.header())
    return "/" + path_of(answer["media_url"]) + "?token=" + query_of(answer["media_url"])[
        "token"
    ], answer
