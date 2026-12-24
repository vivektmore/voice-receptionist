"""The records address: what one call left behind, for a tool that tests the receptionist. It
is off without its own token, and never gives personal details."""

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from fakes.acs_events import acs_user, event_grid_url, incoming_call
from fakes.fake_acs import (
    AGENT_ID,
    CALLER_ID,
    RESOURCE_ID,
    CallAutomationKeys,
    FakeCallControl,
    FakeIdentities,
)
from receptionist.acs import AcsTokenVerifier
from receptionist.config import Settings
from receptionist.db import (
    Appointment,
    AuditLog,
    Call,
    Patient,
    Provider,
    session_scope,
)
from receptionist.server import create_app

TOKEN = "records-token-records-token-records"  # noqa: S105 (a placeholder)
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
STARTED = datetime(2027, 1, 4, 14, 0, tzinfo=UTC)  # a Monday
TUESDAY = datetime(2027, 1, 5, 14, 0, tzinfo=UTC)  # 9 AM in New York
# Already Friday in UTC, still Thursday evening at the clinic.
LATE_THURSDAY = datetime(2027, 1, 8, 1, 0, tzinfo=UTC)


@pytest.fixture
def records_settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"acs_resource_id": RESOURCE_ID, "records_token": TOKEN})


def serve(settings: Settings, engine: Engine) -> TestClient:
    settings = Settings.model_validate(settings.model_dump())
    app = create_app(settings, engine)
    calling = app.state.calling
    calling.control = FakeCallControl()
    calling.identities = FakeIdentities()
    calling.verifier = AcsTokenVerifier(RESOURCE_ID, keys=CallAutomationKeys().find)
    return TestClient(app, base_url="https://testserver")


@pytest.fixture
def client(records_settings: Settings, engine: Engine) -> Iterator[TestClient]:
    with serve(records_settings, engine) as test_client:
        yield test_client


@pytest.fixture
def clinic(engine: Engine) -> dict[str, int]:
    """A call, and a patient with a checkup on Tuesday."""
    with session_scope(engine) as session:
        provider = Provider(name="Dr. Ada Quill", role="dentist")
        patient = Patient(
            full_name="Rory Vance",
            date_of_birth=date(1990, 4, 2),
            phone="+1-212-555-0101",
            email="rory.vance@example.com",
        )
        call = Call(channel="browser", started_at=STARTED, correlation_id="call-a")
        session.add_all([provider, patient, call])
        session.flush()
        ids = {"provider": provider.id, "patient": patient.id, "call": call.id}
    ids["checkup"] = book(engine, ids, TUESDAY)
    return ids


def book(engine: Engine, ids: dict[str, int], at: datetime, status: str = "booked") -> int:
    with session_scope(engine) as session:
        row = Appointment(
            patient_id=ids["patient"],
            provider_id=ids["provider"],
            type_code="checkup",
            starts_at=at,
            ends_at=at + timedelta(minutes=30),
            status=status,
        )
        session.add(row)
        session.flush()
        return row.id


def audit(engine: Engine, call_id: int, tool: str, status: str = "ok", **args: Any) -> None:
    with session_scope(engine) as session:
        session.add(AuditLog(call_id=call_id, tool=tool, args=args, result_status=status))


def record(client: TestClient, reference: str = "call-a") -> Any:
    response = client.get(f"/api/calls/{reference}/record", headers=HEADERS)
    assert response.status_code == 200
    return response.json()


def test_a_call_that_identified_nobody_has_no_appointments(
    client: TestClient, clinic: dict[str, int]
) -> None:
    assert record(client) == {"appointments": [], "transfer": None, "outcome": None}


def test_the_identified_patients_coming_visits_are_listed(
    client: TestClient, engine: Engine, clinic: dict[str, int]
) -> None:
    book(engine, clinic, LATE_THURSDAY)
    book(engine, clinic, STARTED - timedelta(days=30))
    book(engine, clinic, STARTED + timedelta(days=9), status="cancelled")
    audit(engine, clinic["call"], "find_patient", "found", patient_id=clinic["patient"])

    assert record(client)["appointments"] == [
        {"type": "checkup", "day": "Tuesday", "status": "booked"},
        {"type": "checkup", "day": "Thursday", "status": "booked"},
    ]


