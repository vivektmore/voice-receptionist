"""Calls in: Event Grid's `IncomingCall`, Call Automation's callbacks and the media socket.

A browser call (the call page dials the agent's ACS identity) is always answered. A phone
call is answered only to `ACS_PHONE_NUMBER`, and only from a number in
`ALLOWED_CALLER_NUMBERS` (both compared in E.164; an empty list lets no phone call through);
any other phone call is rejected. Calls to other ACS identities (such as the front desk's)
are left alone. Nothing is answered until `ACS_RESOURCE_ID` is set, because without it the
callbacks and the media socket cannot be checked.

Answering streams the call's mixed audio, PCM16 24 kHz mono, both ways over
`wss://<public host>/media/<call id>`. Every address handed to Azure carries a token for its
own purpose and call, never the access key:
- Event Grid: `/api/events/incoming?token=<webhook secret>` (derived from the access key);
- callbacks: `/api/events/callback?call=<id>&token=<callback token>`;
- media: `/media/<id>?token=<media token>`.
Callbacks and the media socket must also carry Call Automation's signed token
(`Authorization: Bearer`), checked against its published keys.

The call is recorded from `CallConnected` when `RECORDING_CONTAINER_URL` is set. What
happens on a handoff, after a call and when a recording is ready is up to `CallingHooks`.
"""

import argparse
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

import anyio
from fastapi import APIRouter, Query, Request, WebSocket
from fastapi.responses import JSONResponse, Response
from sqlalchemy import Engine

from receptionist import tokens
from receptionist.acs import (
    INCOMING_CALL,
    RECORDING_FILE_STATUS_UPDATED,
    SUBSCRIPTION_VALIDATION,
    AcsTokenVerifier,
    CallbackEvent,
    CallControl,
    EventError,
    IdentityIssuer,
    IncomingCall,
    RecordingReady,
    SdkCallControl,
    SdkIdentityIssuer,
    events_of,
    parse_callback,
    parse_incoming_call,
    parse_recording_ready,
)
from receptionist.call import (
    CallOrchestrator,
    CallRecord,
    Clock,
    HandoffOutcome,
    HandoffSink,
    HandoffSummary,
    SystemClock,
    ToolInvoker,
    clinic_tools,
)
from receptionist.config import Settings, load_settings
from receptionist.db import Call, CallChannel, session_scope
from receptionist.media_bridge import CallLine, TranscriptFeeds, TranscriptTap, run_call
from receptionist.phone_numbers import to_e164
from receptionist.voice_session import AzureVoiceLiveSession, VoiceSession

logger = logging.getLogger(__name__)

MEDIA_TOKEN_LIFETIME = timedelta(minutes=10)  # from answering to the media socket opening
CALLBACK_TOKEN_LIFETIME = timedelta(hours=1)  # the call and its recording's state events
REMEMBERED_CALLS = 1000  # server call ids kept to match recordings and repeated deliveries
POLICY_VIOLATION = 1008


# --- Hooks --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CallContext:
    """Which call a hook is about."""

    call_id: int
    channel: CallChannel
    call_connection_id: str | None
    server_call_id: str | None


type HandoffProvider = Callable[[CallContext], HandoffSink]


def no_front_desk(context: CallContext) -> HandoffSink:
    """Until the front desk page exists, nobody answers a handoff."""

    async def ring(summary: HandoffSummary) -> HandoffOutcome:
        logger.info("Call %s: no front desk to ring", context.call_id)
        return "missed"

    return ring


async def log_finished_call(record: CallRecord) -> None:
    logger.info(
        "Call %s finished (%s): outcome=%s duration_s=%.1f",
        record.call_id,
        record.channel,
        record.outcome,
        record.duration_seconds,
    )


async def log_recording(recording: RecordingReady) -> None:
    logger.info(
        "Recording %s ready for call %s (%d files)",
        recording.recording_id,
        recording.call_id,
        len(recording.content_locations),
    )


async def log_call_event(context: CallContext, event: CallbackEvent) -> None:
    logger.debug("Call %s: %s", context.call_id, event.type)


async def open_voice_live(settings: Settings) -> VoiceSession:
    session = AzureVoiceLiveSession(settings)
    await session.open()
    return session


@dataclass
class CallingHooks:
    """What other parts of the app plug into a call; each has a safe default."""

    on_handoff: HandoffProvider = no_front_desk
    on_call_finished: Callable[[CallRecord], Awaitable[None]] = log_finished_call
    on_recording_ready: Callable[[RecordingReady], Awaitable[None]] = log_recording
    on_call_event: Callable[[CallContext, CallbackEvent], Awaitable[None]] = log_call_event
    voice_session_factory: Callable[[Settings], Awaitable[VoiceSession]] = open_voice_live


