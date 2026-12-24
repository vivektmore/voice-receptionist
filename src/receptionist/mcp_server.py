"""The clinic tools as an MCP server (stdio and streamable HTTP) and as Voice Live functions.

One table, `TOOLS`, names each tool, its description for the model and its request model;
the MCP tool list and `tool_specs()` (the function definitions the voice agent registers)
are both built from it, so the two cannot drift apart.

Every call, from the MCP server or from a call's orchestrator (which passes its own call_id),
goes through `invoke_tool`, which validates the arguments with the request model and runs the
tool through `tools.run_tool`, so each call leaves one audit row, also when the tool is
unknown or its arguments are invalid. Domain errors come back as tool errors carrying their
short, safe message and, as `error_kind`, the error's class name. Anything unexpected rolls
back the call's unit of work and comes back as a generic message with `error_kind`
`Internal`; the call is then audited as `error:Internal` in a unit of work of its own (best
effort: if that fails too, it is only logged), and failures are logged by type and stack
only, never with their message, which could hold personal data.

MCP calls pass `call_id=None`: the MCP endpoint is for the clinic owner, behind the access
key (`Authorization: Bearer <ACCESS_KEY>`), not part of a phone or browser call. The HTTP
transport is stateless and answers in JSON, so any replica can serve any request.
"""

import importlib.metadata
import json
import logging
import traceback
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, TypedDict

import anyio
from mcp.server import Server
from mcp.server.context import ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp_types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
    ToolAnnotations,
)
from pydantic import BaseModel, SecretStr, ValidationError
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from receptionist import tools
from receptionist.config import Settings, load_settings
from receptionist.db import make_engine
from receptionist.errors import DomainError, InvalidArguments, UnknownTool
from receptionist.guards import bearer_matches
from receptionist.models import (
    AvailabilityRequest,
    BookRequest,
    CancelRequest,
    FindPatientRequest,
    MoveRequest,
    RegisterPatientRequest,
)

logger = logging.getLogger(__name__)

SERVER_NAME = "swanvik-dental-receptionist"
GENERIC_ERROR = "Something went wrong; please try again."
INTERNAL_ERROR = "Internal"  # the error kind of an unexpected failure

_IDENTIFIED_FIRST = (
    "The caller must be identified first: ask for their full name and date of birth and call "
    "find_patient (or register_patient for a new patient), then pass the patient_id and "
    "identity_token it returned. "
)
_CONFIRM_STEP = (
    "This takes two calls. First call it without confirm_token as soon as you know what to "
    "change, without asking the caller to confirm first: nothing changes, and you get a "
    "confirm_token and a summary. Read the summary to the caller and ask them to confirm. "
    "Only after they say yes, call it again with the same arguments plus that confirm_token "
    "(valid for five minutes). If they say no, do not call it again."
)
_RETRY_KEY = (
    " idempotency_key: a fresh unique string for each new request; reuse it only to retry the "
    "same request."
)

# Every hint is explicit: hosts use them to warn before a call, and some reject tools that
# leave any of the four unset. `idempotent` holds because a repeated idempotency_key returns
# the first result; move and cancel are destructive because they change a booked appointment.
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
ADDITIVE_WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
DESTRUCTIVE_WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)


KEY = "idempotency_key"


class ToolRun(Protocol):
    """A clinic tool's function: `tools.check_availability` and the others."""

    def __call__(
        self,
        session: Session,
        settings: Settings,
        call_id: int | None,
        req: Any,
        /,
        *,
        now: datetime | None = None,
    ) -> BaseModel: ...


@dataclass(frozen=True)
class ClinicTool:
    """One clinic tool: its name and description for the model, and how to run it."""

    name: str
    description: str
    request: type[BaseModel]
    run: ToolRun
    annotations: ToolAnnotations

    @property
    def parameters(self) -> dict[str, Any]:
        """The request model's JSON Schema (plain: the request models nest no models)."""
        return self.request.model_json_schema()

    @property
    def takes_a_key(self) -> bool:
        return KEY in self.request.model_fields

    @property
    def parameters_on_a_call(self) -> dict[str, Any]:
        """The same without the idempotency key, which `invoke_tool` makes on a call: the voice
        agent has no use for it, and has talked to a caller about it."""
        schema = self.parameters
        schema["properties"] = {k: v for k, v in schema["properties"].items() if k != KEY}
        schema["required"] = [name for name in schema.get("required", []) if name != KEY]
        return schema


