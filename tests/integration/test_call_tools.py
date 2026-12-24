"""The clinic tools as a call uses them: the shared dispatch, with the call's own id."""

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any

import anyio
import pytest
from sqlalchemy import Engine, select

from fakes.fake_clock import FakeClock
from fakes.fake_voice_session import FakeVoiceSession
from receptionist import patients
from receptionist.call import CallOrchestrator, HandoffOutcome, HandoffSummary, clinic_tools
from receptionist.config import Settings
from receptionist.db import Appointment, AuditLog, Call, Patient, Provider, session_scope
from receptionist.mcp_server import invoke_tool
from receptionist.voice_session import FunctionCall

pytestmark = pytest.mark.anyio

JANE = {"full_name": "Jane Doe", "date_of_birth": "1985-06-15"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def jane_id(engine: Engine) -> int:
    with session_scope(engine) as session:
        session.add(Provider(name="Dr. Ada Lowell", role="dentist"))
        jane = Patient(
            full_name="Jane Doe", date_of_birth=date(1985, 6, 15), phone="+1-212-555-0142"
        )
        session.add(jane)
        session.flush()
        return jane.id


def new_call(engine: Engine) -> int:
    with session_scope(engine) as session:
        call = Call(channel="browser", started_at=datetime.now(UTC))
        session.add(call)
        session.flush()
        return call.id


def audit_rows(engine: Engine) -> list[tuple[int | None, str, str]]:
    with session_scope(engine) as session:
        rows = session.scalars(select(AuditLog).order_by(AuditLog.id))
        return [(row.call_id, row.tool, row.result_status) for row in rows]


def broken(*args: object) -> None:
    raise RuntimeError("lookup failed")


def test_dispatch_reports_the_error_kind(
    engine: Engine, settings: Settings, jane_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def kind(name: str, arguments: dict[str, Any]) -> str | None:
        return invoke_tool(engine, settings, None, name, arguments).error_kind

    booking = {
        "patient_id": jane_id,
        "type_code": "checkup",
        "starts_at": "2030-01-08T10:00:00-05:00",
        "idempotency_key": "no-token",
    }
    assert kind("find_patient", JANE) is None
    assert kind("drop_tables", {}) == "UnknownTool"
    assert kind("book_appointment", {"patient_id": "x"}) == "InvalidArguments"
    assert kind("book_appointment", booking) == "IdentityNotVerified"
    monkeypatch.setattr(patients, "find", broken)
    assert kind("find_patient", JANE) == "Internal"


async def test_tool_calls_are_audited_under_the_call_and_tokens_stay_in_it(
    engine: Engine, settings: Settings, jane_id: int
) -> None:
    first, second = new_call(engine), new_call(engine)
    tools = clinic_tools(engine, settings)

    match = (await tools(first, "find_patient", JANE)).payload
    booking = {
        "patient_id": jane_id,
        "identity_token": match["identity_token"],
        "type_code": "checkup",
        "starts_at": "2030-01-08T10:00:00-05:00",
        "idempotency_key": "other-call",
    }
    refused = await tools(second, "book_appointment", booking)

    assert match["status"] == "found"
    assert refused.error_kind == "IdentityNotVerified"  # the token belongs to the first call
    assert audit_rows(engine) == [
        (first, "find_patient", "found"),
        (second, "book_appointment", "error:IdentityNotVerified"),
    ]


async def test_orchestrator_runs_clinic_tools_with_its_call_id(
    engine: Engine, settings: Settings, jane_id: int
) -> None:
    call_id = new_call(engine)
    session = FakeVoiceSession(
        [
            FunctionCall("c1", "find_patient", JANE),
            FunctionCall("c2", "check_availability", {"type_code": "checkup", "day": "soon"}),
        ]
    )
    orchestrator = CallOrchestrator(
        session,
        settings,
        call_id=call_id,
        channel="browser",
        tools=clinic_tools(engine, settings),
        clock=FakeClock(),
        greeting=None,
    )
    handoffs: list[HandoffSummary] = []

    async def caller() -> AsyncIterator[bytes]:
        await anyio.sleep_forever()
        yield b""  # never reached: the caller stays on the line

    async def speaker(pcm16: bytes) -> None:
        pass

    async def front_desk(summary: HandoffSummary) -> HandoffOutcome:
        handoffs.append(summary)
        return "answered"

    with anyio.fail_after(10):
        record = await orchestrator.run(caller(), speaker, front_desk)

    [(_, found), (_, invalid)] = session.function_results
    assert found["status"] == "found"
    assert invalid["error"].startswith("Invalid arguments for check_availability:")
    assert audit_rows(engine) == [
        (call_id, "find_patient", "found"),
        (call_id, "check_availability", "error:InvalidArguments"),
    ]
    assert record.outcome == "completed"
    assert handoffs == []


def test_the_dispatch_runs_a_tool_at_the_time_it_is_given(
    engine: Engine, settings: Settings, jane_id: int
) -> None:
    then = datetime(2030, 1, 7, 14, 0, tzinfo=UTC)  # a Monday, 9 AM clinic time
    arguments = {"type_code": "checkup", "day": "2030-01-08"}

    today = invoke_tool(engine, settings, None, "check_availability", arguments)
    at_then = invoke_tool(engine, settings, None, "check_availability", arguments, now=then)

    assert today.payload["slots"] == []  # years beyond the booking horizon from today
    assert at_then.payload["slots"][0]["starts_at"].startswith("2030-01-08T")


def test_a_call_makes_its_own_keys_so_a_repeated_request_changes_nothing_twice(
    engine: Engine, settings: Settings, jane_id: int
) -> None:
    then = datetime(2030, 1, 7, 14, 0, tzinfo=UTC)
    call_id = new_call(engine)

    def use(name: str, **arguments: Any) -> dict[str, Any]:
        reply = invoke_tool(engine, settings, call_id, name, arguments, now=then)
        assert reply.error_kind is None, reply.payload
        return reply.payload

    token = use("find_patient", **JANE)["identity_token"]
    who = {"patient_id": jane_id, "identity_token": token}
    booking = {**who, "type_code": "checkup", "starts_at": "2030-01-09T10:00:00-05:00"}

    first = use("book_appointment", **booking)
    again = use("book_appointment", **booking)
    assert again["appointment_id"] == first["appointment_id"]

    # Given up and wanted back: a new request, not the old one repeated.
    visit = {**who, "appointment_id": first["appointment_id"]}
    preview = use("cancel_appointment", **visit)
    use("cancel_appointment", **visit, confirm_token=preview["confirm_token"])
    back = use("book_appointment", **booking)

    assert back["appointment_id"] != first["appointment_id"]
    assert back["status"] == "booked"
    with session_scope(engine) as session:
        assert len(session.scalars(select(Appointment)).all()) == 2
