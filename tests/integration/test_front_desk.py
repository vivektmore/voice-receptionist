"""The front desk: handoffs ring the front desk page's ACS identity into the call, cards reach
the page, and a handoff nobody answers is stored as missed while the agent takes a message.
ACS is faked at its SDK boundary, the voice session is scripted, time is a fake clock and
the database is real."""

import faulthandler
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from starlette.websockets import WebSocketDisconnect

from fakes.acs_events import (
    FRAME,
    answer_browser_call,
    callback_event,
    connect_call,
    control,
    media_message,
)
from fakes.fake_acs import (
    DESK_ID,
    RESOURCE_ID,
    CallAutomationKeys,
    FakeCallControl,
    FakeIdentities,
)
from fakes.fake_clock import FakeClock
from fakes.fake_voice_session import FakeVoiceSession
from receptionist.acs import AcsTokenVerifier
from receptionist.call import (
    EMERGENCY_LINE,
    HOLD_LINES,
    MESSAGE_LINE,
    TRANSFER_LINE,
    CallRecord,
    HandoffSummary,
    TokenUsage,
    greeting_line,
)
from receptionist.call_page import SESSION_COOKIE
from receptionist.calling import CallContext, Calling
from receptionist.clinic import CLINIC_NAME
from receptionist.config import HANDOFF_RING_GRACE_SECONDS, Settings
from receptionist.db import AcsIdentity, Call, session_scope
from receptionist.front_desk import HANDOFF_CONTEXT, FrontDesk, FrontDeskStore
from receptionist.server import create_app
from receptionist.voice_session import (
    AgentTranscript,
    AudioOut,
    FunctionCall,
    UserTranscript,
    VoiceEvent,
)

NOTICE = (
    "Swanvik Dental Studio is a fictional dental clinic used as the reference business; "
    "all data is synthetic."
)
WAIT = 30  # seconds of real time a test may take before it counts as hung
# When the app gives up on a ring Call Automation never reported on.
BACKSTOP = 20 + HANDOFF_RING_GRACE_SECONDS
SUMMARY = HandoffSummary(
    reason="asked_for_person",
    urgency="routine",
    caller_name="Bo Chen",
    patient_id=7,
    caller_need="Wants to talk about a bill.",
    what_was_tried=["find_patient: found"],
    pending_appointment="Booking a checkup at 2027-01-12T10:00:00-05:00",
)
ASKED_FOR_PERSON = {
    "reason": "asked_for_person",
    "summary": "Wants to talk about a bill.",
    "urgency": "routine",
}
EMERGENCY = {"reason": "emergency", "summary": "Swollen jaw since today.", "urgency": "urgent"}

# Recording is off in these tests, so the greeting does not mention it.
GREETING = greeting_line(CLINIC_NAME, recorded=False)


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


class TakesAMessage(FakeVoiceSession):
    """Says its script once the caller's first audio has arrived, holding back the events
    from `after_message` on until the agent has said the message line."""

    def __init__(self, script: list[VoiceEvent], after_message: int | None) -> None:
        super().__init__(script)
        self.after_message = after_message
        self.heard = anyio.Event()
        self.message_said = anyio.Event()

    async def send_audio(self, pcm16: bytes) -> None:
        await super().send_audio(pcm16)
        if any(pcm16):
            self.heard.set()

    async def say(self, text: str) -> None:
        await super().say(text)
        if text.endswith(MESSAGE_LINE):
            self.message_said.set()

    async def events(self) -> AsyncIterator[VoiceEvent]:
        await self.heard.wait()
        for index, event in enumerate(self.script):
            if index == self.after_message:
                await self.message_said.wait()
            if self.closed:
                return
            self.deliver(index)
            yield event
        await anyio.sleep_forever()  # the call ends from our side


class Hooks:
    def __init__(self) -> None:
        self.finished: list[CallRecord] = []
        self.sessions: list[TakesAMessage] = []
        self.script: list[VoiceEvent] = []
        self.after_message: int | None = None

    async def on_call_finished(self, record: CallRecord, context: CallContext) -> None:
        self.finished.append(record)

    async def voice_session(self, settings: Settings) -> TakesAMessage:
        session = TakesAMessage(self.script, self.after_message)
        self.sessions.append(session)
        return session