# --- Calls in progress --------------------------------------------------------------------


@dataclass(eq=False)
class ActiveCall:
    call_id: int
    channel: CallChannel
    caller_id: str | None  # the browser caller's ACS identity, for its live transcript
    callback_url: str  # handed to Call Automation once, so every request uses the same token
    call_connection_id: str | None = None
    server_call_id: str | None = None
    bridged: bool = False
    disconnected: anyio.Event = field(default_factory=anyio.Event)

    def context(self) -> CallContext:
        return CallContext(
            call_id=self.call_id,
            channel=self.channel,
            call_connection_id=self.call_connection_id,
            server_call_id=self.server_call_id,
        )


class CallRegistry:
    """The calls this process answered and has not finished. The app runs as one replica:
    the callbacks and media socket of a call reach the process that answered it."""

    def __init__(self) -> None:
        self._calls: dict[int, ActiveCall] = {}
        self._server_calls: OrderedDict[str, int] = OrderedDict()
        self._contexts: OrderedDict[str, None] = OrderedDict()

    def first_delivery(self, incoming_call_context: str) -> bool:
        """False for an incoming call already seen: Event Grid delivers at least once."""
        if incoming_call_context in self._contexts:
            return False
        _remember(self._contexts, incoming_call_context, None)
        return True

    def add(self, call: ActiveCall) -> None:
        self._calls[call.call_id] = call

    def connected(self, call: ActiveCall, server_call_id: str | None) -> None:
        if server_call_id:
            call.server_call_id = server_call_id
            _remember(self._server_calls, server_call_id, call.call_id)

    def get(self, call_id: int) -> ActiveCall | None:
        return self._calls.get(call_id)

    def remove(self, call: ActiveCall) -> None:
        self._calls.pop(call.call_id, None)

    @property
    def server_call_ids(self) -> dict[str, int]:
        return dict(self._server_calls)


def _remember[V](items: OrderedDict[str, V], key: str, value: V) -> None:
    items[key] = value
    while len(items) > REMEMBERED_CALLS:
        items.popitem(last=False)


# --- Admission ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Admission:
    action: Literal["answer", "reject", "ignore"]
    channel: CallChannel | None
    reason: str  # for the log; never a number


def admit(call: IncomingCall, settings: Settings, agent_id: str | None) -> Admission:
    """Whether to answer `call`; numbers are compared in E.164."""
    if call.to.is_phone:
        if settings.acs_phone_number is None:
            return Admission("reject", None, "phone calling is off")
        if to_e164(call.to.phone_number or "") != settings.acs_phone_number:
            return Admission("reject", None, "a number that is not the clinic's")
        caller = to_e164(call.caller.phone_number or "")
        if caller is None or caller not in settings.allowed_caller_numbers:
            return Admission("reject", None, "a caller who is not on the allow list")
        return Admission("answer", "phone", "an allowed caller")
    if call.to.raw_id == agent_id and not call.caller.is_phone:
        return Admission("answer", "browser", "the call page")
    return Admission("ignore", None, "a call to another identity")


# --- The calling service ------------------------------------------------------------------


