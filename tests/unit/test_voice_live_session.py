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
    ResponseStarted,
    ResponseTracker,
    SessionError,
    VoiceLiveUnavailable,
    VoiceSession,
)

pytestmark = pytest.mark.anyio


class FakeConnection:
    """Records sent events and replays scripted server messages. Once the script runs out it
    waits, like an open socket, until `close()`; then it reports a normal close."""

    def __init__(
        self,
        incoming: list[Mapping[str, Any] | bytes | Exception] | None = None,
        failed_sends: int = 0,
        sends_hang: bool = False,
        error_after_close: Exception | None = None,
    ) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming = list(incoming or [])
        self.failed_sends = failed_sends
        self.sends_hang = sends_hang
        self.error_after_close = error_after_close or ConnectionClosed(1000, "closed")
        self.closed = 0
        self._closed_event = anyio.Event()

    async def send(self, event: Mapping[str, Any]) -> None:
        if self.sends_hang:
            await anyio.sleep_forever()
        if self.failed_sends:
            self.failed_sends -= 1
            raise AzureError("send failed")
        self.sent.append(dict(event))

    async def recv_bytes(self) -> bytes:
        if not self.incoming:
            await self._closed_event.wait()
            raise self.error_after_close
        item = self.incoming.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, bytes):
            return item
        return json.dumps(item).encode()

    async def close(self) -> None:
        await anyio.lowlevel.checkpoint()  # a real close awaits the socket
        self.closed += 1
        self._closed_event.set()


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
    connection = FakeConnection(
        [_function_call_done("call_1", "call_2"), ConnectionClosed(1000, "")]
    )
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


async def test_results_answered_as_each_call_arrives_still_start_one_response(
    settings: Settings,
) -> None:
    connection = FakeConnection([_function_call_done("call_1", "call_2")])
    session = _session(settings, Connector(connection))
    answered: list[str] = []

    async with session:
        async for event in session.events():
            if isinstance(event, FunctionCall):
                await session.send_function_result(event.call_id, {"ok": True})
                answered.append(event.call_id)
                if len(answered) == 2:
                    break

    assert answered == ["call_1", "call_2"]
    sent = connection.sent[1:]
    assert [event["type"] for event in sent] == [
        "conversation.item.create",
        "conversation.item.create",
        "response.create",
    ]
    assert [event["item"]["call_id"] for event in sent[:2]] == ["call_1", "call_2"]


def _response(kind: str, response_id: str) -> dict[str, Any]:
    status = "in_progress" if kind == "created" else "completed"
    return {"type": f"response.{kind}", "response": {"id": response_id, "status": status}}


def test_response_tracker_follows_the_service_and_our_own_requests() -> None:
    tracker = ResponseTracker()
    assert not tracker.active

    tracker.observe(_response("created", "r1"))  # the service started one (turn detection)
    assert tracker.active
    tracker.observe(_response("done", "r1"))
    assert not tracker.active

    tracker.create_sent()  # asked for one: running as soon as the service reads the request
    assert tracker.active
    tracker.observe(_response("created", "r2"))
    assert tracker.active
    tracker.observe(_response("done", "r2"))
    assert not tracker.active


def test_response_tracker_forgets_cancelled_responses() -> None:
    tracker = ResponseTracker()
    tracker.observe(_response("created", "r1"))
    tracker.create_sent()

    tracker.cancel_sent()

    assert not tracker.active
    tracker.create_sent()  # what we say next
    tracker.observe(_response("done", "r1"))  # the cancelled one ends late
    assert tracker.active
    tracker.observe(_response("created", "r3"))
    tracker.observe(_response("done", "r3"))
    assert not tracker.active


def test_response_tracker_ignores_other_events() -> None:
    tracker = ResponseTracker()

    tracker.observe({"type": "response.audio.delta", "response_id": "r1"})
    tracker.observe({"type": "response.created"})  # no id: still counts as running
    assert tracker.active
    tracker.observe({"type": "response.done", "response": None})
    assert not tracker.active


async def _events_until_closed(session: AzureVoiceLiveSession) -> list[Any]:
    return [event async for event in session.events()]


async def test_say_cuts_off_a_response_in_progress_first(settings: Settings) -> None:
    connection = FakeConnection([_response("created", "r1"), ConnectionClosed(1000, "")])
    session = _session(settings, Connector(connection))
    await session.open()
    events = await _events_until_closed(session)
    assert events[0] == ResponseStarted()

    await session.say("Let me transfer you.")

    assert [event["type"] for event in connection.sent[1:]] == [
        "response.cancel",
        "response.create",
    ]
    assert connection.sent[2]["response"]["pre_generated_assistant_message"]


async def test_say_after_the_response_ended_cancels_nothing(settings: Settings) -> None:
    connection = FakeConnection(
        [_response("created", "r1"), _response("done", "r1"), ConnectionClosed(1000, "")]
    )
    session = _session(settings, Connector(connection))
    await session.open()
    await _events_until_closed(session)

    await session.say("Let me transfer you.")

    assert [event["type"] for event in connection.sent[1:]] == ["response.create"]