def make_app(settings: Settings, engine: Engine, keys: CallAutomationKeys, hooks: Hooks) -> FastAPI:
    """The app as served, with ACS and Voice Live faked: the front desk is the real one."""
    app = create_app(settings, engine)
    calling: Calling = app.state.calling
    calling.control = FakeCallControl()
    calling.identities = FakeIdentities()
    calling.verifier = AcsTokenVerifier(settings.acs_resource_id, keys=keys.find)
    # The app's own hook, replaced as a later feature would: the front desk stays wired in.
    calling.hooks.on_call_finished = hooks.on_call_finished
    calling.hooks.voice_session_factory = hooks.voice_session
    return app


@pytest.fixture
def calling_settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"acs_resource_id": RESOURCE_ID})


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


@pytest.fixture
def owner(client: TestClient, calling_settings: Settings) -> TestClient:
    """The client, signed in as the owner."""
    key = calling_settings.access_key.get_secret_value()
    assert client.get(f"/front-desk?key={key}").status_code == 200
    return client


@pytest.fixture
def clock(client: TestClient) -> FakeClock:
    """A fake clock for the app's calls and rings; set before any call is answered."""
    fake = FakeClock()
    client.app.state.calling.clock = fake  # type: ignore[attr-defined]
    return fake


# --- Helpers ------------------------------------------------------------------------------


def desk_of(app: Any) -> FrontDesk:
    desk: FrontDesk = app.state.front_desk
    return desk


def identities(app: Any) -> FakeIdentities:
    fake: FakeIdentities = app.state.calling.identities
    return fake


def as_if_bridged(client: TestClient, call_id: int = 1) -> None:
    """Mark a call's media socket as open, so the bridge watchdog leaves it alone while a
    test drives the ring by hand."""
    client.app.state.calling.calls.get(call_id).bridged = True  # type: ignore[attr-defined]


def advance(client: TestClient, clock: FakeClock, seconds: float) -> None:
    assert client.portal is not None
    client.portal.call(clock.advance, seconds)


def eventually(condition: Callable[[], object], what: str) -> None:
    """Wait, in real time, for work the app does on worker threads (the database)."""
    deadline = time.monotonic() + 5
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.01)


def handoff_row(engine: Engine, call_id: int = 1) -> tuple[str | None, dict[str, Any] | None]:
    with session_scope(engine) as session:
        row = session.get(Call, call_id)
        assert row is not None
        return row.handoff_status, row.handoff_summary


def call_automation_says(
    client: TestClient, answer: dict[str, str], keys: CallAutomationKeys, kind: str, **data: Any
) -> None:
    callback = answer["callback_url"].removeprefix("https://receptionist.example.com")
    response = client.post(callback, json=callback_event(kind, **data), headers=keys.header())
    assert response.status_code == 200


def transfer(arguments: dict[str, str]) -> FunctionCall:
    return FunctionCall("c1", "transfer_to_front_desk", arguments)


def message_taking_script(arguments: dict[str, str]) -> tuple[list[VoiceEvent], int]:
    """The agent hands off, and, once it has said the message line, takes the message,
    says goodbye and ends the call."""
    return [
        AudioOut(FRAME),
        AgentTranscript("Let me connect you to our front desk."),
        transfer(arguments),
        UserTranscript("Bo Chen, 212 555 0101, about my bill.", final=True),
        AgentTranscript("Thank you, I will pass that on. Goodbye."),
        FunctionCall("c2", "end_call", {}),
    ], 3


def open_events(client: TestClient, *, origin: str | None = None) -> Any:
    """The page's events socket. The test client opens sockets as ws://, so it would not
    send the session cookie, which is Secure: it is sent by hand, as a browser would."""
    headers = {"cookie": f"{SESSION_COOKIE}={client.cookies.get(SESSION_COOKIE)}"}
    if origin is not None:
        headers["origin"] = origin
    return client.websocket_connect("/api/front-desk/events", headers=headers)


def receive_until(socket: Any, kind: str) -> dict[str, Any]:
    while True:
        event: dict[str, Any] = socket.receive_json()
        if event["type"] == kind:
            return event


# --- The brief's tests --------------------------------------------------------------------


