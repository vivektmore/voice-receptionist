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

When the front desk answers a handoff, the app leaves the call (the caller and the desk
stay on it) instead of hanging up.

The call is recorded from `CallConnected` when `RECORDING_STORAGE_ACCOUNT_URL` is set; a
recording that fails to start leaves the call going, marked as not recorded. What happens on
a handoff, after a call and when a recording is ready is up to `CallingHooks`. A recording
event is acknowledged to Event Grid at once and handed to `on_recording_ready` in the
background, on the service's own task group (cancelled when the app shuts down). The call's
server call id is kept on its row, so a recording that is ready after a restart is still
matched to its call.

Every answered call ends in exactly one hook: `on_call_finished` with the call's record, or,
for a call that never reached the end of a conversation (its media never connected, the
voice service could not be reached, or the bridge failed or was cut off),
`on_call_abandoned`, so no call's row is left open.

Every answered call has a watchdog, so no call is left open with nobody on our side: it is
hung up if its media socket has not opened `BRIDGE_TIMEOUT_SECONDS` after answering, and in
any case `MAX_CALL_SECONDS` after answering; when the app shuts down, a call that has not
bridged is hung up too. The call also ends when Call Automation reports
`CallDisconnected` or `MediaStreamingFailed`, or when the bridge fails.
"""

import argparse
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal, TypeGuard

import anyio
import anyio.abc
from fastapi import APIRouter, Query, Request, WebSocket
from fastapi.responses import JSONResponse, Response
from sqlalchemy import Engine, select, update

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
    greeting_line,
)
from receptionist.clinic import CLINIC_NAME
from receptionist.config import Settings, load_settings
from receptionist.db import Call, CallChannel, OutcomeDetail, session_scope
from receptionist.media_bridge import CallLine, TranscriptFeeds, TranscriptTap, run_call
from receptionist.phone_numbers import to_e164
from receptionist.voice_session import AzureVoiceLiveSession, VoiceSession

logger = logging.getLogger(__name__)

MEDIA_TOKEN_LIFETIME = timedelta(minutes=10)  # from answering to the media socket opening
CALLBACK_TOKEN_LIFETIME = timedelta(hours=1)  # the call and its recording's state events
REMEMBERED_CALLS = 1000  # server call ids kept to match recordings and repeated deliveries
POLICY_VIOLATION = 1008
# ACS opens the media socket as it answers; a call whose socket has not opened by then has
# a caller hearing silence, so it is hung up.
BRIDGE_TIMEOUT_SECONDS = 15.0
# The most hanging up may take when the bridge ends, even while the app shuts down.
HANG_UP_TIMEOUT_SECONDS = 10.0
# The most the hooks told that a call is over may take, even while the app shuts down.
FINISH_TIMEOUT_SECONDS = 10.0

# Whether the call is being recorded: "off" (no storage set), "pending" (until
# `CallConnected`), "started", or "failed" (it was meant to be recorded and is not).
type RecordingStatus = Literal["off", "pending", "started", "failed"]
# The statuses under which the greeting tells the caller the call may be recorded. A pending
# recording counts: it starts as the call connects, and if it then fails, the caller was
# told it might be recorded, which stays true; never the other way round.
ANNOUNCED_RECORDING: frozenset[RecordingStatus] = frozenset({"pending", "started"})


# --- Hooks --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CallContext:
    """Which call a hook is about."""

    call_id: int
    channel: CallChannel
    call_connection_id: str | None
    server_call_id: str | None
    recording: RecordingStatus


@dataclass(frozen=True, slots=True)
class AbandonedCall:
    """An answered call that ended without a record: `reason` says why."""

    context: CallContext
    reason: OutcomeDetail
    ended_at: datetime


type HandoffProvider = Callable[[CallContext], HandoffSink]
type FinishedHook = Callable[[CallRecord, CallContext], Awaitable[None]]
type AbandonedHook = Callable[[AbandonedCall], Awaitable[None]]


def no_front_desk(context: CallContext) -> HandoffSink:
    """Until the front desk page exists, nobody answers a handoff."""

    async def ring(summary: HandoffSummary) -> HandoffOutcome:
        logger.info("Call %s: no front desk to ring", context.call_id)
        return "missed"

    return ring


async def log_finished_call(record: CallRecord, context: CallContext) -> None:
    logger.info(
        "Call %s finished (%s): outcome=%s duration_s=%.1f recording=%s",
        record.call_id,
        record.channel,
        record.outcome,
        record.duration_seconds,
        context.recording,
    )


async def log_abandoned_call(abandoned: AbandonedCall) -> None:
    logger.info(
        "Call %s ended without a record (%s): %s",
        abandoned.context.call_id,
        abandoned.context.channel,
        abandoned.reason,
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
    # Gets the call's record and, in its context, whether the call was recorded. The app's
    # own hook, free to replace; what other parts need to hear goes in `finish_listeners`.
    on_call_finished: FinishedHook = log_finished_call
    # Told of every finished call before `on_call_finished`, each on its own: one that
    # fails stops neither the others nor the app's hook.
    finish_listeners: list[FinishedHook] = field(default_factory=list)
    # An answered call that ended without a record; the app's to replace.
    on_call_abandoned: AbandonedHook = log_abandoned_call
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
    recording: RecordingStatus = "off"
    # `clock.monotonic()` when Call Automation answered; the time cap counts from it. None
    # until then (a media connection that comes first counts from its own start).
    answered_at: float | None = None
    bridged: bool = False
    over: bool = False  # hung up by us, or disconnected on ACS's side
    finished: bool = False  # a finish or abandon hook has been told
    disconnected: anyio.Event = field(default_factory=anyio.Event)
    watchdog: anyio.CancelScope = field(default_factory=anyio.CancelScope)

    def context(self) -> CallContext:
        return CallContext(
            call_id=self.call_id,
            channel=self.channel,
            call_connection_id=self.call_connection_id,
            server_call_id=self.server_call_id,
            recording=self.recording,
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

    def forget_delivery(self, incoming_call_context: str) -> None:
        """Handling it failed: Event Grid's retry is handled afresh."""
        self._contexts.pop(incoming_call_context, None)

    def add(self, call: ActiveCall) -> None:
        self._calls[call.call_id] = call

    def connected(self, call: ActiveCall, server_call_id: str | None) -> None:
        if server_call_id:
            call.server_call_id = server_call_id
            _remember(self._server_calls, server_call_id, call.call_id)

    def get(self, call_id: int) -> ActiveCall | None:
        return self._calls.get(call_id)

    def unbridged(self) -> list[ActiveCall]:
        """Answered calls whose media socket has not opened."""
        return [call for call in self._calls.values() if not call.bridged]

    def remove(self, call: ActiveCall) -> None:
        """The call is over for this process; its watchdog stops."""
        self._calls.pop(call.call_id, None)
        call.watchdog.cancel()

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
    """Whether to answer `call`; numbers are compared in E.164. While automation is paused
    (the kill switch), a call that would be answered is rejected instead."""
    admission = _route(call, settings, agent_id)
    if admission.action == "answer" and settings.automation_paused:
        return Admission("reject", None, "automation is paused")
    return admission


