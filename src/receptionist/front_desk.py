"""The front desk: a second page where the owner, playing the clinic's receptionist, takes
the calls the agent hands over.

The page (`GET /front-desk`) signs in to ACS as the front desk's own identity, which the app
makes on first need and keeps in the `acs_identities` table under the label `front-desk`
(ACS names identities itself; the label is the app's). `POST /api/front-desk/token` gives
the page a VoIP token for it. Summary cards reach the page over
`WS /api/front-desk/events`, and the handoffs nobody answered are listed when it loads.

`FrontDesk.hand_off(call_id, summary)` is the call's handoff: it shows the card and rings the
front desk into the call with Call Automation's Add Participant, for `HANDOFF_RING_SECONDS`.
That is Call Automation's own invitation timeout, and its word decides the ring: an answer in
the ring's last moment counts even if its callback comes a little later. The app's clock is
only a backstop for a callback that never comes: it gives up `HANDOFF_RING_GRACE_SECONDS`
after the ring time and cancels the invitation. When the desk answers, the call has three
parties; the agent's voice session closes and the app leaves the call, so the caller and the
desk talk on their own and the app's media stream ends with it. When nobody answers, the ring
fails or the caller hangs up first, the handoff is stored as missed with its summary, and
the agent takes a message. A desk that answers just after the ring was given up is taken
off the call again (once), because the agent is already taking a message.

The page and every route here need the owner's session cookie (see `call_page`). Logs carry
call ids, reasons and urgency, never what is on a card.
"""

import functools
import html
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import Engine, select, update
from sqlalchemy.dialects.postgresql import insert
from starlette.websockets import WebSocketDisconnect

from receptionist import call_page
from receptionist.acs import CallbackEvent, CallerCredentials
from receptionist.call import CallRecord, HandoffOutcome, HandoffSink, HandoffSummary
from receptionist.calling import CallContext, Calling, log_call_event
from receptionist.clinic import CLINIC_TZ
from receptionist.config import HANDOFF_RING_GRACE_SECONDS, Settings
from receptionist.db import AcsIdentity, Call, HandoffStatus, session_scope

logger = logging.getLogger(__name__)

FRONT_DESK = "front-desk"  # the app's label for the front desk's ACS identity
# Sent with every ring and cancel, so their outcomes can be told from other operations.
HANDOFF_CONTEXT = "front-desk-handoff"
MAX_INVITATION_SECONDS = 180  # the longest Call Automation rings an invitation
# The most taking a ring back and storing its outcome may take, even when the call ends.
SETTLE_TIMEOUT_SECONDS = 5.0
MISSED_SHOWN = 50
PAGE_EVENT_BUFFER = 32
REMEMBERED_RINGS = 1000
POLICY_VIOLATION = 1008

REASONS = {
    "emergency": "Emergency",
    "asked_for_person": "Asked for a person",
    "cannot_help": "The agent could not help",
    "repeated_failure": "A tool kept failing",
    "service_error": "The voice service failed",
    "time_limit": "The call reached its time limit",
}

# --- Storage ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MissedHandoff:
    call_id: int
    started_at: datetime
    summary: HandoffSummary