def test_what_the_call_changed_comes_first(
    client: TestClient, engine: Engine, clinic: dict[str, int]
) -> None:
    cancelled = book(engine, clinic, STARTED + timedelta(days=9), status="cancelled")
    audit(engine, clinic["call"], "find_patient", "found", patient_id=clinic["patient"])
    audit(engine, clinic["call"], "cancel_appointment", "preview", appointment_id=cancelled)
    audit(engine, clinic["call"], "cancel_appointment", appointment_id=cancelled)

    assert record(client)["appointments"] == [
        {"type": "checkup", "day": "Wednesday", "status": "cancelled"},
        {"type": "checkup", "day": "Tuesday", "status": "booked"},
    ]


def test_a_preview_or_a_refused_change_is_no_change(
    client: TestClient, engine: Engine, clinic: dict[str, int]
) -> None:
    later = book(engine, clinic, LATE_THURSDAY)
    audit(engine, clinic["call"], "find_patient", "found", patient_id=clinic["patient"])
    audit(engine, clinic["call"], "move_appointment", "preview", appointment_id=later)
    audit(engine, clinic["call"], "move_appointment", "error:RuleViolation", appointment_id=later)

    assert [visit["day"] for visit in record(client)["appointments"]] == ["Tuesday", "Thursday"]


def test_another_calls_work_is_not_shown(
    client: TestClient, engine: Engine, clinic: dict[str, int]
) -> None:
    with session_scope(engine) as session:
        other = Call(channel="browser", started_at=STARTED, correlation_id="call-b")
        session.add(other)
        session.flush()
        other_id = other.id
    audit(engine, other_id, "find_patient", "found", patient_id=clinic["patient"])

    assert record(client)["appointments"] == []
    assert len(record(client, "call-b")["appointments"]) == 1


def test_a_handoff_shows_its_reason_and_nothing_else_about_it(
    client: TestClient, engine: Engine, clinic: dict[str, int]
) -> None:
    with session_scope(engine) as session:
        call = session.get_one(Call, clinic["call"])
        call.outcome = "missed_handoff"
        call.handoff_summary = {"reason": "emergency", "caller_name": "Rory Vance"}
        call.transcript = [{"speaker": "caller", "text": "my face is swollen", "at_seconds": 1}]
        call.patient_id = clinic["patient"]
    audit(engine, clinic["call"], "find_patient", "found", patient_id=clinic["patient"])

    body = record(client)

    assert body["transfer"] == "emergency"
    assert body["outcome"] == "missed_handoff"
    text = json.dumps(body)
    for private in ("Rory", "Vance", "1990", "555", "swollen", "example.com", "2027"):
        assert private not in text


def test_a_call_is_found_by_the_correlation_id_azure_gave_it(
    client: TestClient, records_settings: Settings
) -> None:
    response = client.post(
        event_grid_url(records_settings),
        json=incoming_call(acs_user(AGENT_ID), acs_user(CALLER_ID)),
    )
    assert response.status_code == 200

    assert record(client, "correlation-1") == {
        "appointments": [],
        "transfer": None,
        "outcome": None,
    }


def test_an_unknown_call_has_no_record(client: TestClient) -> None:
    assert client.get("/api/calls/nobody/record", headers=HEADERS).status_code == 404


def test_only_the_records_token_opens_it(
    client: TestClient, records_settings: Settings, clinic: dict[str, int]
) -> None:
    key = records_settings.access_key.get_secret_value()
    client.get(f"/calls?key={key}")  # the owner's session is no pass here either
    for headers in (
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": f"Bearer {key}"},
    ):
        response = client.get("/api/calls/call-a/record", headers=headers)
        assert response.status_code == 401
        assert response.headers["cache-control"] == "no-store"


def test_the_address_does_not_exist_without_a_token_in_the_settings(
    settings: Settings, engine: Engine, clinic: dict[str, int]
) -> None:
    with serve(settings, engine) as client:
        response = client.get("/api/calls/call-a/record", headers=HEADERS)

    assert response.status_code == 404
