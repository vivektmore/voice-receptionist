"""Which calls are answered, the addresses handed to Azure, and the owner's command line."""

import logging

import anyio
import anyio.lowlevel
import pytest

from fakes.fake_acs import AGENT_ID, CALLER_ID, FakeCallControl, FakeIdentities
from fakes.fake_clock import START, FakeClock
from receptionist import tokens
from receptionist.acs import AcsTokenVerifier, CallbackEvent, IncomingCall, Party, RecordingReady
from receptionist.call import CallRecord, HandoffSummary, TokenUsage, TranscriptTurn
from receptionist.calling import (
    BRIDGE_TIMEOUT_SECONDS,
    AbandonedCall,
    ActiveCall,
    Admission,
    CallContext,
    Calling,
    CallingHooks,
    CallRegistry,
    _close_quietly,
    admit,
    log_abandoned_call,
    log_call_event,
    log_finished_call,
    log_recording,
    main,
    no_front_desk,
    open_voice_live,
)
from receptionist.config import Settings

CLINIC = "+12125550100"
ALLOWED = "+12125550142"


def browser(to: str = AGENT_ID, caller: str = CALLER_ID) -> IncomingCall:
    return IncomingCall(
        to=Party(raw_id=to, phone_number=None),
        caller=Party(raw_id=caller, phone_number=None),
        incoming_call_context="context",
        server_call_id=None,
    )


def phone_call(to: str = CLINIC, caller: str = ALLOWED) -> IncomingCall:
    return IncomingCall(
        to=Party(raw_id=f"4:{to}", phone_number=to),
        caller=Party(raw_id=f"4:{caller}", phone_number=caller),
        incoming_call_context="context",
        server_call_id=None,
    )


@pytest.fixture
def phone_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"acs_phone_number": CLINIC, "allowed_caller_numbers": [ALLOWED]}
    )


def test_the_call_page_is_answered(settings: Settings) -> None:
    assert admit(browser(), settings, AGENT_ID) == Admission("answer", "browser", "the call page")


@pytest.mark.parametrize(
    "call",
    [browser(to="8:acs:example_desk"), browser(caller="4:+12125550142")],
    ids=["other-identity", "phone-caller-to-the-agent"],
)
def test_calls_to_anyone_else_are_left_alone(settings: Settings, call: IncomingCall) -> None:
    assert admit(call, settings, AGENT_ID).action == "ignore"


def test_an_allowed_caller_to_the_clinic_number_is_answered(phone_settings: Settings) -> None:
    assert admit(phone_call(caller="+1 (212) 555-0142"), phone_settings, None) == Admission(
        "answer", "phone", "an allowed caller"
    )


@pytest.mark.parametrize(
    ("call", "reason"),
    [
        (phone_call(to="+12125550101"), "a number that is not the clinic's"),
        (phone_call(caller="+12125550199"), "a caller who is not on the allow list"),
        (phone_call(caller="anonymous"), "a caller who is not on the allow list"),
    ],
)
def test_other_phone_calls_are_rejected(
    phone_settings: Settings, call: IncomingCall, reason: str
) -> None:
    assert admit(call, phone_settings, None) == Admission("reject", None, reason)


def test_phone_calls_are_rejected_while_phone_calling_is_off(settings: Settings) -> None:
    assert admit(phone_call(), settings, None) == Admission("reject", None, "phone calling is off")


def test_an_empty_allow_list_lets_no_phone_call_through(phone_settings: Settings) -> None:
    settings = phone_settings.model_copy(update={"allowed_caller_numbers": []})

    assert admit(phone_call(), settings, None).action == "reject"


def test_the_kill_switch_rejects_calls_that_would_be_answered(phone_settings: Settings) -> None:
    paused = phone_settings.model_copy(update={"automation_paused": True})
    rejected = Admission("reject", None, "automation is paused")

    assert admit(phone_call(caller="+1 (212) 555-0142"), paused, None) == rejected
    assert admit(browser(), paused, AGENT_ID) == rejected
    assert admit(browser(to="8:acs:example_desk"), paused, AGENT_ID).action == "ignore"


