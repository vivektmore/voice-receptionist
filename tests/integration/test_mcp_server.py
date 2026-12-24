"""The MCP server against a real Postgres: in-memory client, HTTP transport and stdio entry."""

import json
import os
import sys
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx2
import pytest
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult
from pydantic import SecretStr
from sqlalchemy import Engine, select
from starlette.responses import PlainTextResponse
from starlette.types import Receive, Scope, Send

from receptionist import mcp_server, patients, tools
from receptionist.config import Settings
from receptionist.db import Appointment, AuditLog, Patient, Provider, session_scope
from receptionist.server import create_app

pytestmark = pytest.mark.anyio

TZ = ZoneInfo("America/New_York")
TOOL_NAMES = {
    "check_availability",
    "find_patient",
    "register_patient",
    "book_appointment",
    "move_appointment",
    "cancel_appointment",
}
JANE = {"full_name": "Jane Doe", "date_of_birth": "1985-06-15"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def jane_id(engine: Engine) -> int:
    with session_scope(engine) as session:
        session.add_all(
            [
                Provider(name="Dr. Ada Lowell", role="dentist"),
                Provider(name="Casey Hall", role="hygienist"),
            ]
        )
        jane = Patient(
            full_name="Jane Doe", date_of_birth=date(1985, 6, 15), phone="+1-212-555-0142"
        )
        session.add(jane)
        session.flush()
        return jane.id


@pytest.fixture
async def client(engine: Engine, settings: Settings) -> AsyncIterator[Client]:
    async with Client(mcp_server.create_mcp_server(engine, settings)) as connected:
        yield connected


def payload(result: CallToolResult) -> Any:
    """The tool's JSON reply, read from its text content."""
    [content] = result.content
    assert content.type == "text"
    return json.loads(content.text)


def a_week_ahead() -> str:
    return (datetime.now(TZ).date() + timedelta(days=7)).isoformat()


async def identify(client: Client) -> dict[str, Any]:
    result = await client.call_tool("find_patient", JANE)
    assert not result.is_error
    match: dict[str, Any] = payload(result)
    assert match["status"] == "found"
    return match


async def book_first_slot(client: Client, match: dict[str, Any]) -> dict[str, Any]:
    slots = payload(
        await client.call_tool(
            "check_availability", {"type_code": "checkup", "day": a_week_ahead()}
        )
    )["slots"]
    result = await client.call_tool(
        "book_appointment",
        {
            "patient_id": match["patient_id"],
            "identity_token": match["identity_token"],
            "type_code": "checkup",
            "starts_at": slots[0]["starts_at"],
            "idempotency_key": "mcp-book-1",
        },
    )
    assert not result.is_error
    booked: dict[str, Any] = payload(result)
    return booked


def audit_statuses(engine: Engine) -> list[tuple[str, str]]:
    with session_scope(engine) as session:
        rows = session.scalars(select(AuditLog).order_by(AuditLog.id))
        return [(row.tool, row.result_status) for row in rows]


def audit_args(engine: Engine) -> list[dict[str, Any]]:
    with session_scope(engine) as session:
        return list(session.scalars(select(AuditLog.args).order_by(AuditLog.id)))


async def test_lists_six_tools(client: Client) -> None:
    listed = await client.list_tools()

    assert {tool.name for tool in listed.tools} == TOOL_NAMES
    descriptions = {tool.name: tool.description or "" for tool in listed.tools}
    for name in ("book_appointment", "move_appointment", "cancel_appointment"):
        assert "identity_token" in descriptions[name]
        assert "date of birth" in descriptions[name]
    for name in ("move_appointment", "cancel_appointment"):
        assert "confirm_token" in descriptions[name]


async def test_book_via_mcp(client: Client, engine: Engine, jane_id: int) -> None:
    match = await identify(client)

    booked = await book_first_slot(client, match)

    assert booked["status"] == "booked"
    assert booked["provider_name"] == "Dr. Ada Lowell"
    with session_scope(engine) as session:
        row = session.get(Appointment, booked["appointment_id"])
        assert row is not None
        assert (row.patient_id, row.status) == (jane_id, "booked")
    assert audit_statuses(engine) == [
        ("find_patient", "found"),
        ("check_availability", "ok"),
        ("book_appointment", "ok"),
    ]


async def test_cancel_via_mcp_needs_the_confirm_step(
    client: Client, engine: Engine, jane_id: int
) -> None:
    match = await identify(client)
    booked = await book_first_slot(client, match)
    request = {
        "patient_id": match["patient_id"],
        "identity_token": match["identity_token"],
        "appointment_id": booked["appointment_id"],
        "idempotency_key": "mcp-cancel-1",
    }

    preview = payload(await client.call_tool("cancel_appointment", request))
    with session_scope(engine) as session:
        assert session.get(Appointment, booked["appointment_id"]).status == "booked"  # type: ignore[union-attr]
    cancelled = payload(
        await client.call_tool(
            "cancel_appointment", {**request, "confirm_token": preview["confirm_token"]}
        )
    )

    assert preview["summary"].startswith("Cancel Jane Doe's checkup")
    assert cancelled["status"] == "cancelled"


async def test_domain_error_returns_its_safe_message(client: Client, engine: Engine) -> None:
    result = await client.call_tool(
        "book_appointment",
        {
            "patient_id": 1,
            "type_code": "checkup",
            "starts_at": "2030-01-08T10:00:00-05:00",
            "idempotency_key": "no-token",
        },
    )

    assert result.is_error
    assert payload(result) == {
        "error": "The caller is not verified for this patient; confirm their full name and "
        "date of birth with find_patient first."
    }
    assert audit_statuses(engine) == [("book_appointment", "error:IdentityNotVerified")]


async def test_invalid_input_returns_tool_error_not_traceback(
    client: Client, engine: Engine
) -> None:
    result = await client.call_tool(
        "book_appointment",
        {"patient_id": "not-a-number", "type_code": "root_canal", "starts_at": "soon"},
    )

    assert result.is_error
    text = result.content[0].text  # type: ignore[union-attr]
    assert "Traceback" not in text
    assert "not-a-number" not in text  # inputs are not echoed back
    error = payload(result)["error"]
    assert error.startswith("Invalid arguments for book_appointment:")
    for field in ("patient_id", "type_code", "starts_at", "idempotency_key"):
        assert field in error
    assert audit_statuses(engine) == [("book_appointment", "error:InvalidArguments")]


async def test_unknown_tool_is_a_tool_error_and_is_audited(client: Client, engine: Engine) -> None:
    result = await client.call_tool("drop_tables", {"full_name": "Jane Doe"})
    long_name = await client.call_tool("x" * 100, {})

    assert result.is_error
    assert payload(result) == {"error": "Unknown tool: drop_tables"}
    assert long_name.is_error
    assert audit_statuses(engine) == [
        ("drop_tables", "error:UnknownTool"),
        ("x" * 64, "error:UnknownTool"),  # cut to fit the audit column
    ]
    assert audit_args(engine) == [{}, {}]  # the arguments given are not recorded


def broken(*args: object) -> None:
    message = f"lookup failed for {JANE['full_name']}"  # kept off the raising line
    raise RuntimeError(message)


async def test_unexpected_failure_returns_generic_message_and_logs_no_personal_data(
    client: Client,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(patients, "find", broken)

    result = await client.call_tool("find_patient", JANE)

    assert result.is_error
    assert payload(result) == {"error": "Something went wrong; please try again."}
    assert "find_patient failed: RuntimeError" in caplog.text
    assert "Jane Doe" not in caplog.text
    assert audit_statuses(engine) == [("find_patient", "error:Internal")]
    assert audit_args(engine) == [{}]


async def test_failure_to_reply_rolls_back_and_is_audited_as_internal(
    client: Client, engine: Engine, jane_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_server, "_dump", broken)

    result = await client.call_tool("find_patient", JANE)

    assert result.is_error
    assert payload(result) == {"error": "Something went wrong; please try again."}
    # The tool's own "found" row was rolled back with the rest; one row records the failure.
    assert audit_statuses(engine) == [("find_patient", "error:Internal")]


async def test_failure_to_audit_a_failure_still_returns_the_generic_message(
    client: Client, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(patients, "find", broken)
    monkeypatch.setattr(tools, "record_failure", broken)

    result = await client.call_tool("find_patient", JANE)

    assert result.is_error
    assert payload(result) == {"error": "Something went wrong; please try again."}
    assert "audit row for a failed find_patient call was not written: RuntimeError" in (caplog.text)
    assert "Jane Doe" not in caplog.text


def test_tool_specs_match_the_mcp_tools_but_for_the_key_a_call_makes_itself() -> None:
    specs = mcp_server.tool_specs()
    tools = mcp_server.list_tools()

    assert [spec["name"] for spec in specs] == [tool.name for tool in tools]
    assert {spec["name"] for spec in specs} == TOOL_NAMES
    for spec, tool in zip(specs, tools, strict=True):
        assert spec["type"] == "function"
        assert (tool.description or "").startswith(spec["description"])
        schema = json.loads(json.dumps(tool.input_schema))
        if schema["properties"].pop("idempotency_key", None) is not None:
            schema["required"].remove("idempotency_key")
            assert "idempotency_key" in (tool.description or "")
        assert spec["parameters"] == schema
        assert spec["parameters"]["type"] == "object"
        assert "$ref" not in json.dumps(spec) and "$defs" not in json.dumps(spec)


def test_every_tool_declares_all_four_hints() -> None:
    hints = {}
    for tool in mcp_server.list_tools():
        assert tool.annotations is not None, tool.name
        a = tool.annotations
        hints[tool.name] = (
            a.read_only_hint,
            a.destructive_hint,
            a.idempotent_hint,
            a.open_world_hint,
        )

    assert all(isinstance(v, bool) for h in hints.values() for v in h)
    assert {n for n, h in hints.items() if h[0]} == {"check_availability", "find_patient"}
    assert {n for n, h in hints.items() if h[1]} == {"move_appointment", "cancel_appointment"}


def test_http_transport_requires_access_key(engine: Engine, settings: Settings) -> None:
    http = TestClient(create_app(settings, engine))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    missing = http.post("/mcp", json=body)
    wrong = http.post("/mcp", json=body, headers={"Authorization": "Bearer wrong-key"})
    not_bearer = http.post(
        "/mcp",
        json=body,
        headers={"Authorization": f"Basic {settings.access_key.get_secret_value()}"},
    )

    for response in (missing, wrong, not_bearer):
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
    assert http.get("/health").json() == {"status": "ok", "automation": "on"}


@pytest.mark.parametrize("configured", ["", "   "])
def test_access_key_guard_fails_closed_on_an_empty_key(configured: str) -> None:
    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        await PlainTextResponse("reached")(scope, receive, send)

    http = TestClient(mcp_server.RequireAccessKey(inner, SecretStr(configured)))

    for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": f"Bearer {configured}"}):
        assert http.post("/", headers=headers).status_code == 401


def test_stdio_main_disposes_its_engine(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    disposed: list[bool] = []

    class FakeEngine:
        def dispose(self) -> None:
            disposed.append(True)

    def stopped(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(mcp_server, "load_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "make_engine", lambda _: FakeEngine())
    monkeypatch.setattr(mcp_server.anyio, "run", stopped)

    with pytest.raises(KeyboardInterrupt):
        mcp_server.main()

    assert disposed == [True]


async def test_http_transport_serves_tools_with_access_key(
    engine: Engine, settings: Settings, jane_id: int
) -> None:
    app = create_app(settings, engine)
    key = settings.access_key.get_secret_value()
    http = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {key}"},
    )

    async with (
        app.router.lifespan_context(app),
        http,
        Client(streamable_http_client("http://testserver/mcp", http_client=http)) as client,
    ):
        listed = await client.list_tools()
        match = await identify(client)

    assert {tool.name for tool in listed.tools} == TOOL_NAMES
    assert match["patient_id"] == jane_id


async def test_stdio_entry_lists_tools(postgres_url: str, settings: Settings) -> None:
    # The `settings` fixture has put every required variable in the environment.
    env = {**os.environ, "DATABASE_URL": postgres_url}
    server = StdioServerParameters(
        command=sys.executable, args=["-m", "receptionist.mcp_server"], env=env
    )

    async with Client(server) as client:
        listed = await client.list_tools()

    assert {tool.name for tool in listed.tools} == TOOL_NAMES