async def test_say_right_after_a_result_started_a_response_cancels_it(
    settings: Settings,
) -> None:
    connection = FakeConnection()
    session = _session(settings, Connector(connection))
    await session.open()

    await session.send_function_result("call_1", {"ok": True})
    await session.say("Let me transfer you.")
    await session.say("Still there?")  # cuts off our own line too

    assert [event["type"] for event in connection.sent[1:]] == [
        "conversation.item.create",
        "response.create",
        "response.cancel",
        "response.create",
        "response.cancel",
        "response.create",
    ]


async def test_a_result_sent_without_respond_starts_no_response(settings: Settings) -> None:
    connection = FakeConnection(
        [_function_call_done("call_1", "call_2"), ConnectionClosed(1000, "")]
    )
    session = _session(settings, Connector(connection))
    await session.open()
    await _events_until_closed(session)

    await session.send_function_result("call_1", {"ok": True})
    await session.send_function_result("call_2", {"error": "transferring"}, respond=False)
    await session.say("Let me transfer you.")

    assert [event["type"] for event in connection.sent[1:]] == [
        "conversation.item.create",
        "conversation.item.create",
        "response.create",
    ]
    assert "pre_generated_assistant_message" in connection.sent[3]["response"]


async def test_a_result_without_respond_still_clears_the_pending_gate(
    settings: Settings,
) -> None:
    connection = FakeConnection(
        [_function_call_done("call_1"), _function_call_done("call_2"), ConnectionClosed(1000, "")]
    )
    session = _session(settings, Connector(connection))
    await session.open()
    await _events_until_closed(session)

    await session.send_function_result("call_1", {"ok": True}, respond=False)
    await session.send_function_result("call_2", {"ok": True})

    assert [event["type"] for event in connection.sent[1:]] == [
        "conversation.item.create",
        "conversation.item.create",
        "response.create",
    ]


async def test_unreadable_messages_are_skipped(settings: Settings) -> None:
    audio = {"type": "response.audio.delta", "delta": base64.b64encode(b"\x07").decode()}
    connection = FakeConnection(
        [audio, b"not json", b"[1]", {"type": "session.updated"}, ConnectionClosed(1006, "")]
    )
    session = _session(settings, Connector(connection))
    await session.open()

    events = [event async for event in session.events()]

    assert events == [AudioOut(b"\x07"), SessionError("The Voice Live connection was lost.")]


@pytest.mark.parametrize("code", [1000, 1006, 1011])
async def test_a_connection_the_service_drops_ends_events_with_an_error(
    settings: Settings, caplog: pytest.LogCaptureFixture, code: int
) -> None:
    audio = {"type": "response.audio.delta", "delta": base64.b64encode(b"\x07").decode()}
    connection = FakeConnection([audio, ConnectionClosed(code, "reason-text")])
    session = _session(settings, Connector(connection))
    await session.open()

    events = [event async for event in session.events()]

    assert events == [AudioOut(b"\x07"), SessionError("The Voice Live connection was lost.")]
    assert f"code {code}" in caplog.text
    assert "reason-text" not in caplog.text


@pytest.mark.parametrize(
    "error_after_close", [ConnectionClosed(1000, "closed"), AzureError("socket closed")]
)
async def test_closing_the_session_ends_events_quietly(
    settings: Settings, caplog: pytest.LogCaptureFixture, error_after_close: Exception
) -> None:
    audio = {"type": "response.audio.delta", "delta": base64.b64encode(b"\x07").decode()}
    connection = FakeConnection([audio], error_after_close=error_after_close)
    session = _session(settings, Connector(connection))
    await session.open()
    events: list[Any] = []

    async def consume() -> None:
        events.extend([event async for event in session.events()])

    with anyio.fail_after(2):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(consume)
            await anyio.wait_all_tasks_blocked()
            await session.close()

    assert events == [AudioOut(b"\x07")]
    assert "lost" not in caplog.text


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


async def test_a_configuration_cut_off_by_the_time_budget_still_closes_the_connection(
    settings: Settings,
) -> None:
    connection = FakeConnection(sends_hang=True)
    session = _session(settings, Connector(connection), connect_budget_seconds=0.05)

    with anyio.fail_after(2), pytest.raises(VoiceLiveUnavailable):
        await session.open()

    assert connection.closed == 1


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

    assert await voice_session.smoke(session, wait_seconds=0.05) == 1
    assert "No event" in capsys.readouterr().out


async def test_smoke_check_fails_when_the_first_event_is_an_error(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    connection = FakeConnection([{"type": "error", "error": {"message": "Bad model"}}])
    session = _session(settings, Connector(connection))

    assert await voice_session.smoke(session) == 1
    assert "Voice Live reported an error: Bad model" in capsys.readouterr().out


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