class FrontDeskStore:
    """The front desk's identity and each call's handoff outcome."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    async def identity(self) -> str | None:
        def read() -> str | None:
            with session_scope(self._engine) as session:
                row = session.get(AcsIdentity, FRONT_DESK)
                return None if row is None else row.raw_id

        return await anyio.to_thread.run_sync(read)

    async def keep_identity(self, raw_id: str) -> str:
        """Store the identity made for the front desk; if another one was stored first, that
        one stays and is returned."""

        def write() -> str:
            with session_scope(self._engine) as session:
                session.execute(
                    insert(AcsIdentity)
                    .values(label=FRONT_DESK, raw_id=raw_id)
                    .on_conflict_do_nothing(index_elements=["label"])
                )
                return session.execute(
                    select(AcsIdentity.raw_id).where(AcsIdentity.label == FRONT_DESK)
                ).scalar_one()

        return await anyio.to_thread.run_sync(write)

    async def mark(self, call_id: int, summary: HandoffSummary, status: HandoffStatus) -> bool:
        """Store the handoff's outcome with its summary; the first outcome stored stays.
        True if this one was stored."""

        def write() -> bool:
            with session_scope(self._engine) as session:
                result = session.execute(
                    update(Call)
                    .where(Call.id == call_id, Call.handoff_status.is_(None))
                    .values(handoff_summary=summary.model_dump(mode="json"), handoff_status=status)
                )
                return bool(getattr(result, "rowcount", 0))

        return await anyio.to_thread.run_sync(write)

    async def missed(self, limit: int = MISSED_SHOWN) -> list[MissedHandoff]:
        """The latest handoffs nobody answered, newest first."""

        def read() -> list[MissedHandoff]:
            with session_scope(self._engine) as session:
                rows = session.execute(
                    select(Call.id, Call.started_at, Call.handoff_summary)
                    .where(Call.handoff_status == "missed")
                    .order_by(Call.started_at.desc(), Call.id.desc())
                    .limit(limit)
                ).all()
            return [
                MissedHandoff(row.id, row.started_at, HandoffSummary.model_validate(summary))
                for row in rows
                if (summary := row.handoff_summary) is not None
            ]

        return await anyio.to_thread.run_sync(read)


# --- Cards for the page -------------------------------------------------------------------


def card(call_id: int, at: datetime, summary: HandoffSummary) -> dict[str, Any]:
    return {"callId": call_id, "at": at.isoformat(), "summary": summary.model_dump(mode="json")}


class PageFeed:
    """Events for every open front desk page. A page that does not keep up loses events
    rather than holding up a call."""

    def __init__(self) -> None:
        self._pages: set[MemoryObjectSendStream[dict[str, Any]]] = set()

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[MemoryObjectReceiveStream[dict[str, Any]]]:
        send, receive = anyio.create_memory_object_stream[dict[str, Any]](PAGE_EVENT_BUFFER)
        self._pages.add(send)
        try:
            with receive:
                yield receive
        finally:
            self._pages.discard(send)
            send.close()

    def publish(self, event: dict[str, Any]) -> None:
        for page in list(self._pages):
            try:
                page.send_nowait(event)
            except (anyio.WouldBlock, anyio.BrokenResourceError, anyio.ClosedResourceError):
                logger.debug("A front desk event was dropped: the page is not keeping up")


# --- The handoff --------------------------------------------------------------------------


@dataclass(eq=False)
class Ring:
    """One handoff while it rings. `answered` is decided once."""

    call_id: int
    summary: HandoffSummary
    started_at: datetime
    connection_id: str | None = None
    invitation_id: str | None = None
    invitation_open: bool = False  # Call Automation may still be ringing the desk
    answered: bool | None = None
    taken_off: bool = False  # the desk answered too late and was taken off the call
    decided: anyio.Event = field(default_factory=anyio.Event)

    def decide(self, answered: bool) -> bool:
        """Settle the ring, unless it is settled already; True if this settled it."""
        if self.decided.is_set():
            return False
        self.answered = answered
        self.decided.set()
        return True


class FrontDesk:
    """Rings the front desk for each handoff and keeps its page up to date."""

    def __init__(self, calling: Calling, store: FrontDeskStore) -> None:
        self._calling = calling
        self.store = store
        self.pages = PageFeed()
        self._rings: dict[int, Ring] = {}
        # Rings given up while Call Automation may still ring, by call id.
        self._given_up: OrderedDict[int, Ring] = OrderedDict()
        self._identity: str | None = None
        self._identity_lock: anyio.Lock | None = None

    async def identity(self) -> str:
        """The front desk's ACS identity, made and stored on first need."""
        if self._identity_lock is None:
            self._identity_lock = anyio.Lock()
        async with self._identity_lock:
            if self._identity is None:
                stored = await self.store.identity()
                if stored is None:
                    made = await self._calling.identities.create_identity()
                    stored = await self.store.keep_identity(made)
                    logger.info("Made the front desk's ACS identity")
                self._identity = stored
            return self._identity

    async def token(self) -> CallerCredentials:
        return await self._calling.identities.token_for(await self.identity())

    @property
    def settings(self) -> Settings:
        return self._calling.settings

    def ringing(self) -> list[Ring]:
        return list(self._rings.values())

    # --- Hooks for the calling service ---

    def provider(self, context: CallContext) -> HandoffSink:
        """The handoff of one call (`CallingHooks.on_handoff`)."""

        async def ring(summary: HandoffSummary) -> HandoffOutcome:
            return await self.hand_off(context.call_id, summary)

        return ring

    async def hand_off(self, call_id: int, summary: HandoffSummary) -> HandoffOutcome:
        """Show the card and ring the front desk; "answered" once the desk is on the call,
        "missed" if nobody answers within the ring time or the ring fails. Cancelled when
        the caller hangs up, the handoff is stored as missed."""
        ring = Ring(call_id, summary, self._calling.clock.now())
        seconds = self._calling.settings.handoff_ring_seconds
        self._rings[call_id] = ring
        self.pages.publish(
            {"type": "ringing", "ringSeconds": seconds, **card(call_id, ring.started_at, summary)}
        )
        logger.info(
            "Call %s: ringing the front desk (reason=%s urgency=%s)",
            call_id,
            summary.reason,
            summary.urgency,
        )
        try:
            await self._ring(ring, seconds)
        finally:
            if self._rings.get(call_id) is ring:
                del self._rings[call_id]
            with anyio.move_on_after(SETTLE_TIMEOUT_SECONDS, shield=True):
                await self._settle(ring)
        return "answered" if ring.answered else "missed"

    async def _ring(self, ring: Ring, seconds: int) -> None:
        active = self._calling.calls.get(ring.call_id)
        connection = None if active is None else active.call_connection_id
        if connection is None:
            logger.warning("Call %s: no call to ring the front desk into", ring.call_id)
            return
        ring.connection_id = connection
        try:
            desk = await self.identity()
            ring.invitation_id = await self._calling.control.add_participant(
                connection,
                desk,
                invitation_timeout=min(seconds, MAX_INVITATION_SECONDS),
                operation_context=HANDOFF_CONTEXT,
            )
        except Exception as exc:
            logger.error(
                "Call %s: ringing the front desk failed: %s", ring.call_id, type(exc).__name__
            )
            return
        ring.invitation_open = True
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(self._give_up_after, ring, seconds + HANDOFF_RING_GRACE_SECONDS)
            await ring.decided.wait()
            tasks.cancel_scope.cancel()

    async def _give_up_after(self, ring: Ring, seconds: int) -> None:
        """The backstop: Call Automation reports how the ring went, unless its word is lost."""
        await self._calling.clock.sleep(seconds)
        if ring.decide(False):
            logger.warning(
                "Call %s: no word on the front desk's ring after %s s; giving up",
                ring.call_id,
                seconds,
            )

    async def _settle(self, ring: Ring) -> None:
        """Take back a ring still going, and store and show how the handoff went."""
        ring.decide(False)  # no answer by now is no answer
        if ring.answered:
            logger.info("Call %s: the front desk answered", ring.call_id)
            await self._store(ring.call_id, ring.summary, "answered")
            self.pages.publish({"type": "answered", "callId": ring.call_id})
            return
        if ring.invitation_open and ring.connection_id and ring.invitation_id:
            _remember(self._given_up, ring.call_id, ring)
            try:
                await self._calling.control.cancel_add_participant(
                    ring.connection_id, ring.invitation_id, operation_context=HANDOFF_CONTEXT
                )
            except Exception as exc:
                logger.warning(
                    "Call %s: stopping the front desk's ring failed: %s",
                    ring.call_id,
                    type(exc).__name__,
                )
        await self._missed(ring.call_id, ring.summary)

    async def _store(self, call_id: int, summary: HandoffSummary, status: HandoffStatus) -> bool:
        try:
            return await self.store.mark(call_id, summary, status)
        except Exception as exc:
            logger.error(
                "Call %s: storing the handoff (%s) failed: %s", call_id, status, type(exc).__name__
            )
            return False

    async def _missed(self, call_id: int, summary: HandoffSummary) -> None:
        if await self._store(call_id, summary, "missed"):
            logger.warning("Call %s: a missed handoff waits at the front desk", call_id)
            self.pages.publish(
                {"type": "missed", **card(call_id, self._calling.clock.now(), summary)}
            )

    async def on_call_event(self, context: CallContext, event: CallbackEvent) -> None:
        """Call Automation's word on a ring (`CallingHooks.on_call_event`)."""
        await log_call_event(context, event)
        if event.data.get("operationContext") != HANDOFF_CONTEXT:
            return
        call_id = context.call_id
        # The ring still going, or one given up while Call Automation may still ring.
        ring = self._rings.get(call_id) or self._given_up.get(call_id)
        if ring is None:
            return
        match event.type:
            case "AddParticipantSucceeded":
                ring.invitation_open = False  # the desk took it: nothing is left ringing
                if ring.decide(True) or ring.answered:
                    return
                await self._take_off_late_answer(
                    ring, event.call_connection_id or ring.connection_id
                )
            case "AddParticipantFailed" | "CancelAddParticipantSucceeded":
                ring.invitation_open = False
                ring.decide(False)
                self._given_up.pop(call_id, None)
            case "CancelAddParticipantFailed":
                # Kept: the desk may have answered as the ring was taken back.
                logger.info("Call %s: the front desk's ring could not be taken back", call_id)
            case _:
                pass

    async def _take_off_late_answer(self, ring: Ring, connection: str | None) -> None:
        """The desk answered after the ring was given up, while the agent takes a message:
        it is taken off once, however often Call Automation says so."""
        if self._given_up.get(ring.call_id) is ring:
            del self._given_up[ring.call_id]
        if ring.taken_off or connection is None:
            return
        ring.taken_off = True
        logger.warning("Call %s: the front desk answered too late; taking it off", ring.call_id)
        try:
            await self._calling.control.remove_participant(
                connection, await self.identity(), operation_context=HANDOFF_CONTEXT
            )
        except Exception as exc:
            logger.warning(
                "Call %s: taking the front desk off failed: %s", ring.call_id, type(exc).__name__
            )

    async def call_finished(self, record: CallRecord, context: CallContext) -> None:
        """A finish listener (`CallingHooks.finish_listeners`): a handoff that never reached
        the desk (the caller hung up before or while it rang, or the call hit its hard stop)
        is stored as missed, from the call's record."""
        if record.handoff is not None and record.outcome != "handed_off":
            await self._missed(record.call_id, record.handoff)