def test_handoff_pushes_summary_and_requests_transfer(
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
    caplog: pytest.LogCaptureFixture,
) -> None:
    answer = answer_browser_call(owner, calling_settings)
    desk = desk_of(owner.app)
    assert owner.portal is not None
    caplog.set_level(logging.DEBUG)

    with open_events(owner) as page:
        outcome = owner.portal.start_task_soon(desk.hand_off, 1, SUMMARY)
        ringing = page.receive_json()
        eventually(lambda: control(owner.app).rings, "the ring")

        assert ringing == {
            "type": "ringing",
            "ringSeconds": 20,
            "callId": 1,
            "at": ringing["at"],
            "summary": SUMMARY.model_dump(mode="json"),
        }
        assert control(owner.app).rings == [
            {
                "call_connection_id": "connection-1",
                "target": DESK_ID,
                "invitation_timeout": 20,
                "operation_context": HANDOFF_CONTEXT,
            }
        ]
        # The front desk's identity was made on first need and kept in the database.
        assert identities(owner.app).identities_created == 1
        with session_scope(engine) as session:
            stored = session.get(AcsIdentity, "front-desk")
            assert stored is not None
            assert stored.raw_id == DESK_ID

        call_automation_says(
            owner, answer, keys, "AddParticipantFailed", operationContext=HANDOFF_CONTEXT
        )
        assert outcome.result(timeout=5) == "missed"
        assert receive_until(page, "missed")["callId"] == 1

    # Ids, reasons and urgency only: nothing on the card reaches the log.
    for personal in ("Bo Chen", "bill", "checkup"):
        assert personal not in caplog.text


def test_transfer_accepted_marks_answered(
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
    hooks: Hooks,
) -> None:
    hooks.script = [AudioOut(FRAME), transfer(ASKED_FOR_PERSON)]
    media, answer = connect_call(owner, calling_settings, keys)

    with (
        open_events(owner) as page,
        owner.websocket_connect(media, headers=keys.header()) as socket,
    ):
        socket.send_text(media_message(FRAME))
        socket.receive_text()  # the agent's words
        assert page.receive_json()["type"] == "ringing"
        eventually(lambda: control(owner.app).rings, "the ring")

        call_automation_says(
            owner, answer, keys, "AddParticipantSucceeded", operationContext=HANDOFF_CONTEXT
        )

        assert page.receive_json() == {"type": "answered", "callId": 1}
        with pytest.raises(WebSocketDisconnect):
            socket.receive_text()  # the app's leg is off the call

    eventually(lambda: hooks.finished, "the finished call")
    [record] = hooks.finished
    assert record.outcome == "handed_off"
    assert handoff_row(engine) == ("answered", record.handoff.model_dump(mode="json"))  # type: ignore[union-attr]
    # The app leaves; the caller and the front desk stay on the call.
    assert control(owner.app).leaves == ["connection-1"]
    assert control(owner.app).hang_ups == []
    assert control(owner.app).cancelled_rings == []
    [session] = hooks.sessions
    assert session.closed


def test_no_answer_in_20s_takes_message_and_marks_missed(
    clock: FakeClock,  # before `owner`: the session cookie is signed on the app's clock
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
    hooks: Hooks,
) -> None:
    hooks.script, hooks.after_message = message_taking_script(ASKED_FOR_PERSON)
    media, answer = connect_call(owner, calling_settings, keys)
    fake = control(owner.app)

    with (
        open_events(owner) as page,
        owner.websocket_connect(media, headers=keys.header()) as socket,
    ):
        socket.send_text(media_message(FRAME))
        socket.receive_text()
        ringing = page.receive_json()
        assert ringing["type"] == "ringing"
        eventually(lambda: fake.rings, "the ring")

        advance(owner, clock, 20)
        # Call Automation decides the miss: the app's own clock is only a backstop.
        assert fake.cancelled_rings == []
        assert hooks.sessions[0].said == [GREETING, HOLD_LINES[0]]

        call_automation_says(  # the 20 s invitation timed out
            owner, answer, keys, "AddParticipantFailed", operationContext=HANDOFF_CONTEXT
        )

        missed = receive_until(page, "missed")
        assert fake.cancelled_rings == []  # nothing left ringing to take back
        [session] = hooks.sessions
        eventually(lambda: ("c2", {"status": "ending"}) in session.function_results, "goodbye")
        assert session.said == [GREETING, HOLD_LINES[0], MESSAGE_LINE]
        advance(owner, clock, 1)  # the goodbye plays out before the call is hung up
        eventually(lambda: fake.hang_ups, "the hang-up")
        with pytest.raises(WebSocketDisconnect):
            socket.receive_text()

    assert fake.hang_ups == ["connection-1"]
    assert fake.leaves == []
    eventually(lambda: hooks.finished, "the finished call")
    [record] = hooks.finished
    assert record.outcome == "missed_handoff"
    assert ("caller", "Bo Chen, 212 555 0101, about my bill.") in [
        (turn.speaker, turn.text) for turn in record.transcript
    ]
    summary = record.handoff
    assert summary is not None
    assert summary.caller_need == "Wants to talk about a bill."
    assert missed["summary"] == summary.model_dump(mode="json")
    assert handoff_row(engine) == ("missed", summary.model_dump(mode="json"))