def make_calling(settings: Settings) -> Calling:
    async def no_tools(call_id: int, name: str, arguments: dict[str, object]) -> object:
        raise AssertionError("no tools here")

    return Calling(
        settings=settings,
        hooks=CallingHooks(),
        control=FakeCallControl(),
        identities=FakeIdentities(),
        verifier=AcsTokenVerifier(None),
        store=None,  # type: ignore[arg-type]
        tools=no_tools,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("base", "callback", "media"),
    [
        (
            "https://receptionist.example.com/",
            "https://receptionist.example.com/",
            "wss://receptionist.example.com/",
        ),
        ("http://localhost:8000", "http://localhost:8000/", "ws://localhost:8000/"),
    ],
)
def test_addresses_carry_a_token_for_their_own_purpose_and_call(
    settings: Settings, base: str, callback: str, media: str
) -> None:
    calling = make_calling(settings.model_copy(update={"public_base_url": base}))

    callback_url = calling.callback_url(3)
    media_url = calling.media_url(3)

    assert callback_url.startswith(f"{callback}api/events/callback?call=3&token=")
    assert media_url.startswith(f"{media}media/3?token=")
    callback_token = callback_url.rsplit("token=", 1)[1]
    media_token = media_url.rsplit("token=", 1)[1]
    assert calling.accepts("callback", 3, callback_token)
    assert calling.accepts("media", 3, media_token)
    assert not calling.accepts("media", 3, callback_token)
    assert not calling.accepts("callback", 4, callback_token)


def test_repeated_deliveries_are_recognised_and_old_calls_forgotten() -> None:
    registry = CallRegistry()

    assert registry.first_delivery("context-0")
    assert not registry.first_delivery("context-0")
    for number in range(1, 1001):
        registry.first_delivery(f"context-{number}")
    assert registry.first_delivery("context-0")  # long forgotten


def test_the_event_grid_address_is_printed_for_the_owner(
    full_env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], settings: Settings
) -> None:
    main(["event-grid-url"])

    secret = tokens.webhook_secret(settings.access_key)
    assert capsys.readouterr().out == (
        f"https://receptionist.example.com/api/events/incoming?token={secret}\n"
    )