def _remember[T](items: OrderedDict[int, T], key: int, value: T) -> None:
    items[key] = value
    while len(items) > REMEMBERED_RINGS:
        items.popitem(last=False)


# --- The page -----------------------------------------------------------------------------

router = APIRouter()


def _front_desk(request: Request | WebSocket) -> FrontDesk:
    desk: FrontDesk = request.app.state.front_desk
    return desk


def _when(at: datetime) -> str:
    local = at.astimezone(CLINIC_TZ)
    return f"{local:%a, %b} {local.day}, {int(local.strftime('%I'))}:{local:%M %p}"


def render_card(call_id: int, at: datetime, summary: HandoffSummary) -> str:
    """A missed handoff's card, as the page script draws one; every value escaped."""
    caller = summary.caller_name or "Unknown caller"
    facts = [("Call", f"#{call_id}, {_when(at)}")]
    if summary.patient_id is not None:
        facts.append(("Patient", f"#{summary.patient_id}"))
    if summary.caller_need:
        facts.append(("Needs", summary.caller_need))
    if summary.pending_appointment:
        facts.append(("Appointment in progress", summary.pending_appointment))
    rows = "".join(
        f"<dt>{html.escape(term)}</dt><dd>{html.escape(value)}</dd>" for term, value in facts
    )
    if summary.what_was_tried:
        tried = "".join(f"<li>{html.escape(step)}</li>" for step in summary.what_was_tried)
        rows += f"<dt>The agent tried</dt><dd><ul>{tried}</ul></dd>"
    urgency = "Urgent" if summary.urgency == "urgent" else "Routine"
    return (
        f'<li class="card {html.escape(summary.urgency)}">'
        f"<h3>{html.escape(caller)}</h3>"
        f'<p class="meta">{html.escape(REASONS.get(summary.reason, summary.reason))} · '
        f"{urgency}</p>"
        f"<dl>{rows}</dl></li>"
    )