TOOLS: tuple[ClinicTool, ...] = (
    ClinicTool(
        name="check_availability",
        description=(
            "Find free appointment times. Use it whenever the caller wants to book or move a "
            "visit, before offering any time. type_code: cleaning (with a hygienist), checkup "
            "or emergency_exam (with a dentist). day: the date wanted, YYYY-MM-DD, clinic "
            "time (America/New_York). weekday: the day of the week that date must be; always "
            "give it when the caller named a day of the week. provider_name: only if the "
            "caller asks for someone. Returns up to five slots, nearest first; if that day has "
            "none, slots on the next open days and a note: tell the caller so. Offer the slots' "
            "summaries and pass the chosen slot's starts_at unchanged to book_appointment or "
            "move_appointment."
        ),
        request=AvailabilityRequest,
        run=tools.check_availability,
        annotations=READ_ONLY,
    ),
    ClinicTool(
        name="find_patient",
        description=(
            "Identify a caller who is an existing patient. Call it before any booking, move "
            "or cancellation, with the full name and date of birth (YYYY-MM-DD) the caller "
            "gives you; never identify a caller from their phone number alone. status found: "
            "returns patient_id, identity_token (valid for ten minutes) and their upcoming "
            "appointments; keep patient_id and identity_token for book_appointment, "
            "move_appointment and cancel_appointment. status ambiguous: ask for the phone "
            "number on file and call again with phone. status not_found: do what next_step says."
        ),
        request=FindPatientRequest,
        run=tools.find_patient,
        annotations=READ_ONLY,
    ),
    ClinicTool(
        name="register_patient",
        description=(
            "Register a new patient, after find_patient found no match. Needs the caller's "
            "full name, date of birth (YYYY-MM-DD) and a US phone number with area code. If "
            "the name and birth date are already on file it returns that patient instead "
            "(created false). Returns patient_id and identity_token for book_appointment."
        ),
        request=RegisterPatientRequest,
        run=tools.register_patient,
        annotations=ADDITIVE_WRITE,
    ),
    ClinicTool(
        name="book_appointment",
        description=(
            "Book a visit for an identified patient, at a time check_availability offered. "
            + _IDENTIFIED_FIRST
            + "starts_at: the slot's starts_at, unchanged. provider_id: only to keep the "
            "provider of the slot the caller chose. Read the returned summary to the caller."
        ),
        request=BookRequest,
        run=tools.book_appointment,
        annotations=ADDITIVE_WRITE,
    ),
    ClinicTool(
        name="move_appointment",
        description=(
            "Move one of the identified patient's booked appointments to a new time that "
            "check_availability offered. "
            + _IDENTIFIED_FIRST
            + "appointment_id: from find_patient's upcoming appointments. "
            + _CONFIRM_STEP
        ),
        request=MoveRequest,
        run=tools.move_appointment,
        annotations=DESTRUCTIVE_WRITE,
    ),
    ClinicTool(
        name="cancel_appointment",
        description=(
            "Cancel one of the identified patient's booked appointments. "
            + _IDENTIFIED_FIRST
            + "appointment_id: from find_patient's upcoming appointments. "
            + _CONFIRM_STEP
        ),
        request=CancelRequest,
        run=tools.cancel_appointment,
        annotations=DESTRUCTIVE_WRITE,
    ),
)
_BY_NAME = {tool.name: tool for tool in TOOLS}


class FunctionSpec(TypedDict):
    """A function definition in the Realtime / Voice Live session shape."""

    type: Literal["function"]
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolReply:
    """A tool call's JSON reply for the model. `error_kind` names what went wrong in a
    refused or failed call (the domain error's class name, or `Internal`), None on success."""

    payload: dict[str, Any]
    error_kind: str | None = None

    @property
    def is_error(self) -> bool:
        return self.error_kind is not None


def tool_specs() -> list[FunctionSpec]:
    """The clinic tools as Voice Live function definitions."""
    return [
        {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters_on_a_call,
        }
        for tool in TOOLS
    ]


def list_tools() -> list[Tool]:
    """The clinic tools as MCP tool definitions."""
    return [
        Tool(
            name=tool.name,
            description=tool.description + (_RETRY_KEY if tool.takes_a_key else ""),
            input_schema=tool.parameters,
            annotations=tool.annotations,
        )
        for tool in TOOLS
    ]