def _route(call: IncomingCall, settings: Settings, agent_id: str | None) -> Admission:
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

    async def start(
        self, channel: CallChannel, started_at: datetime, correlation_id: str | None = None
    ) -> int:
        def insert() -> int:
            with session_scope(self._engine) as session:
                row = Call(channel=channel, started_at=started_at, correlation_id=correlation_id)
                session.add(row)
                session.flush()
                return row.id

        return await anyio.to_thread.run_sync(insert)

    async def connected(self, call_id: int, server_call_id: str) -> None:
        """Keep the call's server call id, which its recording events name."""

        def write() -> None:
            with session_scope(self._engine) as session:
                session.execute(
                    update(Call).where(Call.id == call_id).values(server_call_id=server_call_id)
                )

        await anyio.to_thread.run_sync(write)

    async def call_of(self, server_call_id: str) -> int | None:
        """Our call with this server call id, if any (the latest, should there be more)."""

        def read() -> int | None:
            with session_scope(self._engine) as session:
                return session.scalar(
                    select(Call.id)
                    .where(Call.server_call_id == server_call_id)
                    .order_by(Call.id.desc())
                    .limit(1)
                )

        return await anyio.to_thread.run_sync(read)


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
    _tasks: anyio.abc.TaskGroup | None = None

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """While the app serves: calls are answered only inside this, which runs their
        watchdogs."""
        async with anyio.create_task_group() as tasks:
            self._tasks = tasks
            try:
                yield
            finally:
                self._tasks = None
                tasks.cancel_scope.cancel()
                # A call answered but never bridged has no bridge to hang it up.
                with anyio.CancelScope(shield=True), anyio.move_on_after(HANG_UP_TIMEOUT_SECONDS):
                    for active in self.calls.unbridged():
                        await self._end(active)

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
        """The identity the call page dials: the one in the settings, or one made once per
        process."""
        if self.settings.acs_agent_identity is not None:
            return self.settings.acs_agent_identity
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
        handled = False
        try:
            await self._admit(call)
            handled = True
        finally:
            if not handled:
                self.calls.forget_delivery(call.incoming_call_context)

    async def _admit(self, call: IncomingCall) -> None:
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
        tasks = self._tasks
        if tasks is None:
            raise RuntimeError("The calling service is not running.")
        call_id = await self.store.start(channel, self.clock.now(), call.correlation_id)
        active = ActiveCall(
            call_id=call_id,
            channel=channel,
            caller_id=call.caller.raw_id if channel == "browser" else None,
            callback_url=self.callback_url(call_id),
            recording="off" if self.settings.recording_storage_account_url is None else "pending",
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
            await self._abandon(active, "never_connected")
            return
        answered_at = active.answered_at = self.clock.monotonic()
        active.call_connection_id = answered.call_connection_id
        await self._connected(active, answered.server_call_id or call.server_call_id)
        tasks.start_soon(self._watch, active, answered_at)
        logger.info("Call %s answered (%s)", call_id, channel)

    async def _watch(self, active: ActiveCall, answered_at: float) -> None:
        """Hang up a call whose media never connects, and every call at its time cap
        counted from answering. Stopped when the call is removed."""
        cap = self.settings.max_call_seconds
        with active.watchdog:
            await self.clock.sleep(min(BRIDGE_TIMEOUT_SECONDS, cap))
            if not active.bridged:
                logger.warning(
                    "Call %s: no media connection %.0f s after answering; hanging up",
                    active.call_id,
                    min(BRIDGE_TIMEOUT_SECONDS, cap),
                )
                await self._end(active)
                return
            await self.clock.sleep(cap - (self.clock.monotonic() - answered_at))
            logger.warning("Call %s: %s s since answering; hanging up", active.call_id, cap)
            await self._end(active)

    async def _end(self, active: ActiveCall) -> None:
        """Hang up for everyone; a bridged call's bridge then winds down and removes it."""
        await self._hang_up(active)
        active.disconnected.set()
        if not active.bridged:
            self.calls.remove(active)
            await self._abandon(active, "never_connected")

    async def recording_ready(self, subject: str, data: dict[str, Any]) -> None:
        """Hand the recording to its hook in the background: Event Grid is answered at once,
        however long copying the file takes."""
        recording = parse_recording_ready(subject, data, self.calls.server_call_ids)
        tasks = self._tasks
        if tasks is None:
            raise RuntimeError("The calling service is not running.")
        tasks.start_soon(self._recording_ready, recording)

    async def _recording_ready(self, recording: RecordingReady) -> None:
        try:
            if recording.call_id is None:
                # Answered before a restart, or by nobody here: the row says whose it is.
                call_id = await self.store.call_of(recording.server_call_id)
                recording = replace(recording, call_id=call_id)
            await self.hooks.on_recording_ready(recording)
        except Exception as exc:
            logger.error(
                "Recording %s: handling it failed: %s",
                recording.recording_id,
                type(exc).__name__,
            )

    # --- Call Automation callbacks ---

    async def callback(self, call_id: int, event: CallbackEvent) -> None:
        active = self.calls.get(call_id)
        if active is None:
            logger.debug("Call %s: %s after the call ended", call_id, event.type)
            return
        if event.type == "CallConnected":
            await self._connected(active, event.server_call_id)
            await self._start_recording(active)
        elif event.type == "CallDisconnected":
            active.over = True  # nothing left to hang up
            await self._end(active)
        elif event.type == "MediaStreamingFailed":
            logger.error("Call %s: media streaming failed; hanging up", active.call_id)
            await self._end(active)
        await self.hooks.on_call_event(active.context(), event)

    async def _connected(self, active: ActiveCall, server_call_id: str | None) -> None:
        """Note the call's server call id, here and on its row; a failure to keep it only
        loses the recording's match after a restart, so the call goes on."""
        if not server_call_id or server_call_id == active.server_call_id:
            return
        self.calls.connected(active, server_call_id)
        try:
            await self.store.connected(active.call_id, server_call_id)
        except Exception as exc:
            logger.warning(
                "Call %s: keeping its server call id failed: %s",
                active.call_id,
                type(exc).__name__,
            )

    async def _start_recording(self, active: ActiveCall) -> None:
        if self.settings.recording_storage_account_url is None:
            logger.info("Call %s: recording is off", active.call_id)
            active.recording = "off"
            return
        if active.server_call_id is None:
            logger.error("Call %s: not recorded: no server call id", active.call_id)
            active.recording = "failed"
            return
        try:
            recording_id = await self.control.start_recording(
                active.server_call_id, callback_url=active.callback_url
            )
        except Exception as exc:
            # The call goes on unrecorded; `recording` tells the hooks so.
            logger.error("Call %s: recording did not start: %s", active.call_id, type(exc).__name__)
            active.recording = "failed"
            return
        active.recording = "started"
        logger.info("Call %s: recording %s started", active.call_id, recording_id)

    # --- The media socket ---

    async def bridge(self, websocket: WebSocket, active: ActiveCall) -> None:
        """Run the call over its media socket. However it ends (the conversation's end, a
        failure, or the app shutting down and cancelling it), the caller is hung up on (or
        left with the front desk), and the call ends in `_finished` or `_abandon`."""
        line = CallLine(websocket, self.clock, active.disconnected)
        caller_id = active.caller_id
        tapped: TranscriptTap | None = None
        record: CallRecord | None = None
        reason: OutcomeDetail = "failed"
        try:
            try:
                session = await self.hooks.voice_session_factory(self.settings)
            except Exception as exc:
                logger.error(
                    "Call %s: the voice service is unavailable: %s",
                    active.call_id,
                    type(exc).__name__,
                )
                reason = "voice_unavailable"
                return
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
                answered_at=active.answered_at,
                greeting=greeting_line(
                    CLINIC_NAME, recorded=active.recording in ANNOUNCED_RECORDING
                ),
            )
            record = await run_call(line, orchestrator, self.hooks.on_handoff(active.context()))
            if not line.caller_left and record.outcome != "handed_off":
                await line.wait_for_playback()
        except Exception as exc:
            logger.error("Call %s: the call failed: %s", active.call_id, type(exc).__name__)
        finally:
            # Also when the bridge is cancelled (the app shutting down): a caller left on a
            # line nobody serves is hung up, and the call's row is closed.
            if caller_id:
                self.feeds.end(caller_id)
            self.calls.remove(active)
            with anyio.CancelScope(shield=True):
                with anyio.move_on_after(HANG_UP_TIMEOUT_SECONDS):
                    if tapped is not None and record is None:
                        await _close_quietly(tapped)  # the orchestrator closes it when it runs
                    if line.caller_left:
                        pass
                    elif record is not None and record.outcome == "handed_off":
                        await self._leave(active)  # the caller and the front desk talk on
                    else:
                        await self._hang_up(active)
                    await line.close()
                if record is None:
                    await self._abandon(active, reason)
                else:
                    await self._finished(active, record)

    async def _finished(self, active: ActiveCall, record: CallRecord) -> None:
        """Tell every finish listener, then the app's own hook, that the call is over; at
        most `FINISH_TIMEOUT_SECONDS`, shielded, because the app may be shutting down."""
        active.finished = True
        context = active.context()
        with anyio.move_on_after(FINISH_TIMEOUT_SECONDS, shield=True) as scope:
            for hook in (*self.hooks.finish_listeners, self.hooks.on_call_finished):
                try:
                    await hook(record, context)
                except Exception as exc:
                    logger.error(
                        "Call %s: finishing the call failed: %s",
                        context.call_id,
                        type(exc).__name__,
                    )
        if scope.cancelled_caught:
            logger.error("Call %s: finishing the call took too long; gave up", context.call_id)

    async def _abandon(self, active: ActiveCall, reason: OutcomeDetail) -> None:
        """Tell the app, once, that an answered call ended without a record. Shielded: it
        runs as the call is removed, which stops the call's watchdog, and as the app shuts
        down."""
        if active.finished:
            return
        active.finished = True
        abandoned = AbandonedCall(active.context(), reason, self.clock.now())
        with anyio.move_on_after(FINISH_TIMEOUT_SECONDS, shield=True) as scope:
            try:
                await self.hooks.on_call_abandoned(abandoned)
            except Exception as exc:
                logger.error(
                    "Call %s: finishing the call failed: %s", active.call_id, type(exc).__name__
                )
        if scope.cancelled_caught:
            logger.error("Call %s: finishing the call took too long; gave up", active.call_id)

    async def _hang_up(self, active: ActiveCall) -> None:
        """Hang up for everyone, once; not a call that was never answered or is over."""
        if active.call_connection_id is None or active.over:
            return
        active.over = True
        # Shielded: once `over` is set this is the call's only hang-up, so a racing
        # cancellation (the call being removed, its watchdog stopping) must not stop it.
        with anyio.move_on_after(HANG_UP_TIMEOUT_SECONDS, shield=True) as scope:
            try:
                await self.control.hang_up(active.call_connection_id)
            except Exception as exc:
                logger.warning("Call %s: hanging up failed: %s", active.call_id, type(exc).__name__)
        if scope.cancelled_caught:
            logger.warning("Call %s: hanging up took too long; gave up", active.call_id)

    async def _leave(self, active: ActiveCall) -> None:
        """Take the app off a call the front desk has answered; the others stay on it, and
        the call's media stream ends with the app's leg."""
        if active.call_connection_id is None or active.over:
            return
        active.over = True
        with anyio.move_on_after(HANG_UP_TIMEOUT_SECONDS, shield=True) as scope:
            try:
                await self.control.leave(active.call_connection_id)
            except Exception as exc:
                logger.warning(
                    "Call %s: leaving the call failed: %s", active.call_id, type(exc).__name__
                )
        if scope.cancelled_caught:
            logger.warning("Call %s: leaving the call took too long; gave up", active.call_id)

    async def claim_media(
        self, call_id: int, token: str, authorization: str | None
    ) -> ActiveCall | None:
        """The call a media socket may bridge, marked bridged; None to refuse the socket.
        The cheap checks come first, because the signature may need a key fetch; and they
        are made again after it, because the call may have ended or been claimed meanwhile."""
        active = self.calls.get(call_id)
        if not self.accepts("media", call_id, token) or not _claimable(active):
            return None
        if not await self.verifier.verify(authorization):
            return None
        if self.calls.get(call_id) is not active or not _claimable(active):
            return None
        active.bridged = True
        return active


def _claimable(active: ActiveCall | None) -> TypeGuard[ActiveCall]:
    return active is not None and not active.bridged and not active.over


async def _close_quietly(session: VoiceSession) -> None:
    try:
        await session.close()
    except Exception as exc:
        logger.debug("Closing the voice session failed: %s", type(exc).__name__)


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
                code = data.get("validationCode")
                if not isinstance(code, str) or not code:
                    return JSONResponse({"error": "no validation code"}, status_code=400)
                logger.info("Event Grid subscription validated")
                return JSONResponse({"validationResponse": code})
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
    # The call's own token first: it costs nothing, while the signature may need a key fetch.
    if not (
        calling.accepts("callback", call, token)
        and await calling.verifier.verify(request.headers.get("authorization"))
    ):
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
    active = await calling.claim_media(call_id, token, websocket.headers.get("authorization"))
    if active is None:
        logger.warning("Refused a media connection for call %s", call_id)
        await websocket.close(code=POLICY_VIOLATION)
        return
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