def test_missed_handoffs_listed_on_page_load(
    client: TestClient, calling_settings: Settings, engine: Engine
) -> None:
    started = datetime(2027, 1, 4, 14, 0, tzinfo=UTC)
    earlier = SUMMARY.model_copy(
        update={"caller_name": None, "caller_need": "<script>alert(1)</script>"}
    )
    with session_scope(engine) as session:
        session.add_all(
            [
                Call(
                    channel="browser",
                    started_at=started,
                    handoff_status="missed",
                    handoff_summary=earlier.model_dump(mode="json"),
                ),
                Call(
                    channel="phone",
                    started_at=started + timedelta(minutes=5),
                    handoff_status="missed",
                    handoff_summary=SUMMARY.model_dump(mode="json"),
                ),
                Call(
                    channel="browser",
                    started_at=started + timedelta(minutes=9),
                    handoff_status="answered",
                    handoff_summary=SUMMARY.model_copy(
                        update={"caller_name": "Answered Caller"}
                    ).model_dump(mode="json"),
                ),
            ]
        )
    key = calling_settings.access_key.get_secret_value()

    assert client.get("/front-desk").status_code == 401
    assert client.get("/front-desk?key=wrong").status_code == 401
    entry = client.get(f"/front-desk?key={key}", follow_redirects=False)
    assert entry.status_code == 303
    assert entry.headers["location"] == "/front-desk"
    page = client.get("/front-desk")

    assert page.status_code == 200
    text = page.text
    assert NOTICE in text
    # Newest first, with what the front desk needs to call back.
    assert text.index("Bo Chen") < text.index("Unknown caller")
    for fact in (
        "#2, Mon, Jan 4, 9:05 AM",
        "Asked for a person · Routine",
        "Patient",
        "#7",
        "Wants to talk about a bill.",
        "Booking a checkup at 2027-01-12T10:00:00-05:00",
        "find_patient: found",
    ):
        assert fact in text
    assert "Answered Caller" not in text
    assert "<script>alert(1)</script>" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    policy = page.headers["content-security-policy"]
    assert "connect-src 'self' wss://receptionist.example.com " in policy
    assert "script-src 'self' https://cdn.jsdelivr.net" in policy
    assert page.headers["x-frame-options"] == "DENY"
    assert client.get("/front-desk.js").status_code == 200