def invoke_tool(
    engine: Engine,
    settings: Settings,
    call_id: int | None,
    name: str,
    arguments: dict[str, Any],
    *,
    now: datetime | None = None,
) -> ToolReply:
    """Validate the arguments and run the tool as one unit of work; never raises. `now` is
    the time the tool runs at (the current time if None), for runs on a fake clock."""
    tool = _BY_NAME.get(name)

    def call(session: Session) -> dict[str, Any]:
        if tool is None:
            tools.reject_unknown_tool(session, call_id, name)
            raise UnknownTool(name)
        given = arguments
        if call_id is not None and tool.takes_a_key and KEY not in given:
            given = {**given, KEY: tools.call_key(session, call_id, name, given)}
        # Validation runs inside the unit of work so that a refused call is audited too.
        try:
            request = tool.request.model_validate(given)
        except ValidationError as exc:
            fields = sorted({str(error["loc"][0]) for error in exc.errors() if error["loc"]})
            tools.reject_arguments(session, call_id, name, fields)
            raise InvalidArguments(
                f"Invalid arguments for {name}: {describe_invalid_arguments(exc)}"
            ) from None
        # The reply is built inside the unit of work too, so a failure there rolls it back.
        return _dump(tool.run(session, settings, call_id, request, now=now))

    try:
        return ToolReply(tools.run_tool(engine, call))
    except DomainError as exc:
        return _error(exc.message, type(exc).__name__)
    except Exception as exc:
        label = name if tool is not None else "unknown tool"
        stack = "".join(traceback.format_tb(exc.__traceback__))
        logger.error("Tool %s failed: %s\n%s", label, type(exc).__name__, stack)
        _record_failure(engine, call_id, name, label)
        return _error(GENERIC_ERROR, INTERNAL_ERROR)


def _record_failure(engine: Engine, call_id: int | None, name: str, label: str) -> None:
    """Audit an unexpected failure; if even that fails (say, the database is down), log the
    exception's type only."""
    try:
        tools.record_failure(engine, call_id, name)
    except Exception as exc:
        logger.error(
            "The audit row for a failed %s call was not written: %s", label, type(exc).__name__
        )


def create_mcp_server(engine: Engine, settings: Settings) -> Server[Any]:
    """An MCP server exposing the clinic tools; calls run with `call_id=None`."""

    async def on_list_tools(
        ctx: ServerRequestContext[Any], params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(tools=list_tools())

    async def on_call_tool(
        ctx: ServerRequestContext[Any], params: CallToolRequestParams
    ) -> CallToolResult:
        # The tools use the database synchronously, so they run off the event loop.
        reply = await anyio.to_thread.run_sync(
            invoke_tool, engine, settings, None, params.name, params.arguments or {}
        )
        return CallToolResult(
            content=[TextContent(text=json.dumps(reply.payload))],
            structured_content=reply.payload,
            is_error=reply.is_error,
        )

    return Server(
        SERVER_NAME,
        version=importlib.metadata.version("receptionist"),
        instructions="Front-desk tools for Swanvik Dental Studio, a fictional dental clinic.",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


def http_app(
    server: Server[Any], access_key: SecretStr
) -> tuple[ASGIApp, StreamableHTTPSessionManager]:
    """The streamable HTTP endpoint behind the access key, and its session manager, whose
    `run()` must wrap the hosting app's lifespan."""
    sessions = StreamableHTTPSessionManager(app=server, json_response=True, stateless=True)
    return RequireAccessKey(StreamableHTTPASGIApp(sessions), access_key), sessions


class RequireAccessKey:
    """ASGI guard: pass a request on only with `Authorization: Bearer <access key>`."""

    def __init__(self, app: ASGIApp, access_key: SecretStr) -> None:
        self._app = app
        self._key = access_key

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if bearer_matches(Headers(scope=scope).get("authorization", ""), self._key):
            await self._app(scope, receive, send)
            return
        response = JSONResponse(
            {"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
        )
        await response(scope, receive, send)


def main() -> None:
    """Serve the clinic tools over stdio: `uv run python -m receptionist.mcp_server`."""
    settings = load_settings()
    engine = make_engine(settings)
    try:
        anyio.run(_serve_stdio, create_mcp_server(engine, settings))
    finally:
        engine.dispose()


async def _serve_stdio(server: Server[Any]) -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def describe_invalid_arguments(exc: ValidationError) -> str:
    """The fields at fault and what is wrong with each, without echoing the values given."""
    problems = (
        f"{'.'.join(str(part) for part in error['loc']) or 'arguments'}: {error['msg']}"
        for error in exc.errors(include_url=False, include_input=False)
    )
    return "; ".join(problems)


def _dump(result: BaseModel) -> dict[str, Any]:
    return result.model_dump(mode="json")


def _error(message: str, kind: str) -> ToolReply:
    return ToolReply({"error": message}, error_kind=kind)


if __name__ == "__main__":  # pragma: no cover
    main()