MISSED_PLACEHOLDER = "<!-- missed handoffs -->"
NO_MISSED = '<li class="empty">No missed handoffs.</li>'


@router.get("/front-desk", include_in_schema=False)
async def front_desk_page(request: Request, key: str | None = None) -> Response:
    if key is not None:
        return call_page.enter_with_key(request, key, "/front-desk")
    if not call_page.is_owner(request):
        return call_page.unauthorized()
    missed = await _front_desk(request).store.missed()
    cards = "".join(render_card(m.call_id, m.started_at, m.summary) for m in missed)
    page = call_page.asset("front-desk.html").replace(MISSED_PLACEHOLDER, cards or NO_MISSED)
    return HTMLResponse(
        page,
        headers={
            **call_page.PAGE_HEADERS,
            "Content-Security-Policy": call_page.content_security_policy(
                "front-desk.html", own_socket=_socket_origin(request)
            ),
        },
    )


@router.get("/front-desk.js", include_in_schema=False)
async def front_desk_script(request: Request) -> Response:
    if not call_page.is_owner(request):
        return call_page.unauthorized()
    return Response(
        call_page.asset("front-desk.js"),
        media_type="text/javascript",
        headers=call_page.PAGE_HEADERS,
    )


@router.post("/api/front-desk/token", include_in_schema=False)
async def front_desk_token(request: Request) -> Response:
    """A VoIP token for the front desk's identity, so the page can take handed-off calls."""
    if not call_page.is_owner(request):
        return call_page.unauthorized()
    credentials = await _front_desk(request).token()
    return JSONResponse(
        {
            "token": credentials.token,
            "userId": credentials.user_id,
            "expiresOn": credentials.expires_on.isoformat().replace("+00:00", "Z"),
        },
        headers=call_page.PAGE_HEADERS,
    )