def test_emergency_handoff_says_911_line_before_the_desk_rings(
    clock: FakeClock,  # before `owner`: the session cookie is signed on the app's clock
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
    hooks: Hooks,
) -> None:
    hooks.script, hooks.after_message = message_taking_script(EMERGENCY)
    media, answer = connect_call(owner, calling_settings, keys)

    with owner.websocket_connect(media, headers=keys.header()) as socket:
        socket.send_text(media_message(FRAME))
        socket.receive_text()
        [session] = hooks.sessions
        eventually(lambda: session.said[1:], "the 911 line")
        assert session.said == [GREETING, EMERGENCY_LINE]
        assert not control(owner.app).rings
        advance(owner, clock, 10)  # the fake never says it back, so the call waits this long
        eventually(lambda: control(owner.app).rings, "the ring")

        call_automation_says(
            owner, answer, keys, "AddParticipantFailed", operationContext=HANDOFF_CONTEXT
        )

        eventually(lambda: MESSAGE_LINE in session.said, "the message line")
        socket.close()  # the caller hangs up after hearing it
        # Leaving the block would cancel the socket's handler, which a hang-up does not.
        advance(owner, clock, 1)
        eventually(lambda: hooks.finished, "the finished call")

    assert EMERGENCY_LINE == (
        "If this is severe, please call 911 or go to the nearest emergency room."
    )
    assert session.said == [GREETING, EMERGENCY_LINE, MESSAGE_LINE]
    assert control(owner.app).cancelled_rings == []  # Call Automation already gave up
    assert hooks.finished[0].outcome == "missed_handoff"
    status, summary = handoff_row(engine)
    assert status == "missed"
    assert summary is not None
    assert (summary["reason"], summary["urgency"]) == ("emergency", "urgent")


# --- Calls that end while the desk rings, and late answers --------------------------------


def test_a_caller_who_hangs_up_while_the_desk_rings_leaves_a_missed_handoff(
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
    hooks: Hooks,
) -> None:
    hooks.script = [AudioOut(FRAME), transfer(ASKED_FOR_PERSON)]
    media, _ = connect_call(owner, calling_settings, keys)

    with (
        open_events(owner) as page,
        owner.websocket_connect(media, headers=keys.header()) as socket,
    ):
        socket.send_text(media_message(FRAME))
        socket.receive_text()
        assert page.receive_json()["type"] == "ringing"
        eventually(lambda: control(owner.app).rings, "the ring")
        socket.close()
        missed = receive_until(page, "missed")
        # Leaving the block would cancel the socket's handler, which a hang-up does not.
        eventually(lambda: hooks.finished, "the finished call")

    assert missed["callId"] == 1
    assert control(owner.app).cancelled_rings == [("connection-1", "invitation-1")]
    [record] = hooks.finished
    assert record.outcome == "missed_handoff"
    assert handoff_row(engine) == ("missed", record.handoff.model_dump(mode="json"))  # type: ignore[union-attr]


@pytest.mark.parametrize("app_hook", ["replaced", "failing"])
def test_a_caller_who_hangs_up_during_the_transfer_line_leaves_a_missed_handoff(
    clock: FakeClock,  # before `owner`: the session cookie is signed on the app's clock
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
    hooks: Hooks,
    app_hook: str,
) -> None:
    """Through the app's own wiring: the front desk stores the handoff that never rang,
    whatever became of the app's replaceable `on_call_finished`."""

    async def failing(record: CallRecord, context: CallContext) -> None:
        raise RuntimeError("the app's hook broke")

    if app_hook == "failing":
        owner.app.state.calling.hooks.on_call_finished = failing  # type: ignore[attr-defined]
    hooks.script = [transfer(ASKED_FOR_PERSON)]  # the agent has not spoken: it says the line
    media, _ = connect_call(owner, calling_settings, keys)

    with owner.websocket_connect(media, headers=keys.header()) as socket:
        socket.send_text(media_message(FRAME))
        [session] = hooks.sessions
        eventually(lambda: session.said[1:], "the transfer line")
        socket.close()  # the caller hangs up before the line is over
        # Leaving the block would cancel the socket's handler, which a hang-up does not.
        eventually(lambda: handoff_row(engine)[0] is not None, "the stored handoff")

    assert session.said == [GREETING, TRANSFER_LINE]
    assert control(owner.app).rings == []  # the desk never rang
    status, summary = handoff_row(engine)
    assert status == "missed"
    assert summary is not None
    assert (summary["reason"], summary["caller_need"]) == (
        "asked_for_person",
        "Wants to talk about a bill.",
    )
    if app_hook == "replaced":
        eventually(lambda: hooks.finished, "the app's own hook")
        [record] = hooks.finished
        assert record.outcome == "missed_handoff"
        assert summary == record.handoff.model_dump(mode="json")  # type: ignore[union-attr]


