"""Call records, recordings and the calls page: each call's record saved to its row with its
metrics, one JSON log line per call, recordings copied from Call Automation into the app's
recording storage and streamed through the app, and the owner's calls page. ACS and Blob
Storage are faked at their boundaries; the database is real."""

import faulthandler
import json
import logging
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from fakes.acs_events import acs_user, answer_browser_call, event_grid_url, incoming_call
from fakes.fake_acs import (
    AGENT_ID,
    CALLER_ID,
    RESOURCE_ID,
    CallAutomationKeys,
    FakeCallControl,
    FakeIdentities,
)
from fakes.fake_clock import START, FakeClock
from fakes.fake_recordings import FakeRecordingStore
from receptionist.acs import AcsTokenVerifier
from receptionist.call import CallRecord, HandoffSummary, TokenUsage, TranscriptTurn
from receptionist.calling import (
    BRIDGE_TIMEOUT_SECONDS,
    AbandonedCall,
    ActiveCall,
    CallContext,
    Calling,
)
from receptionist.calls_log import CallsLog
from receptionist.config import Settings
from receptionist.db import Call, session_scope
from receptionist.log_setup import JsonFormatter
from receptionist.recordings import recording_key
from receptionist.server import create_app

WAIT = 30  # seconds of real time a test may take before it counts as hung
STORAGE = "https://recordings.example.com"  # a placeholder: never a real account
NOTICE = (
    "Swanvik Dental Studio is a fictional dental clinic used as the reference business; "
    "all data is synthetic."
)
CONTENT = "https://recordings.example.com/objects/document-0/content/audio"
METADATA = "https://recordings.example.com/objects/document-0/content/acsmetadata"
DELETE = "https://recordings.example.com/objects/document-0"
MP3 = [b"ID3", b"\x04\x00", b"frames"]
NAME = "Bo Chen"
PHONE_NUMBER = "+1-212-555-0101"
SUMMARY = HandoffSummary(
    reason="asked_for_person",
    urgency="routine",
    caller_name=NAME,
    patient_id=7,
    caller_need=f"Wants a call back at {PHONE_NUMBER} about a bill.",
    what_was_tried=["find_patient: found"],
)
TRANSCRIPT = [
    TranscriptTurn(speaker="agent", text="Swanvik Dental Studio, how can I help?", at_seconds=0.4),
    TranscriptTurn(
        speaker="caller", text=f"This is {NAME}, call me at {PHONE_NUMBER}.", at_seconds=3.2
    ),
]


# --- Fixtures -----------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def never_hang() -> Iterator[None]:
    faulthandler.dump_traceback_later(WAIT, exit=True)
    yield
    faulthandler.cancel_dump_traceback_later()


@pytest.fixture(scope="module")
def keys() -> CallAutomationKeys:
    return CallAutomationKeys()


@pytest.fixture
def calling_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"acs_resource_id": RESOURCE_ID, "recording_storage_account_url": STORAGE}
    )


@pytest.fixture
def store() -> FakeRecordingStore:
    return FakeRecordingStore()


def make_app(
    settings: Settings, engine: Engine, keys: CallAutomationKeys, store: FakeRecordingStore | None
) -> FastAPI:
    """The app as served, with ACS and Blob Storage faked: the calls log is the real one."""
    app = create_app(settings, engine)
    calling: Calling = app.state.calling
    calling.control = FakeCallControl()
    calling.identities = FakeIdentities()
    calling.verifier = AcsTokenVerifier(settings.acs_resource_id, keys=keys.find)
    log: CallsLog = app.state.calls_log
    log.store = store
    return app


@pytest.fixture
def app(
    calling_settings: Settings, engine: Engine, keys: CallAutomationKeys, store: FakeRecordingStore
) -> FastAPI:
    return make_app(calling_settings, engine, keys, store)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client


@pytest.fixture
def clock(client: TestClient) -> FakeClock:
    """A fake clock for the app's calls; set before any call is answered."""
    fake = FakeClock()
    client.app.state.calling.clock = fake  # type: ignore[attr-defined]
    return fake


@pytest.fixture
def owner(client: TestClient, calling_settings: Settings) -> TestClient:
    """The client, signed in as the owner (on the app's clock, so ask for `clock` first)."""
    key = calling_settings.access_key.get_secret_value()
    assert client.get(f"/calls?key={key}").status_code == 200
    return client