@functools.cache
def _origin_of(base_url: str) -> str:
    parts = urlsplit(base_url)
    return f"{parts.scheme}://{parts.netloc}"


def _socket_origin(request: Request) -> str:
    """The events socket's own address, for the page's connect-src."""
    base = _origin_of(_front_desk(request).settings.public_base_url)
    scheme, _, host = base.partition("://")
    return f"{'wss' if scheme == 'https' else 'ws'}://{host}"


def _same_site(websocket: WebSocket) -> bool:
    """A browser names the page that opened the socket; it must be this app's."""
    origin = websocket.headers.get("origin")
    if origin is None:
        return True
    host = websocket.headers.get("host", "")
    public = _origin_of(_front_desk(websocket).settings.public_base_url)
    return origin == public or urlsplit(origin).netloc == host


@router.websocket("/api/front-desk/events")
async def front_desk_events(websocket: WebSocket) -> None:
    """Cards for the page: `ringing` while a handoff rings, then `answered` or `missed`."""
    if not (call_page.is_owner(websocket) and _same_site(websocket)):
        logger.warning("Refused a front desk events connection")
        await websocket.close(code=POLICY_VIOLATION)
        return
    desk = _front_desk(websocket)
    async with desk.pages.subscribe() as events:
        await websocket.accept()
        seconds = desk.settings.handoff_ring_seconds
        for ring in desk.ringing():
            opened_mid_ring = {
                "type": "ringing",
                "ringSeconds": seconds,
                **card(ring.call_id, ring.started_at, ring.summary),
            }
            if not await _send(websocket, opened_mid_ring):
                return
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(_until_closed, websocket, tasks.cancel_scope)
            async for event in events:
                if not await _send(websocket, event):
                    break
            tasks.cancel_scope.cancel()


async def _send(websocket: WebSocket, event: dict[str, Any]) -> bool:
    """Send an event to the page; False if the page has left."""
    try:
        await websocket.send_json(event)
    except (WebSocketDisconnect, RuntimeError, OSError):
        logger.debug("A front desk page left while an event was sent to it")
        return False
    return True


async def _until_closed(websocket: WebSocket, scope: anyio.CancelScope) -> None:
    try:
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass
    except (WebSocketDisconnect, RuntimeError):
        pass
    scope.cancel()