def finished_record(outcome: str, handoff: HandoffSummary | None) -> CallRecord:
    return CallRecord(
        call_id=1,
        channel="phone",
        started_at=datetime(2027, 1, 4, 14, 0, tzinfo=UTC),
        ended_at=datetime(2027, 1, 4, 14, 1, tzinfo=UTC),
        duration_seconds=60,
        outcome=outcome,  # type: ignore[arg-type]
        handoff=handoff,
        transcript=[],
        usage=TokenUsage(),
        cost_usd=None,
    )


@pytest.mark.parametrize(
    ("outcome", "handoff", "expected"),
    [
        ("missed_handoff", SUMMARY, "missed"),  # the caller hung up before the desk rang
        ("time_limit", SUMMARY, "missed"),  # the hard stop cut the ring short
        ("error", SUMMARY, "missed"),
        ("handed_off", SUMMARY, None),  # stored by the ring itself
        ("completed", None, None),
    ],
)
def test_a_handoff_that_never_reached_the_desk_is_stored_from_the_record(
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    outcome: str,
    handoff: HandoffSummary | None,
    expected: str | None,
) -> None:
    answer_browser_call(owner, calling_settings)
    assert owner.portal is not None

    context = CallContext(
        call_id=1, channel="phone", call_connection_id=None, server_call_id=None, recording="off"
    )

    owner.portal.call(desk_of(owner.app).call_finished, finished_record(outcome, handoff), context)

    status, summary = handoff_row(engine)
    assert status == expected
    if expected is not None:
        assert summary == SUMMARY.model_dump(mode="json")


def test_without_word_from_call_automation_the_app_gives_up_after_a_grace(
    clock: FakeClock,  # before `owner`: the session cookie is signed on the app's clock
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
) -> None:
    answer_browser_call(owner, calling_settings)
    as_if_bridged(owner)
    assert owner.portal is not None
    outcome = owner.portal.start_task_soon(desk_of(owner.app).hand_off, 1, SUMMARY)
    eventually(lambda: control(owner.app).rings, "the ring")

    advance(owner, clock, BACKSTOP - 0.1)
    assert not outcome.done()
    assert control(owner.app).cancelled_rings == []

    advance(owner, clock, 0.1)

    assert outcome.result(timeout=5) == "missed"
    assert control(owner.app).cancelled_rings == [("connection-1", "invitation-1")]
    assert handoff_row(engine)[0] == "missed"


@pytest.mark.parametrize("seconds", [19.5, 21.0])
def test_a_desk_that_answers_at_the_end_of_the_ring_is_answered(
    clock: FakeClock,  # before `owner`: the session cookie is signed on the app's clock
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
    seconds: float,
) -> None:
    """An answer in the ring's last moments, its callback on time or a little late."""
    answer = answer_browser_call(owner, calling_settings)
    as_if_bridged(owner)
    assert owner.portal is not None
    outcome = owner.portal.start_task_soon(desk_of(owner.app).hand_off, 1, SUMMARY)
    eventually(lambda: control(owner.app).rings, "the ring")

    advance(owner, clock, seconds)
    call_automation_says(
        owner, answer, keys, "AddParticipantSucceeded", operationContext=HANDOFF_CONTEXT
    )

    assert outcome.result(timeout=5) == "answered"
    assert control(owner.app).cancelled_rings == []
    assert control(owner.app).removed == []
    assert handoff_row(engine)[0] == "answered"


def test_a_front_desk_that_answers_after_the_ring_was_given_up_is_taken_off(
    clock: FakeClock,  # before `owner`: the session cookie is signed on the app's clock
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
) -> None:
    answer = answer_browser_call(owner, calling_settings)
    as_if_bridged(owner)
    assert owner.portal is not None
    outcome = owner.portal.start_task_soon(desk_of(owner.app).hand_off, 1, SUMMARY)
    eventually(lambda: control(owner.app).rings, "the ring")

    advance(owner, clock, BACKSTOP)  # no word from Call Automation: the app gives up
    assert outcome.result(timeout=5) == "missed"
    call_automation_says(
        owner, answer, keys, "CancelAddParticipantFailed", operationContext=HANDOFF_CONTEXT
    )
    call_automation_says(
        owner, answer, keys, "AddParticipantSucceeded", operationContext=HANDOFF_CONTEXT
    )
    call_automation_says(  # told twice: taken off once
        owner, answer, keys, "AddParticipantSucceeded", operationContext=HANDOFF_CONTEXT
    )

    assert control(owner.app).removed == [("connection-1", DESK_ID)]
    assert handoff_row(engine)[0] == "missed"