# --- Helpers ------------------------------------------------------------------------------


def a_record(
    call_id: int = 1,
    *,
    outcome: str = "completed",
    latencies: list[int] | None = None,
    transcript: list[TranscriptTurn] | None = None,
    handoff: HandoffSummary | None = None,
    cost: Decimal | None = Decimal("0.0123"),
) -> CallRecord:
    latencies = [300, 1200, 500, 900] if latencies is None else latencies
    return CallRecord(
        call_id=call_id,
        channel="browser",
        started_at=START,
        ended_at=START + timedelta(seconds=42.25),
        duration_seconds=42.25,
        outcome=outcome,  # type: ignore[arg-type]
        handoff=handoff,
        transcript=TRANSCRIPT if transcript is None else transcript,
        latency_ms_p50=None,
        latency_ms_p95=None,
        usage=TokenUsage(input_audio_tokens=1500, output_audio_tokens=2100, text_tokens=640),
        cost_usd=cost,
        turn_latencies_ms=latencies,
        patient_id=7,
    )


def finish(client: TestClient, record: CallRecord, *, recording: str = "started") -> None:
    """End an answered call with `record`, through the calling service's own finish: the
    front desk's listener first, then the app's hook (the calls log)."""
    calling: Calling = client.app.state.calling  # type: ignore[attr-defined]

    async def finished() -> None:
        active = ActiveCall(
            call_id=record.call_id,
            channel=record.channel,
            caller_id=None,
            callback_url="",
            call_connection_id="connection-1",
            recording=recording,  # type: ignore[arg-type]
        )
        await calling._finished(active, record)

    assert client.portal is not None
    client.portal.call(finished)


def acs(client: TestClient) -> FakeCallControl:
    fake: FakeCallControl = client.app.state.calling.control  # type: ignore[attr-defined]
    return fake


def call_row(engine: Engine, call_id: int = 1) -> Call:
    with session_scope(engine) as session:
        row = session.get(Call, call_id)
        assert row is not None
        return row


def call_lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """Each finished call's log line, as the app's JSON formatter writes it."""
    formatter = JsonFormatter()
    return [
        json.loads(formatter.format(record))
        for record in caplog.records
        if record.name == "receptionist.calls_log" and hasattr(record, "fields")
    ]


def recording_event(call_id_hint: str = "server-call-1") -> list[dict[str, Any]]:
    return [
        {
            "id": "recording-event-1",
            "topic": "/subscriptions/example",
            "subject": (
                f"/recording/call/call-1/serverCallId/{call_id_hint}/recordingId/recording-1"
            ),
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
                            "contentLocation": CONTENT,
                            "metadataLocation": METADATA,
                            "deleteLocation": DELETE,
                        }
                    ]
                },
                "recordingStartTime": "2027-01-04T14:00:01Z",
                "recordingDurationMs": 42000,
                "sessionEndReason": "CallEnded",
            },
        }
    ]


def connected(client: TestClient, settings: Settings) -> None:
    """Answer a browser call and mark its server call as this process's, as `CallConnected`
    would."""
    answer_browser_call(client, settings)
    calling: Calling = client.app.state.calling  # type: ignore[attr-defined]
    active = calling.calls.get(1)
    assert active is not None
    active.bridged = True  # the watchdog leaves it alone while the test drives it


def eventually(condition: Callable[[], object], what: str) -> None:
    """Wait, in real time, for work the app does on worker threads (the database)."""
    deadline = time.monotonic() + 5
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.01)


# --- The brief's tests --------------------------------------------------------------------


def test_call_record_saved_with_metrics(
    client: TestClient, calling_settings: Settings, engine: Engine
) -> None:
    answer_browser_call(client, calling_settings)

    finish(client, a_record())

    row = call_row(engine)
    assert row.outcome == "completed"
    assert row.outcome_detail is None
    assert row.ended_at == START + timedelta(seconds=42.25)
    assert row.duration_seconds == Decimal("42.250")
    # Nearest rank over 300, 500, 900 and 1200 ms: the 2nd and the 4th.
    assert (row.latency_ms_p50, row.latency_ms_p95, row.turns_timed) == (500, 1200, 4)
    assert (row.input_audio_tokens, row.output_audio_tokens, row.text_tokens) == (1500, 2100, 640)
    assert row.cost_usd == Decimal("0.0123")
    assert row.patient_id == 7
    assert row.transcript == [turn.model_dump(mode="json") for turn in TRANSCRIPT]
    assert row.recording_status == "started"  # the file is on its way
    assert row.recording_key is None