@pytest.mark.anyio
async def test_the_default_hooks_log_and_miss_the_handoff(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    caplog.set_level(logging.DEBUG, logger="receptionist.calling")
    context = CallContext(
        call_id=5, channel="phone", call_connection_id="c", server_call_id="s", recording="failed"
    )
    summary = HandoffSummary(reason="asked_for_person", urgency="routine")
    record = CallRecord(
        call_id=5,
        channel="phone",
        started_at=START,
        ended_at=START,
        duration_seconds=12.0,
        outcome="completed",
        handoff=None,
        transcript=[TranscriptTurn(speaker="caller", text="My name is Jane.", at_seconds=1)],
        usage=TokenUsage(),
        cost_usd=None,
    )
    recording = RecordingReady(
        call_id=5,
        server_call_id="s",
        recording_id="r",
        content_locations=["https://storage.example.com/a"],
        metadata_locations=[],
        duration_ms=1,
    )

    assert await no_front_desk(context)(summary) == "missed"
    await log_finished_call(record, context)
    await log_recording(recording)
    await log_call_event(context, CallbackEvent("CallConnected", "c", "s", {}))

    assert "Call 5: no front desk to ring" in caplog.text
    assert "Call 5 finished (phone): outcome=completed duration_s=12.0 recording=failed" in (
        caplog.text
    )
    assert "Recording r ready for call 5 (1 files)" in caplog.text
    assert "Call 5: CallConnected" in caplog.text
    assert "Jane" not in caplog.text
    assert "storage.example.com" not in caplog.text


@pytest.mark.anyio
async def test_the_default_voice_session_is_voice_live_opened(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    opened: list[Settings] = []

    class Opened:
        def __init__(self, settings: Settings) -> None:
            self.settings = settings

        async def open(self) -> None:
            opened.append(self.settings)

    monkeypatch.setattr("receptionist.calling.AzureVoiceLiveSession", Opened)

    session = await open_voice_live(settings)

    assert isinstance(session, Opened)
    assert opened == [settings]


@pytest.mark.anyio
async def test_the_agent_identity_is_made_once(settings: Settings) -> None:
    calling = make_calling(settings)

    assert await calling.agent_id() == AGENT_ID
    assert await calling.agent_id() == AGENT_ID
    identities: FakeIdentities = calling.identities  # type: ignore[assignment]
    assert identities.agents_created == 1


@pytest.mark.anyio
async def test_an_agent_identity_from_the_settings_is_used_as_it_is(settings: Settings) -> None:
    calling = make_calling(settings.model_copy(update={"acs_agent_identity": "8:acs:fixed_1"}))

    assert await calling.agent_id() == "8:acs:fixed_1"
    identities: FakeIdentities = calling.identities  # type: ignore[assignment]
    assert identities.agents_created == 0


@pytest.mark.anyio
async def test_a_call_that_was_never_answered_is_not_hung_up(settings: Settings) -> None:
    calling = make_calling(settings)
    active = ActiveCall(call_id=4, channel="phone", caller_id=None, callback_url="")

    await calling._hang_up(active)

    control: FakeCallControl = calling.control  # type: ignore[assignment]
    assert control.hang_ups == []


# --- Calls that never bridge, and the hard cap --------------------------------------------


class FakeStore:
    """Numbers calls from 1; `failures` makes the next calls to `start` fail. Server call ids
    are kept in `server_calls`; `lookups_fail` makes finding a call by one fail."""

    def __init__(self, failures: int = 0) -> None:
        self.started = 0
        self.failures = failures
        self.server_calls: dict[str, int] = {}
        self.kept: list[tuple[int, str]] = []  # each write of a server call id
        self.lookups_fail = False

    async def start(
        self, channel: str, started_at: object, correlation_id: str | None = None
    ) -> int:
        if self.failures:
            self.failures -= 1
            raise RuntimeError("database down")
        self.started += 1
        return self.started

    async def connected(self, call_id: int, server_call_id: str) -> None:
        self.kept.append((call_id, server_call_id))
        self.server_calls[server_call_id] = call_id

    async def call_of(self, server_call_id: str) -> int | None:
        if self.lookups_fail:
            raise RuntimeError("database down")
        return self.server_calls.get(server_call_id)


def answering_calling(settings: Settings, store: FakeStore | None = None) -> Calling:
    calling = make_calling(settings.model_copy(update={"acs_resource_id": "resource"}))
    calling.store = store or FakeStore()  # type: ignore[assignment]
    calling.clock = FakeClock()
    return calling


BROWSER_CALL = {
    "to": {"kind": "communicationUser", "rawId": AGENT_ID},
    "from": {"kind": "communicationUser", "rawId": CALLER_ID},
    "incomingCallContext": "context-1",
    "serverCallId": "server-call-1",
}


def hang_ups(calling: Calling) -> list[str]:
    control: FakeCallControl = calling.control  # type: ignore[assignment]
    return control.hang_ups


@pytest.mark.anyio
async def test_a_call_whose_media_never_connects_is_hung_up_and_forgotten(
    settings: Settings,
) -> None:
    calling = answering_calling(settings)
    clock: FakeClock = calling.clock  # type: ignore[assignment]

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            active = calling.calls.get(1)
            assert active is not None
            await clock.advance(BRIDGE_TIMEOUT_SECONDS - 1)
            assert hang_ups(calling) == []

            await clock.advance(1)

            assert hang_ups(calling) == ["connection-1"]
            assert calling.calls.get(1) is None
            assert active.disconnected.is_set()


@pytest.mark.anyio
async def test_a_bridged_call_is_hung_up_at_the_cap_counted_from_answering(
    settings: Settings,
) -> None:
    calling = answering_calling(settings)
    clock: FakeClock = calling.clock  # type: ignore[assignment]
    cap = calling.settings.max_call_seconds

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            active = calling.calls.get(1)
            assert active is not None
            active.bridged = True  # the media socket opened; the bridge owns the call now
            await clock.advance(BRIDGE_TIMEOUT_SECONDS)
            await clock.advance(cap - BRIDGE_TIMEOUT_SECONDS - 1)
            assert hang_ups(calling) == []

            await clock.advance(1)

            assert hang_ups(calling) == ["connection-1"]
            assert active.disconnected.is_set()  # the bridge winds down and forgets it


@pytest.mark.anyio
async def test_a_call_that_ends_before_its_media_connects_stops_its_watchdog(
    settings: Settings,
) -> None:
    calling = answering_calling(settings)
    clock: FakeClock = calling.clock  # type: ignore[assignment]

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            await calling.callback(1, CallbackEvent("CallDisconnected", "connection-1", None, {}))
            assert calling.calls.get(1) is None

            await clock.advance(calling.settings.max_call_seconds)

            assert hang_ups(calling) == []  # the caller already left; nothing to hang up


@pytest.mark.anyio
async def test_failed_media_streaming_ends_the_call(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    calling = answering_calling(settings)

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            await calling.callback(
                1, CallbackEvent("MediaStreamingFailed", "connection-1", None, {})
            )

            assert hang_ups(calling) == ["connection-1"]
            assert calling.calls.get(1) is None
    assert "Call 1: media streaming failed" in caplog.text


@pytest.mark.anyio
async def test_calls_are_answered_only_while_the_service_runs(settings: Settings) -> None:
    calling = answering_calling(settings)

    with pytest.raises(RuntimeError, match="not running"):
        await calling.incoming(BROWSER_CALL)


@pytest.mark.anyio
async def test_a_delivery_that_failed_is_handled_when_event_grid_retries(
    settings: Settings,
) -> None:
    calling = answering_calling(settings, FakeStore(failures=1))

    with anyio.fail_after(5):
        async with calling.running():
            with pytest.raises(RuntimeError, match="database down"):
                await calling.incoming(BROWSER_CALL)
            await calling.incoming(BROWSER_CALL)  # the retry
            await calling.incoming(BROWSER_CALL)  # a repeat of a handled delivery

    control: FakeCallControl = calling.control  # type: ignore[assignment]
    assert len(control.answers) == 1


@pytest.mark.anyio
async def test_a_recording_that_cannot_start_marks_the_call_not_recorded(
    settings: Settings,
) -> None:
    calling = answering_calling(settings)
    calling.settings = calling.settings.model_copy(
        update={"recording_storage_account_url": "https://storage.example.com"}
    )

    async def failing_recording(*args: object, **kwargs: object) -> str:
        raise RuntimeError("no storage access")

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            active = calling.calls.get(1)
            assert active is not None
            assert active.context().recording == "pending"
            calling.control.start_recording = failing_recording  # type: ignore[method-assign]
            await calling.callback(1, CallbackEvent("CallConnected", "connection-1", None, {}))

            assert active.context().recording == "failed"


@pytest.mark.anyio
async def test_a_call_without_its_server_call_id_is_not_recorded(settings: Settings) -> None:
    calling = answering_calling(settings)
    calling.settings = calling.settings.model_copy(
        update={"recording_storage_account_url": "https://storage.example.com"}
    )
    active = ActiveCall(
        call_id=9, channel="phone", caller_id=None, callback_url="", recording="pending"
    )

    await calling._start_recording(active)

    assert active.recording == "failed"


@pytest.mark.anyio
async def test_other_call_events_go_to_their_hook_and_leave_the_call_up(
    settings: Settings,
) -> None:
    calling = answering_calling(settings)
    seen: list[tuple[CallContext, CallbackEvent]] = []

    async def on_call_event(context: CallContext, event: CallbackEvent) -> None:
        seen.append((context, event))

    calling.hooks.on_call_event = on_call_event
    event = CallbackEvent("CallTransferAccepted", "connection-1", None, {})

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            await calling.callback(1, event)

            assert calling.calls.get(1) is not None
            assert hang_ups(calling) == []
    [(context, received)] = seen
    assert (context.call_id, received) == (1, event)


@pytest.mark.anyio
async def test_a_voice_session_that_fails_to_close_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Unclosable:
        async def close(self) -> None:
            raise OSError("gone")

    caplog.set_level(logging.DEBUG, logger="receptionist.calling")

    await _close_quietly(Unclosable())  # type: ignore[arg-type]

    assert "Closing the voice session failed: OSError" in caplog.text


# --- Hanging up, the media socket's checks and shutting down ------------------------------


class HeldHangUp(FakeCallControl):
    """A hang-up that waits for `release`, to race it against a cancellation."""

    def __init__(self) -> None:
        super().__init__()
        self.started = anyio.Event()
        self.release = anyio.Event()

    async def hang_up(self, call_connection_id: str) -> None:
        self.started.set()
        await self.release.wait()
        await super().hang_up(call_connection_id)


@pytest.mark.anyio
async def test_a_cancelled_caller_cannot_cancel_the_only_hang_up(settings: Settings) -> None:
    calling = make_calling(settings)
    control = HeldHangUp()
    calling.control = control
    active = ActiveCall(
        call_id=5, channel="phone", caller_id=None, callback_url="", call_connection_id="c-5"
    )

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(calling._hang_up, active)
            await control.started.wait()
            tasks.cancel_scope.cancel()  # a racing remove() or watchdog cancel
            control.release.set()

    assert control.hang_ups == ["c-5"]


@pytest.mark.anyio
async def test_a_hang_up_that_never_returns_is_given_up_on(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("receptionist.calling.HANG_UP_TIMEOUT_SECONDS", 0.01)
    calling = make_calling(settings)
    calling.control = HeldHangUp()
    active = ActiveCall(
        call_id=6, channel="phone", caller_id=None, callback_url="", call_connection_id="c-6"
    )

    with anyio.fail_after(5):
        await calling._hang_up(active)

    assert active.over
    assert "Call 6: hanging up took too long" in caplog.text


class SlowVerifier:
    """Checks a token after something else has happened to the call meanwhile."""

    def __init__(self, meanwhile: object) -> None:
        self.meanwhile = meanwhile

    async def verify(self, authorization: str | None) -> bool:
        self.meanwhile()  # type: ignore[operator]
        await anyio.lowlevel.checkpoint()
        return True


@pytest.mark.anyio
@pytest.mark.parametrize("meanwhile", ["hung-up", "removed", "bridged", "replaced"])
async def test_the_media_socket_is_refused_if_the_call_changed_while_its_token_was_checked(
    settings: Settings, meanwhile: str
) -> None:
    calling = answering_calling(settings)

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            active = calling.calls.get(1)
            assert active is not None
            token = calling.media_url(1).rsplit("token=", 1)[1]

            def change() -> None:
                assert active is not None
                if meanwhile == "hung-up":
                    active.over = True
                elif meanwhile == "removed":
                    calling.calls.remove(active)
                elif meanwhile == "bridged":
                    active.bridged = True
                else:
                    calling.calls.add(
                        ActiveCall(call_id=1, channel="browser", caller_id=None, callback_url="")
                    )

            calling.verifier = SlowVerifier(change)  # type: ignore[assignment]

            assert await calling.claim_media(1, token, "Bearer t") is None


@pytest.mark.anyio
async def test_the_media_socket_claims_a_call_once(settings: Settings) -> None:
    calling = answering_calling(settings)
    calling.verifier = SlowVerifier(lambda: None)  # type: ignore[assignment]

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            token = calling.media_url(1).rsplit("token=", 1)[1]

            claimed = await calling.claim_media(1, token, "Bearer t")
            again = await calling.claim_media(1, token, "Bearer t")

            assert claimed is calling.calls.get(1)
            assert claimed is not None
            assert claimed.bridged
            assert again is None


@pytest.mark.anyio
async def test_shutting_down_hangs_up_answered_calls_that_never_bridged(
    settings: Settings,
) -> None:
    calling = answering_calling(settings)

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            await calling.incoming({**BROWSER_CALL, "incomingCallContext": "context-2"})
            bridged = calling.calls.get(2)
            assert bridged is not None
            bridged.bridged = True  # its bridge hangs it up itself

    assert hang_ups(calling) == ["connection-1"]
    assert calling.calls.get(1) is None


@pytest.mark.anyio
async def test_the_watchdog_never_waits_past_the_cap_for_the_media_socket(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    calling = answering_calling(settings)
    calling.settings = calling.settings.model_copy(update={"max_call_seconds": 10})
    clock: FakeClock = calling.clock  # type: ignore[assignment]

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            await clock.advance(9)
            assert hang_ups(calling) == []

            await clock.advance(1)

            assert hang_ups(calling) == ["connection-1"]
    assert "Call 1: no media connection 10 s after answering" in caplog.text


class BrokenLeave(FakeCallControl):
    async def leave(self, call_connection_id: str) -> None:
        await super().leave(call_connection_id)
        raise RuntimeError("ACS said no")


@pytest.mark.anyio
async def test_leaving_a_handed_off_call_happens_once_and_a_failure_is_logged(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    calling = make_calling(settings)
    control = BrokenLeave()
    calling.control = control
    active = ActiveCall(
        call_id=7, channel="phone", caller_id=None, callback_url="", call_connection_id="c-7"
    )
    unanswered = ActiveCall(call_id=8, channel="phone", caller_id=None, callback_url="")

    with anyio.fail_after(5):
        await calling._leave(active)
        await calling._leave(active)
        await calling._leave(unanswered)

    assert control.leaves == ["c-7"]
    assert active.over
    assert "Call 7: leaving the call failed: RuntimeError" in caplog.text


class HeldLeave(FakeCallControl):
    """Leaving a call that never returns."""

    async def leave(self, call_connection_id: str) -> None:
        await anyio.sleep_forever()


@pytest.mark.anyio
async def test_leaving_a_call_that_never_returns_is_given_up_on_and_logged(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("receptionist.calling.HANG_UP_TIMEOUT_SECONDS", 0.01)
    calling = make_calling(settings)
    calling.control = HeldLeave()
    active = ActiveCall(
        call_id=9, channel="phone", caller_id=None, callback_url="", call_connection_id="c-9"
    )

    with anyio.fail_after(5):
        await calling._leave(active)

    assert active.over
    assert "Call 9: leaving the call took too long; gave up" in caplog.text


def finished(call_id: int = 4) -> tuple[CallRecord, CallContext]:
    record = CallRecord(
        call_id=call_id,
        channel="phone",
        started_at=START,
        ended_at=START,
        duration_seconds=1.0,
        outcome="missed_handoff",
        handoff=HandoffSummary(reason="asked_for_person", urgency="routine"),
        transcript=[],
        usage=TokenUsage(),
        cost_usd=None,
    )
    context = CallContext(
        call_id=call_id,
        channel="phone",
        call_connection_id="c",
        server_call_id=None,
        recording="off",
    )
    return record, context


@pytest.mark.anyio
async def test_every_finish_listener_and_the_app_hook_hear_of_a_finished_call(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """A listener that fails stops neither the others nor the app's own hook, which may be
    replaced without dropping the listeners."""
    heard: list[str] = []

    async def failing(record: CallRecord, context: CallContext) -> None:
        heard.append("failing")
        raise RuntimeError("database down")

    async def listening(record: CallRecord, context: CallContext) -> None:
        heard.append(f"listener {record.call_id}")

    async def app_hook(record: CallRecord, context: CallContext) -> None:
        heard.append(f"app {context.call_id}")
        raise RuntimeError("the app's hook broke")

    calling = make_calling(settings)
    calling.hooks.finish_listeners.extend([failing, listening])
    calling.hooks.on_call_finished = app_hook
    record, _ = finished()
    active = ActiveCall(call_id=4, channel="phone", caller_id=None, callback_url="")

    with anyio.fail_after(5):
        await calling._finished(active, record)

    assert heard == ["failing", "listener 4", "app 4"]
    assert caplog.text.count("Call 4: finishing the call failed: RuntimeError") == 2
    assert active.finished


@pytest.mark.anyio
async def test_a_call_ended_without_a_record_is_abandoned_once(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """However many ways a call that never bridged is ended (its watchdog, Call Automation
    saying it disconnected), the app hears of it once, with when and why."""
    caplog.set_level(logging.INFO, logger="receptionist.calling")
    calling = make_calling(settings)
    calling.clock = FakeClock()
    heard: list[AbandonedCall] = []

    async def abandoned(call: AbandonedCall) -> None:
        heard.append(call)

    calling.hooks.on_call_abandoned = abandoned
    active = ActiveCall(
        call_id=6, channel="browser", caller_id=None, callback_url="", call_connection_id="c-6"
    )
    calling.calls.add(active)

    with anyio.fail_after(5):
        await calling._end(active)
        await calling._end(active)

    [call] = heard
    assert (call.context.call_id, call.reason, call.ended_at) == (6, "never_connected", START)
    assert calling.calls.get(6) is None

    calling.hooks.on_call_abandoned = log_abandoned_call
    other = ActiveCall(call_id=7, channel="phone", caller_id=None, callback_url="")
    await calling._abandon(other, "voice_unavailable")
    assert "Call 7 ended without a record (phone): voice_unavailable" in caplog.text


@pytest.mark.anyio
async def test_an_abandon_hook_that_fails_is_logged(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    calling = make_calling(settings)

    async def failing(call: AbandonedCall) -> None:
        raise RuntimeError("database down")

    calling.hooks.on_call_abandoned = failing
    active = ActiveCall(call_id=8, channel="phone", caller_id=None, callback_url="")

    with anyio.fail_after(5):
        await calling._abandon(active, "failed")

    assert "Call 8: finishing the call failed: RuntimeError" in caplog.text


def test_each_calling_service_has_its_own_finish_listeners() -> None:
    assert CallingHooks().finish_listeners is not CallingHooks().finish_listeners


RECORDING_SUBJECT = "/recording/call/call-1/serverCallId/server-call-1/recordingId/recording-1"
RECORDING_DATA = {
    "recordingStorageInfo": {
        "recordingChunks": [{"index": 0, "contentLocation": "https://storage.example.com/a"}]
    }
}


@pytest.mark.anyio
async def test_a_recording_event_is_handled_only_while_the_service_runs(
    settings: Settings,
) -> None:
    calling = answering_calling(settings)

    with pytest.raises(RuntimeError, match="not running"):
        await calling.recording_ready(RECORDING_SUBJECT, RECORDING_DATA)


@pytest.mark.anyio
async def test_a_recording_of_an_earlier_process_is_matched_by_its_row(
    settings: Settings,
) -> None:
    """The in-memory map is empty after a restart; the row's server call id still matches."""
    store = FakeStore()
    store.server_calls["server-call-1"] = 3
    calling = answering_calling(settings, store)
    heard: list[RecordingReady] = []

    async def on_recording_ready(recording: RecordingReady) -> None:
        heard.append(recording)

    calling.hooks.on_recording_ready = on_recording_ready

    with anyio.fail_after(5):
        async with calling.running():
            await calling.recording_ready(RECORDING_SUBJECT, RECORDING_DATA)
            await anyio.wait_all_tasks_blocked()

    [recording] = heard
    assert (recording.call_id, recording.recording_id) == (3, "recording-1")


@pytest.mark.anyio
@pytest.mark.parametrize("failing", ["lookup", "hook"])
async def test_a_recording_that_cannot_be_handled_is_logged(
    settings: Settings, caplog: pytest.LogCaptureFixture, failing: str
) -> None:
    store = FakeStore()
    store.lookups_fail = failing == "lookup"
    calling = answering_calling(settings, store)

    async def failing_hook(recording: RecordingReady) -> None:
        raise RuntimeError("storage down")

    calling.hooks.on_recording_ready = failing_hook

    with anyio.fail_after(5):
        async with calling.running():
            await calling.recording_ready(RECORDING_SUBJECT, RECORDING_DATA)
            await anyio.wait_all_tasks_blocked()

    assert "Recording recording-1: handling it failed: RuntimeError" in caplog.text
    assert "storage.example.com" not in caplog.text


@pytest.mark.anyio
async def test_the_server_call_id_is_kept_on_the_row_once(settings: Settings) -> None:
    store = FakeStore()
    calling = answering_calling(settings, store)

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            await calling.callback(1, connected_event("server-call-1"))  # the same id again

    assert store.kept == [(1, "server-call-1")]


@pytest.mark.anyio
async def test_a_server_call_id_that_cannot_be_kept_leaves_the_call_going(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    class Unkept(FakeStore):
        async def connected(self, call_id: int, server_call_id: str) -> None:
            raise RuntimeError("database down")

    calling = answering_calling(settings, Unkept())

    with anyio.fail_after(5):
        async with calling.running():
            await calling.incoming(BROWSER_CALL)
            active = calling.calls.get(1)
            assert active is not None
            assert active.server_call_id == "server-call-1"
            active.bridged = True  # left to the test, not the watchdog

    assert "Call 1: keeping its server call id failed: RuntimeError" in caplog.text
    control: FakeCallControl = calling.control  # type: ignore[assignment]
    assert len(control.answers) == 1


def connected_event(server_call_id: str) -> CallbackEvent:
    return CallbackEvent(
        type="CallConnected",
        call_connection_id="connection-1",
        server_call_id=server_call_id,
        data={},
    )