def test_events_of_other_operations_and_calls_leave_the_ring_alone(
    clock: FakeClock,  # before `owner`: the session cookie is signed on the app's clock
    owner: TestClient,
    calling_settings: Settings,
    keys: CallAutomationKeys,
) -> None:
    answer = answer_browser_call(owner, calling_settings)
    assert owner.portal is not None
    outcome = owner.portal.start_task_soon(desk_of(owner.app).hand_off, 1, SUMMARY)
    eventually(lambda: control(owner.app).rings, "the ring")

    call_automation_says(owner, answer, keys, "AddParticipantSucceeded")  # someone else's
    call_automation_says(
        owner, answer, keys, "ParticipantsUpdated", operationContext=HANDOFF_CONTEXT
    )
    assert not outcome.done()
    call_automation_says(
        owner, answer, keys, "CancelAddParticipantSucceeded", operationContext=HANDOFF_CONTEXT
    )

    assert outcome.result(timeout=5) == "missed"
    assert control(owner.app).removed == []
    assert control(owner.app).cancelled_rings == []  # nothing left ringing to take back


def test_a_duplicate_answer_keeps_the_front_desk_on_the_call(
    owner: TestClient, calling_settings: Settings, keys: CallAutomationKeys
) -> None:
    answer = answer_browser_call(owner, calling_settings)
    assert owner.portal is not None
    outcome = owner.portal.start_task_soon(desk_of(owner.app).hand_off, 1, SUMMARY)
    eventually(lambda: control(owner.app).rings, "the ring")

    for _ in range(2):
        call_automation_says(
            owner, answer, keys, "AddParticipantSucceeded", operationContext=HANDOFF_CONTEXT
        )

    assert outcome.result(timeout=5) == "answered"
    assert control(owner.app).removed == []


# --- When ringing cannot start ------------------------------------------------------------