class CallStore:
    """Creates each call's row, whose id ties the call's audit rows and tokens together."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    async def start(self, channel: CallChannel, started_at: datetime) -> int:
        def insert() -> int:
            with session_scope(self._engine) as session:
                row = Call(channel=channel, started_at=started_at)
                session.add(row)
                session.flush()
                return row.id

        return await anyio.to_thread.run_sync(insert)


@dataclass(eq=False)
class Calling:
    """Everything the calling routes use, on `app.state.calling`; tests swap parts."""

    settings: Settings
    hooks: CallingHooks
    control: CallControl
    identities: IdentityIssuer
    verifier: AcsTokenVerifier
    store: CallStore
    tools: ToolInvoker
    clock: Clock = field(default_factory=SystemClock)
    calls: CallRegistry = field(default_factory=CallRegistry)
    feeds: TranscriptFeeds = field(default_factory=TranscriptFeeds)
    _agent_id: str | None = None
    _agent_lock: anyio.Lock | None = None

    @classmethod
    def create(cls, settings: Settings, engine: Engine) -> "Calling":
        return cls(
            settings=settings,
            hooks=CallingHooks(),
            control=SdkCallControl(settings.acs_connection_string),
            identities=SdkIdentityIssuer(settings.acs_connection_string),
            verifier=AcsTokenVerifier(settings.acs_resource_id),
            store=CallStore(engine),
            tools=clinic_tools(engine, settings),
        )

    async def aclose(self) -> None:
        await self.control.aclose()
        await self.identities.aclose()

    async def agent_id(self) -> str:
        """The identity the call page dials; made once per process."""
        if self._agent_lock is None:
            self._agent_lock = anyio.Lock()
        async with self._agent_lock:
            if self._agent_id is None:
                self._agent_id = await self.identities.agent()
            return self._agent_id

    # --- Addresses handed to Azure ---

    def callback_url(self, call_id: int) -> str:
        token = tokens.issue(
            self.settings.access_key,
            "callback",
            "callback",
            call_id,
            CALLBACK_TOKEN_LIFETIME,
            self.clock.now(),
        )
        return f"{self._base('https')}/api/events/callback?call={call_id}&token={token}"

    def media_url(self, call_id: int) -> str:
        token = tokens.issue(
            self.settings.access_key,
            "media",
            "media",
            call_id,
            MEDIA_TOKEN_LIFETIME,
            self.clock.now(),
        )
        return f"{self._base('wss')}/media/{call_id}?token={token}"

    def _base(self, secure_scheme: str) -> str:
        scheme, _, rest = self.settings.public_base_url.rstrip("/").partition("://")
        if secure_scheme == "wss":
            scheme = "wss" if scheme == "https" else "ws"
        return f"{scheme}://{rest}"

    def accepts(self, purpose: Literal["media", "callback"], call_id: int, token: str) -> bool:
        return tokens.is_valid(
            self.settings.access_key, token, purpose, purpose, call_id, self.clock.now()
        )

    # --- Event Grid ---

    async def incoming(self, data: dict[str, Any]) -> None:
        call = parse_incoming_call(data)
        if not self.calls.first_delivery(call.incoming_call_context):
            logger.info("Ignored a repeated incoming call event")
            return
        agent = None if call.to.is_phone else await self.agent_id()
        admission = admit(call, self.settings, agent)
        if admission.action == "ignore":
            logger.debug("Left an incoming call alone: %s", admission.reason)
            return
        if admission.action == "answer" and self.settings.acs_resource_id is None:
            admission = Admission("reject", None, "ACS_RESOURCE_ID is not set")
        if admission.action == "reject" or admission.channel is None:
            logger.warning("Rejected an incoming call: %s", admission.reason)
            await self.control.reject(call.incoming_call_context)
            return
        await self._answer(call, admission.channel)

    async def _answer(self, call: IncomingCall, channel: CallChannel) -> None:
        call_id = await self.store.start(channel, self.clock.now())
        active = ActiveCall(
            call_id=call_id,
            channel=channel,
            caller_id=call.caller.raw_id if channel == "browser" else None,
            callback_url=self.callback_url(call_id),
        )
        self.calls.add(active)
        try:
            answered = await self.control.answer(
                call.incoming_call_context,
                callback_url=active.callback_url,
                media_url=self.media_url(call_id),
                operation_context=str(call_id),
            )
        except Exception as exc:
            logger.error("Call %s: answering failed: %s", call_id, type(exc).__name__)
            self.calls.remove(active)
            return
        active.call_connection_id = answered.call_connection_id
        self.calls.connected(active, answered.server_call_id or call.server_call_id)
        logger.info("Call %s answered (%s)", call_id, channel)

    async def recording_ready(self, subject: str, data: dict[str, Any]) -> None:
        recording = parse_recording_ready(subject, data, self.calls.server_call_ids)
        await self.hooks.on_recording_ready(recording)

    # --- Call Automation callbacks ---

    async def callback(self, call_id: int, event: CallbackEvent) -> None:
        active = self.calls.get(call_id)
        if active is None:
            logger.debug("Call %s: %s after the call ended", call_id, event.type)
            return
        if event.type == "CallConnected":
            self.calls.connected(active, event.server_call_id)
            await self._start_recording(active)
        elif event.type == "CallDisconnected":
            active.disconnected.set()
            if not active.bridged:
                self.calls.remove(active)
        await self.hooks.on_call_event(active.context(), event)

    async def _start_recording(self, active: ActiveCall) -> None:
        container = self.settings.recording_container_url
        if container is None or active.server_call_id is None:
            logger.info("Call %s: recording is off", active.call_id)
            return
        try:
            recording_id = await self.control.start_recording(
                active.server_call_id,
                callback_url=active.callback_url,
                container_url=container,
            )
        except Exception as exc:
            logger.error("Call %s: recording did not start: %s", active.call_id, type(exc).__name__)
            return
        logger.info("Call %s: recording %s started", active.call_id, recording_id)

    # --- The media socket ---

    async def bridge(self, websocket: WebSocket, active: ActiveCall) -> None:
        line = CallLine(websocket, self.clock, active.disconnected)
        try:
            session = await self.hooks.voice_session_factory(self.settings)
        except Exception as exc:
            logger.error(
                "Call %s: the voice service is unavailable: %s", active.call_id, type(exc).__name__
            )
            await self._hang_up(active)
            await line.close()
            self.calls.remove(active)
            return
        caller_id = active.caller_id
        tapped = TranscriptTap(
            session,
            lambda line_: self.feeds.publish(caller_id, line_) if caller_id else None,
        )
        orchestrator = CallOrchestrator(
            tapped,
            self.settings,
            call_id=active.call_id,
            channel=active.channel,
            tools=self.tools,
            clock=self.clock,
            on_barge_in=line.stop_audio,
        )
        try:
            record = await run_call(line, orchestrator, self.hooks.on_handoff(active.context()))
            if not line.caller_left and record.outcome != "handed_off":
                await line.wait_for_playback()
                await self._hang_up(active)
            try:
                await self.hooks.on_call_finished(record)
            except Exception as exc:
                logger.error(
                    "Call %s: finishing the call failed: %s", active.call_id, type(exc).__name__
                )
        finally:
            if caller_id:
                self.feeds.end(caller_id)
            self.calls.remove(active)
            await line.close()

    async def _hang_up(self, active: ActiveCall) -> None:
        if active.call_connection_id is None:
            return
        try:
            await self.control.hang_up(active.call_connection_id)
        except Exception as exc:
            logger.warning("Call %s: hanging up failed: %s", active.call_id, type(exc).__name__)


# --- Routes -------------------------------------------------------------------------------

router = APIRouter()


def _calling(request: Request | WebSocket) -> Calling:
    calling: Calling = request.app.state.calling
    return calling


UNAUTHORIZED = JSONResponse({"error": "unauthorized"}, status_code=401)


async def _events(request: Request) -> list[dict[str, Any]] | None:
    try:
        return [dict(event) for event in events_of(await request.json())]
    except (ValueError, EventError):
        return None


@router.post("/api/events/incoming", include_in_schema=False)
async def event_grid(request: Request, token: str = Query(default="")) -> Response:
    """Event Grid deliveries: the subscription handshake, incoming calls and recordings."""
    calling = _calling(request)
    if not tokens.is_webhook_secret(calling.settings.access_key, token):
        logger.warning("Refused an Event Grid delivery without the webhook secret")
        return UNAUTHORIZED
    events = await _events(request)
    if events is None:
        return JSONResponse({"error": "expected a JSON array of events"}, status_code=400)
    for event in events:
        kind = event.get("eventType")
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        try:
            if kind == SUBSCRIPTION_VALIDATION:
                logger.info("Event Grid subscription validated")
                return JSONResponse({"validationResponse": data.get("validationCode")})
            if kind == INCOMING_CALL:
                await calling.incoming(data)
            elif kind == RECORDING_FILE_STATUS_UPDATED:
                await calling.recording_ready(str(event.get("subject", "")), data)
        except EventError as exc:
            logger.warning("Ignored an unexpected %s event: %s", kind, exc)
    return JSONResponse({})


@router.post("/api/events/callback", include_in_schema=False)
async def call_automation_callback(
    request: Request, call: int = Query(), token: str = Query(default="")
) -> Response:
    calling = _calling(request)
    signed = await calling.verifier.verify(request.headers.get("authorization"))
    if not (signed and calling.accepts("callback", call, token)):
        logger.warning("Refused a Call Automation callback for call %s", call)
        return UNAUTHORIZED
    events = await _events(request)
    if events is None:
        return JSONResponse({"error": "expected a JSON array of events"}, status_code=400)
    for event in events:
        parsed = parse_callback(event)
        if parsed is not None:
            await calling.callback(call, parsed)
    return JSONResponse({})


@router.websocket("/media/{call_id}")
async def media(websocket: WebSocket, call_id: int, token: str = Query(default="")) -> None:
    calling = _calling(websocket)
    signed = await calling.verifier.verify(websocket.headers.get("authorization"))
    active = calling.calls.get(call_id)
    if (
        not (signed and calling.accepts("media", call_id, token))
        or active is None
        or active.bridged
    ):
        logger.warning("Refused a media connection for call %s", call_id)
        await websocket.close(code=POLICY_VIOLATION)
        return
    active.bridged = True
    await websocket.accept()
    await calling.bridge(websocket, active)


# --- Owner's command line -----------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    """`uv run python -m receptionist.calling event-grid-url`: the address to give the Event
    Grid subscription for incoming calls and recordings (it holds the webhook secret)."""
    parser = argparse.ArgumentParser(prog="python -m receptionist.calling")
    parser.add_argument("command", choices=["event-grid-url"])
    parser.parse_args(argv)
    settings = load_settings()
    secret = tokens.webhook_secret(settings.access_key)
    print(f"{settings.public_base_url.rstrip('/')}/api/events/incoming?token={secret}")


if __name__ == "__main__":  # pragma: no cover
    main()
