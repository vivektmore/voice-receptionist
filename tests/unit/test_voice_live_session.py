"""`AzureVoiceLiveSession` over a fake connection: what it sends, what it yields, how it
connects. No network: the connect function is injected."""

import base64
import json
from collections.abc import Mapping
from typing import Any

import anyio
import pytest
from azure.ai.voicelive.aio import ConnectionClosed
from azure.core.exceptions import AzureError

from receptionist import voice_session
from receptionist.config import Settings
from receptionist.voice_session import (
    AudioOut,
    AzureVoiceLiveSession,
    FunctionCall,
    SessionError,
    VoiceLiveUnavailable,
    VoiceSession,
)

pytestmark = pytest.mark.anyio


class FakeConnection:
    """Records sent events and replays scripted server messages."""

    def __init__(
        self,
        incoming: list[Mapping[str, Any] | bytes | Exception] | None = None,
        failed_sends: int = 0,
    ) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming = list(incoming or [])
        self.failed_sends = failed_sends
        self.closed = 0

    async def send(self, event: Mapping[str, Any]) -> None:
        if self.failed_sends:
            self.failed_sends -= 1
            raise AzureError("send failed")
        self.sent.append(dict(event))

    async def recv_bytes(self) -> bytes:
        if not self.incoming:
            raise ConnectionClosed(1000, "closed")
        item = self.incoming.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, bytes):
            return item
        return json.dumps(item).encode()

    async def close(self) -> None:
        self.closed += 1


class Connector:
    """A connect function that fails a set number of times before succeeding."""

    def __init__(self, connection: FakeConnection, failures: int = 0) -> None:
        self.connection = connection
        self.failures = failures
        self.attempts = 0

    async def __call__(self) -> FakeConnection:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise AzureError("connection refused")
        return self.connection


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _session(
    settings: Settings, connector: Connector, sleeps: Sleeps | None = None, **kwargs: Any
) -> AzureVoiceLiveSession:
    return AzureVoiceLiveSession(
        settings,
        instructions="Be helpful.",
        connect=connector,
        sleep=sleeps or Sleeps(),
        clock=lambda: 1.0,
        **kwargs,
    )


def _function_call_done(*call_ids: str) -> dict[str, Any]:
    return {
        "type": "response.done",
        "response": {
            "status": "completed",
            "output": [
                {
                    "type": "function_call",
                    "status": "completed",
                    "name": "find_patient",
                    "call_id": call_id,
                    "arguments": "{}",
                }
                for call_id in call_ids
            ],
        },
    }


async def test_open_sends_the_session_configuration_first(settings: Settings) -> None:
    connection = FakeConnection()
    session = _session(settings, Connector(connection))

    async with session as opened:
        assert opened is session

    update = connection.sent[0]
    assert update["type"] == "session.update"
    assert update["session"]["instructions"] == "Be helpful."
    assert update["session"]["voice"]["name"] == settings.voice_live_voice
    assert "transfer_to_front_desk" in {tool["name"] for tool in update["session"]["tools"]}
    assert connection.closed == 1


async def test_default_instructions_are_the_clinic_prompt(settings: Settings) -> None:
    connection = FakeConnection()
    session = AzureVoiceLiveSession(settings, connect=Connector(connection))

    await session.open()

    assert "Swanvik Dental Studio" in connection.sent[0]["session"]["instructions"]


async def test_session_sends_audio_speech_and_results(settings: Settings) -> None:
    connection = FakeConnection()
    session: VoiceSession = _session(settings, Connector(connection))
    assert isinstance(session, AzureVoiceLiveSession)
    await session.open()

    await session.send_audio(b"\x00\x01")
    await session.say("Please hold.")
    await session.send_function_result("call_1", {"status": "found"})

    types = [event["type"] for event in connection.sent[1:]]
    assert types == [
        "input_audio_buffer.append",
        "response.create",
        "conversation.item.create",
        "response.create",
    ]
    assert connection.sent[1]["audio"] == base64.b64encode(b"\x00\x01").decode()
    assert connection.sent[3]["item"]["call_id"] == "call_1"


async def test_next_response_waits_for_every_pending_result(settings: Settings) -> None:
    connection = FakeConnection([_function_call_done("call_1", "call_2")])
    session = _session(settings, Connector(connection))
    await session.open()

    calls = [event async for event in session.events()]
    assert [c.call_id for c in calls if isinstance(c, FunctionCall)] == ["call_1", "call_2"]

    await session.send_function_result("call_1", {"ok": True})
    assert [event["type"] for event in connection.sent[1:]] == ["conversation.item.create"]

    await session.send_function_result("call_2", {"ok": True})
    assert [event["type"] for event in connection.sent[1:]] == [
        "conversation.item.create",
        "conversation.item.create",
        "response.create",
    ]


async def test_events_end_when_the_connection_closes(settings: Settings) -> None:
    audio = {"type": "response.audio.delta", "delta": base64.b64encode(b"\x07").decode()}
    connection = FakeConnection([audio, b"not json", b"[1]", {"type": "session.updated"}])
    session = _session(settings, Connector(connection))
    await session.open()

    events = [event async for event in session.events()]

    assert events == [AudioOut(b"\x07")]