def test_a_ring_that_cannot_start_is_a_missed_handoff(
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def refused(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("ACS said no")

    answer_browser_call(owner, calling_settings)
    control(owner.app).add_participant = refused  # type: ignore[method-assign]
    assert owner.portal is not None

    assert owner.portal.call(desk_of(owner.app).hand_off, 1, SUMMARY) == "missed"
    # A call this process does not know has nothing to ring into.
    assert owner.portal.call(desk_of(owner.app).hand_off, 99, SUMMARY) == "missed"

    assert "Call 1: ringing the front desk failed: RuntimeError" in caplog.text
    assert "Call 99: no call to ring the front desk into" in caplog.text
    assert handoff_row(engine)[0] == "missed"


def test_a_handoff_that_cannot_be_stored_still_rings_out(
    clock: FakeClock,  # before `owner`: the session cookie is signed on the app's clock
    owner: TestClient,
    calling_settings: Settings,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def database_down(*args: Any) -> bool:
        raise RuntimeError("database down")

    async def stuck_cancel(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("already gone")

    answer_browser_call(owner, calling_settings)
    as_if_bridged(owner)
    desk = desk_of(owner.app)
    monkeypatch.setattr(desk.store, "mark", database_down)
    control(owner.app).cancel_add_participant = stuck_cancel  # type: ignore[method-assign]
    assert owner.portal is not None
    outcome = owner.portal.start_task_soon(desk.hand_off, 1, SUMMARY)
    eventually(lambda: control(owner.app).rings, "the ring")

    advance(owner, clock, BACKSTOP)

    assert outcome.result(timeout=5) == "missed"
    assert "Call 1: stopping the front desk's ring failed: RuntimeError" in caplog.text
    assert "Call 1: storing the handoff (missed) failed: RuntimeError" in caplog.text


def test_taking_a_late_answer_off_that_fails_is_logged(
    clock: FakeClock,  # before `owner`: the session cookie is signed on the app's clock
    owner: TestClient,
    calling_settings: Settings,
    keys: CallAutomationKeys,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def failing(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("gone")

    answer = answer_browser_call(owner, calling_settings)
    as_if_bridged(owner)
    control(owner.app).remove_participant = failing  # type: ignore[method-assign]
    assert owner.portal is not None
    outcome = owner.portal.start_task_soon(desk_of(owner.app).hand_off, 1, SUMMARY)
    eventually(lambda: control(owner.app).rings, "the ring")
    advance(owner, clock, BACKSTOP)
    outcome.result(timeout=5)

    call_automation_says(
        owner, answer, keys, "AddParticipantSucceeded", operationContext=HANDOFF_CONTEXT
    )

    assert "Call 1: taking the front desk off failed: RuntimeError" in caplog.text


# --- The page's identity, token and events ------------------------------------------------


def test_the_front_desk_identity_is_made_once_and_kept(
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
    hooks: Hooks,
) -> None:
    key = calling_settings.access_key.get_secret_value()
    first = make_app(calling_settings, engine, keys, hooks)
    with TestClient(first, base_url="https://testserver") as client:
        assert client.post("/api/front-desk/token").status_code == 401
        client.get(f"/front-desk?key={key}")
        token = client.post("/api/front-desk/token")
        client.post("/api/front-desk/token")

    assert token.status_code == 200
    assert token.json() == {
        "token": "desk-voip-token",
        "userId": DESK_ID,
        "expiresOn": "2027-01-04T15:00:00Z",
    }
    assert identities(first).identities_created == 1
    assert identities(first).tokens_issued == [DESK_ID, DESK_ID]

    # After a restart the stored identity is used again: the page's identity stays the same.
    second = make_app(calling_settings, engine, keys, hooks)
    with TestClient(second, base_url="https://testserver") as client:
        client.get(f"/front-desk?key={key}")
        assert client.post("/api/front-desk/token").json()["userId"] == DESK_ID
    assert identities(second).identities_created == 0


def test_an_identity_stored_first_by_another_process_is_kept(engine: Engine) -> None:
    store = FrontDeskStore(engine)

    async def race() -> tuple[str, str]:
        return await store.keep_identity("8:acs:first"), await store.keep_identity("8:acs:second")

    assert anyio.run(race) == ("8:acs:first", "8:acs:first")


@pytest.mark.parametrize("problem", ["no-cookie", "other-site"])
def test_the_events_socket_is_for_the_owners_page_only(
    client: TestClient, calling_settings: Settings, problem: str
) -> None:
    if problem == "other-site":
        key = calling_settings.access_key.get_secret_value()
        client.get(f"/front-desk?key={key}")

    with (
        pytest.raises(WebSocketDisconnect) as refused,
        open_events(client, origin="https://attacker.example.net")
        if problem == "other-site"
        else client.websocket_connect("/api/front-desk/events") as socket,
    ):
        socket.receive_json()

    assert refused.value.code == 1008
    assert client.get("/front-desk.js").status_code == (401 if problem == "no-cookie" else 200)


def test_a_page_opened_while_the_desk_rings_sees_the_card(
    owner: TestClient, calling_settings: Settings, keys: CallAutomationKeys
) -> None:
    answer = answer_browser_call(owner, calling_settings)
    assert owner.portal is not None
    outcome = owner.portal.start_task_soon(desk_of(owner.app).hand_off, 1, SUMMARY)
    eventually(lambda: control(owner.app).rings, "the ring")

    with open_events(owner, origin="https://receptionist.example.com") as page:
        ringing = page.receive_json()
        call_automation_says(
            owner, answer, keys, "AddParticipantSucceeded", operationContext=HANDOFF_CONTEXT
        )
        assert page.receive_json() == {"type": "answered", "callId": 1}

    assert (ringing["type"], ringing["callId"]) == ("ringing", 1)
    assert outcome.result(timeout=5) == "answered"


def test_a_page_that_does_not_keep_up_loses_events_not_calls(
    owner: TestClient, calling_settings: Settings, keys: CallAutomationKeys
) -> None:
    desk = desk_of(owner.app)
    assert owner.portal is not None

    async def flood() -> int:
        async with desk.pages.subscribe() as events:
            for number in range(100):
                desk.pages.publish({"type": "test", "n": number})
            received = 0
            while True:
                try:
                    events.receive_nowait()
                except anyio.WouldBlock:
                    return received
                received += 1

    assert owner.portal.call(flood) == 32