@pytest.mark.parametrize(
    ("latencies", "expected"),
    [([], (None, None, 0)), ([640], (640, 640, 1))],
    ids=["no-timed-turn", "one-timed-turn"],
)
def test_latency_percentiles_with_no_or_one_timed_turn(
    client: TestClient,
    calling_settings: Settings,
    engine: Engine,
    latencies: list[int],
    expected: tuple[int | None, int | None, int],
) -> None:
    answer_browser_call(client, calling_settings)

    finish(client, a_record(latencies=latencies, cost=None))

    row = call_row(engine)
    assert (row.latency_ms_p50, row.latency_ms_p95, row.turns_timed) == expected
    assert row.cost_usd is None


def test_recording_url_stored_on_status_event(
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    store: FakeRecordingStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The recording is copied from Call Automation into the app's storage and kept by key:
    the row holds no URL, and the page streams it through the app."""
    connected(owner, calling_settings)
    acs(owner).recording_files[CONTENT] = MP3
    caplog.set_level(logging.DEBUG)

    response = owner.post(event_grid_url(calling_settings), json=recording_event())

    assert response.status_code == 200
    key = recording_key(1, "recording-1")
    assert key.startswith("calls/1/")
    assert key.endswith(".mp3")
    assert store.files == {key: b"".join(MP3)}
    assert acs(owner).downloaded == [CONTENT]
    assert acs(owner).deleted_recordings == [DELETE]  # the copy is the one kept
    row = call_row(engine)
    assert (row.recording_status, row.recording_key) == ("stored", key)
    assert "recordings.example.com" not in caplog.text

    # The call's record, saved after, leaves the stored recording as it is.
    finish(owner, a_record())
    assert call_row(engine).recording_status == "stored"

    audio = owner.get("/calls/1/recording")
    assert audio.status_code == 200
    assert audio.headers["content-type"] == "audio/mpeg"
    assert audio.content == b"".join(MP3)
    detail = owner.get("/calls/1")
    assert '<audio controls preload="none" src="/calls/1/recording">' in detail.text
    assert "recordings.example.com" not in detail.text
    assert key not in detail.text


def test_calls_page_requires_key(client: TestClient, calling_settings: Settings) -> None:
    access_key = calling_settings.access_key.get_secret_value()
    answer_browser_call(client, calling_settings)

    for path in ("/calls", "/calls/1", "/calls/1/recording"):
        assert client.get(path).status_code == 401, path
    assert client.get("/calls?key=wrong-key").status_code == 401

    entry = client.get(f"/calls?key={access_key}", follow_redirects=False)
    assert entry.status_code == 303
    assert entry.headers["location"] == "/calls"  # the key leaves the address bar
    assert access_key not in entry.headers["set-cookie"]
    detail_entry = client.get(f"/calls/1?key={access_key}", follow_redirects=False)
    assert detail_entry.headers["location"] == "/calls/1"

    page = client.get("/calls")
    assert page.status_code == 200
    assert NOTICE in page.text
    policy = page.headers["content-security-policy"]
    assert "default-src 'none'" in policy
    assert "script-src" not in policy  # the page runs no script
    assert "unsafe-inline" not in policy
    assert page.headers["cache-control"] == "no-store"
    assert client.get("/calls/1").status_code == 200
    assert client.get("/calls/1/recording").status_code == 404  # nothing recorded yet


def test_call_log_line_has_no_names_or_phones(
    client: TestClient,
    calling_settings: Settings,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    answer_browser_call(client, calling_settings)
    caplog.set_level(logging.DEBUG)

    finish(client, a_record(outcome="missed_handoff", handoff=SUMMARY), recording="off")

    [line] = call_lines(caplog)
    assert line.pop("time")
    assert line == {
        "level": "INFO",
        "logger": "receptionist.calls_log",
        "message": "Call 1 finished",
        "event": "call_finished",
        "call_id": 1,
        "channel": "browser",
        "started_at": call_row(engine).started_at.isoformat(),
        "ended_at": "2027-01-04T14:00:42.250000+00:00",
        "outcome": "missed_handoff",
        "outcome_detail": None,
        "duration_seconds": 42.25,
        "latency_ms_p50": 500,
        "latency_ms_p95": 1200,
        "turns_timed": 4,
        "input_audio_tokens": 1500,
        "output_audio_tokens": 2100,
        "text_tokens": 640,
        "cost_usd": "0.0123",
        "handoff_status": "missed",  # stored by the front desk before the app's hook
        "handoff_reason": "asked_for_person",
        "recording": "off",
        "patient_id": 7,
    }
    assert NAME not in json.dumps(line)
    assert NAME not in caplog.text
    assert "555" not in caplog.text
    for turn in TRANSCRIPT:
        assert turn.text not in caplog.text
    assert "bill" not in caplog.text


# --- The calls page -----------------------------------------------------------------------


def test_the_calls_page_lists_each_call_with_its_metrics(
    clock: FakeClock, owner: TestClient, calling_settings: Settings
) -> None:
    answer_browser_call(owner, calling_settings)
    finish(owner, a_record(outcome="missed_handoff", handoff=SUMMARY))
    second = incoming_call(acs_user(AGENT_ID), acs_user(CALLER_ID), context="incoming-context-2")
    assert owner.post(event_grid_url(calling_settings), json=second).status_code == 200

    page = owner.get("/calls")

    assert page.status_code == 200
    table = page.text.split("<tbody>", 1)[1]
    newest, finished = table.split("</tr>")[:2]
    assert '<a href="/calls/2">' in newest
    assert ">In progress<" in newest
    assert ">\N{EM DASH}<" in newest
    assert '<a href="/calls/1">Mon, Jan 4 2027, 9:00 AM</a>' in finished
    for cell in ("Browser", "Missed handoff", "0:42", "500 / 1200 ms", "$0.0123", "Missed"):
        assert f">{cell}<" in finished, cell


def test_a_call_shows_its_transcript_escaped(
    owner: TestClient, calling_settings: Settings, engine: Engine
) -> None:
    markup = '<script>alert("x")</script><img src=x onerror=alert(1)>'
    answer_browser_call(owner, calling_settings)
    finish(
        owner,
        a_record(
            transcript=[TranscriptTurn(speaker="caller", text=markup, at_seconds=65.0)],
            handoff=SUMMARY.model_copy(update={"caller_need": markup}),
            outcome="missed_handoff",
        ),
    )

    page = owner.get("/calls/1")

    assert page.status_code == 200
    assert "<script" not in page.text
    assert "<img" not in page.text
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in page.text
    assert '<span class="at">1:05</span>' in page.text
    assert "Asked for a person" in page.text
    assert "Patient</dt><dd>#7" in page.text
    assert "The recording is on its way." in page.text
    assert "script-src" not in page.headers["content-security-policy"]


def test_an_unknown_call_is_not_found(owner: TestClient) -> None:
    assert owner.get("/calls/41").status_code == 404
    assert owner.get("/calls/41/recording").status_code == 404


# --- Calls that never connect -------------------------------------------------------------


def test_a_call_that_never_connects_is_closed_as_an_error(
    clock: FakeClock,
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    answer_browser_call(owner, calling_settings)
    assert call_row(engine).outcome is None
    caplog.set_level(logging.INFO)

    assert owner.portal is not None
    owner.portal.call(clock.advance, BRIDGE_TIMEOUT_SECONDS)
    eventually(lambda: call_row(engine).outcome is not None, "the call's row to close")

    assert acs(owner).hang_ups == ["connection-1"]
    row = call_row(engine)
    assert (row.outcome, row.outcome_detail) == ("error", "never_connected")
    assert row.ended_at == START + timedelta(seconds=BRIDGE_TIMEOUT_SECONDS)
    assert row.duration_seconds == Decimal("15.000")
    assert row.recording_status == "failed"  # it was to be recorded, and never was
    [line] = call_lines(caplog)
    assert (line["outcome"], line["outcome_detail"]) == ("error", "never_connected")
    assert "Error: never connected" in owner.get("/calls").text


def test_a_failed_answer_closes_the_calls_row(
    client: TestClient, calling_settings: Settings, engine: Engine
) -> None:
    async def failing_answer(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("ACS said no")

    acs(client).answer = failing_answer  # type: ignore[method-assign]

    incoming = incoming_call(acs_user(AGENT_ID), acs_user(CALLER_ID))
    assert client.post(event_grid_url(calling_settings), json=incoming).status_code == 200

    row = call_row(engine)
    assert (row.outcome, row.outcome_detail) == ("error", "never_connected")
    assert row.duration_seconds is not None


def test_a_closed_row_is_not_closed_again(
    client: TestClient,
    calling_settings: Settings,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    answer_browser_call(client, calling_settings)
    finish(client, a_record())
    log: CallsLog = client.app.state.calls_log  # type: ignore[attr-defined]
    context = CallContext(
        call_id=1, channel="browser", call_connection_id=None, server_call_id=None, recording="off"
    )
    assert client.portal is not None

    client.portal.call(
        log.call_abandoned, AbandonedCall(context, "failed", datetime(2027, 1, 4, 15, tzinfo=UTC))
    )
    client.portal.call(
        log.call_abandoned,
        AbandonedCall(
            CallContext(
                call_id=99,
                channel="browser",
                call_connection_id=None,
                server_call_id=None,
                recording="off",
            ),
            "failed",
            datetime(2027, 1, 4, 15, tzinfo=UTC),
        ),
    )

    client.portal.call(log.save_call, a_record(call_id=99), context)

    assert call_row(engine).outcome == "completed"
    assert "Call 1: no open row to close" in caplog.text
    assert "Call 99: no row to save the call's record to" in caplog.text


# --- Recordings that cannot be kept -------------------------------------------------------


def test_a_recording_that_cannot_be_copied_is_marked_not_stored(
    owner: TestClient,
    calling_settings: Settings,
    engine: Engine,
    store: FakeRecordingStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    connected(owner, calling_settings)
    acs(owner).recording_files[CONTENT] = MP3
    store.fail_with = RuntimeError("storage refused")

    assert owner.post(event_grid_url(calling_settings), json=recording_event()).status_code == 200

    row = call_row(engine)
    assert (row.recording_status, row.recording_key) == ("not_stored", None)
    assert acs(owner).deleted_recordings == []  # Call Automation's copy stays
    assert "Call 1: recording not stored: copying it failed: RuntimeError" in caplog.text
    assert "could not be kept" in owner.get("/calls/1").text
    assert owner.get("/calls/1/recording").status_code == 404


def test_a_failed_delete_at_call_automation_keeps_the_copy(
    client: TestClient,
    calling_settings: Settings,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def failing_delete(location: str) -> None:
        raise RuntimeError("gone")

    connected(client, calling_settings)
    acs(client).recording_files[CONTENT] = MP3
    acs(client).delete_recording = failing_delete  # type: ignore[method-assign]

    assert client.post(event_grid_url(calling_settings), json=recording_event()).status_code == 200

    assert call_row(engine).recording_status == "stored"
    assert "deleting the recording from Call Automation failed: RuntimeError" in caplog.text


def test_without_recording_storage_a_recording_is_not_stored(
    calling_settings: Settings,
    engine: Engine,
    keys: CallAutomationKeys,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = make_app(calling_settings, engine, keys, None)

    with TestClient(app, base_url="https://testserver") as client:
        connected(client, calling_settings)
        response = client.post(event_grid_url(calling_settings), json=recording_event())
        key = calling_settings.access_key.get_secret_value()
        assert client.get(f"/calls?key={key}").status_code == 200
        assert client.get("/calls/1/recording").status_code == 404

    assert response.status_code == 200
    assert call_row(engine).recording_status == "not_stored"
    assert "Call 1: recording not stored: no recording storage is set" in caplog.text
    assert app.state.calling.control.downloaded == []


def test_a_recording_without_an_audio_file_is_not_stored(
    client: TestClient, calling_settings: Settings, engine: Engine
) -> None:
    connected(client, calling_settings)
    event = recording_event()
    event[0]["data"]["recordingStorageInfo"]["recordingChunks"][0].pop("contentLocation")

    assert client.post(event_grid_url(calling_settings), json=event).status_code == 200

    assert call_row(engine).recording_status == "not_stored"


def test_a_recording_of_a_call_this_process_did_not_answer_is_left_alone(
    client: TestClient,
    calling_settings: Settings,
    store: FakeRecordingStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    response = client.post(event_grid_url(calling_settings), json=recording_event("elsewhere"))

    assert response.status_code == 200
    assert store.files == {}
    assert "Recording recording-1 is of a call this process did not answer" in caplog.text


def test_recording_storage_is_closed_with_the_app(app: FastAPI, store: FakeRecordingStore) -> None:
    with TestClient(app, base_url="https://testserver"):
        pass

    assert store.closed