async def test_a_broken_connection_ends_events_with_an_error(settings: Settings) -> None:
    connection = FakeConnection([AzureError("socket reset")])
    session = _session(settings, Connector(connection))
    await session.open()

    events = [event async for event in session.events()]

    assert events == [SessionError("The Voice Live connection was lost.")]


async def test_using_a_session_before_open_is_an_error(settings: Settings) -> None:
    session = _session(settings, Connector(FakeConnection()))

    with pytest.raises(RuntimeError, match="not open"):
        await session.send_audio(b"\x00")


async def test_close_is_idempotent(settings: Settings) -> None:
    connection = FakeConnection()
    session = _session(settings, Connector(connection))
    await session.open()

    await session.close()
    await session.close()

    assert connection.closed == 1


async def test_connect_retries_with_backoff(settings: Settings) -> None:
    connector = Connector(FakeConnection(), failures=2)
    sleeps = Sleeps()

    await _session(settings, connector, sleeps).open()

    assert connector.attempts == 3
    assert sleeps.calls == [0.5, 1.0]


async def test_a_failed_configuration_closes_the_connection_and_retries(
    settings: Settings,
) -> None:
    connection = FakeConnection(failed_sends=1)
    connector = Connector(connection)

    await _session(settings, connector).open()

    assert connector.attempts == 2
    assert connection.closed == 1
    assert [event["type"] for event in connection.sent] == ["session.update"]


async def test_connect_gives_up_after_three_tries(settings: Settings) -> None:
    connector = Connector(FakeConnection(), failures=3)
    sleeps = Sleeps()

    with pytest.raises(VoiceLiveUnavailable) as raised:
        await _session(settings, connector, sleeps).open()

    assert connector.attempts == 3
    assert sleeps.calls == [0.5, 1.0]
    assert raised.value.__cause__ is None
    assert settings.voice_live_api_key.get_secret_value() not in str(raised.value)


async def test_connect_gives_up_when_the_time_budget_runs_out(settings: Settings) -> None:
    async def hang() -> FakeConnection:
        await anyio.sleep_forever()
        raise AssertionError  # unreachable

    session = AzureVoiceLiveSession(
        settings, instructions="x", connect=hang, connect_budget_seconds=0.05
    )

    with anyio.fail_after(2), pytest.raises(VoiceLiveUnavailable):
        await session.open()


def test_the_api_key_never_shows_in_repr(settings: Settings) -> None:
    session = _session(settings, Connector(FakeConnection()))

    assert settings.voice_live_api_key.get_secret_value() not in repr(session)
    assert settings.voice_live_api_key.get_secret_value() not in repr(vars(session))


async def test_sdk_connect_passes_key_model_and_api_version(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    connection = FakeConnection()

    class Manager:
        async def __aenter__(self) -> FakeConnection:
            return connection

    def fake_connect(**kwargs: Any) -> Manager:
        seen.update(kwargs)
        return Manager()

    monkeypatch.setattr(voice_session, "connect", fake_connect)

    assert await voice_session.sdk_connector(settings)() is connection
    assert seen["endpoint"] == settings.voice_live_endpoint
    assert seen["model"] == settings.voice_live_model
    assert seen["api_version"] == voice_session.VOICE_LIVE_API_VERSION
    assert seen["credential"].key == settings.voice_live_api_key.get_secret_value()


async def test_smoke_check_reports_the_first_event(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    audio = {"type": "response.audio.delta", "delta": base64.b64encode(b"\x07").decode()}
    connection = FakeConnection([{"type": "session.updated"}, audio])
    session = _session(settings, Connector(connection))

    assert await voice_session.smoke(session) == 0

    assert "First event: AudioOut" in capsys.readouterr().out
    sent = [event["type"] for event in connection.sent]
    assert sent == ["session.update", "input_audio_buffer.append", "response.create"]
    assert len(base64.b64decode(connection.sent[1]["audio"])) == 48_000  # 1 s at 24 kHz


async def test_smoke_check_fails_without_events(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    session = _session(settings, Connector(FakeConnection()))

    assert await voice_session.smoke(session) == 1
    assert "No event" in capsys.readouterr().out


def test_main_requires_the_smoke_flag() -> None:
    with pytest.raises(SystemExit) as raised:
        voice_session.main([])
    assert raised.value.code == 2


def test_main_runs_the_smoke_check(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    audio = {"type": "response.audio.delta", "delta": base64.b64encode(b"\x07").decode()}
    connection = FakeConnection([audio])
    monkeypatch.setattr(voice_session, "load_settings", lambda: settings)
    monkeypatch.setattr(voice_session, "sdk_connector", lambda _s: Connector(connection))

    with pytest.raises(SystemExit) as raised:
        voice_session.main(["--smoke"])

    assert raised.value.code == 0
    assert "First event: AudioOut" in capsys.readouterr().out
