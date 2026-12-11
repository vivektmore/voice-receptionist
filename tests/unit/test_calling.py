"""Which calls are answered, the addresses handed to Azure, and the owner's command line."""

import logging

import pytest

from fakes.fake_acs import AGENT_ID, CALLER_ID, FakeCallControl, FakeIdentities
from fakes.fake_clock import START
from receptionist import tokens
from receptionist.acs import AcsTokenVerifier, CallbackEvent, IncomingCall, Party, RecordingReady
from receptionist.call import CallRecord, HandoffSummary, TokenUsage, TranscriptTurn
from receptionist.calling import (
    ActiveCall,
    Admission,
    CallContext,
    Calling,
    CallingHooks,
    CallRegistry,
    admit,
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
    context = CallContext(call_id=5, channel="phone", call_connection_id="c", server_call_id="s")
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
        latency_ms_p50=None,
        latency_ms_p95=None,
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
    await log_finished_call(record)
    await log_recording(recording)
    await log_call_event(context, CallbackEvent("CallConnected", "c", "s", {}))

    assert "Call 5: no front desk to ring" in caplog.text
    assert "Call 5 finished (phone): outcome=completed duration_s=12.0" in caplog.text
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
async def test_a_call_that_was_never_answered_is_not_hung_up(settings: Settings) -> None:
    calling = make_calling(settings)
    active = ActiveCall(call_id=4, channel="phone", caller_id=None, callback_url="")

    await calling._hang_up(active)

    control: FakeCallControl = calling.control  # type: ignore[assignment]
    assert control.hang_ups == []
