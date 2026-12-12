"""The front desk's parts that need no database: cards, the page feed and ring bookkeeping.
The handoff end to end is in tests/integration/test_front_desk.py."""

from collections import OrderedDict
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from starlette.websockets import WebSocketDisconnect

from fakes.fake_acs import FakeCallControl, FakeIdentities
from fakes.fake_clock import FakeClock
from receptionist import front_desk
from receptionist.acs import AcsTokenVerifier, CallbackEvent
from receptionist.call import HandoffSummary
from receptionist.calling import ActiveCall, CallContext, Calling, CallingHooks
from receptionist.config import HANDOFF_RING_GRACE_SECONDS, Settings
from receptionist.db import HandoffStatus
from receptionist.front_desk import (
    HANDOFF_CONTEXT,
    FrontDesk,
    PageFeed,
    Ring,
    _remember,
    _until_closed,
    _when,
    front_desk_events,
    render_card,
)

AT = datetime(2027, 1, 4, 19, 5, tzinfo=UTC)  # 2:05 PM at the clinic


def test_a_card_with_only_the_reason_says_who_is_unknown() -> None:
    summary = HandoffSummary(reason="emergency", urgency="urgent")

    assert render_card(3, AT, summary) == (
        '<li class="card urgent"><h3>Unknown caller</h3>'
        '<p class="meta">Emergency · Urgent</p>'
        "<dl><dt>Call</dt><dd>#3, Mon, Jan 4, 2:05 PM</dd></dl></li>"
    )


def test_times_are_the_clinics_and_without_a_leading_zero() -> None:
    assert _when(datetime(2027, 7, 1, 13, 30, tzinfo=UTC)) == "Thu, Jul 1, 9:30 AM"


def test_the_rings_remembered_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(front_desk, "REMEMBERED_RINGS", 2)
    given_up: OrderedDict[int, str] = OrderedDict()

    for call_id in (1, 2, 3):
        _remember(given_up, call_id, f"connection-{call_id}")

    assert list(given_up) == [2, 3]


def test_a_ring_is_decided_once() -> None:
    ring = Ring(1, HandoffSummary(reason="cannot_help", urgency="routine"), AT)

    assert ring.decide(True)
    assert not ring.decide(False)
    assert ring.answered is True


@pytest.mark.anyio
async def test_a_page_that_left_gets_no_more_events() -> None:
    feed = PageFeed()
    async with feed.subscribe() as events:
        feed.publish({"type": "test"})
        assert await events.receive() == {"type": "test"}
    feed.publish({"type": "test"})  # nobody listens: nothing to send to, nothing raised


class GoneSocket:
    async def receive(self) -> dict[str, Any]:
        raise WebSocketDisconnect(1006)


@pytest.mark.anyio
async def test_a_page_whose_socket_breaks_stops_its_feed() -> None:
    with anyio.fail_after(5), anyio.CancelScope() as scope:
        await _until_closed(GoneSocket(), scope)  # type: ignore[arg-type]
        await anyio.sleep_forever()

    assert scope.cancelled_caught


class Marks:
    def __init__(self) -> None:
        self.marked: list[tuple[int, HandoffStatus]] = []

    async def identity(self) -> str:
        return "8:acs:example-resource_desk"

    async def mark(self, call_id: int, summary: HandoffSummary, status: HandoffStatus) -> bool:
        self.marked.append((call_id, status))
        return True


def make_desk(settings: Settings) -> tuple[FrontDesk, Marks, FakeCallControl, FakeClock]:
    """A front desk on a calling service with one answered call (1, connection c-1)."""
    control = FakeCallControl()
    calling = Calling(
        settings=settings,
        hooks=CallingHooks(),
        control=control,
        identities=FakeIdentities(),
        verifier=AcsTokenVerifier(None),
        store=None,  # type: ignore[arg-type]
        tools=None,  # type: ignore[arg-type]
    )
    clock = FakeClock()
    calling.clock = clock
    calling.calls.add(
        ActiveCall(
            call_id=1, channel="phone", caller_id=None, callback_url="", call_connection_id="c-1"
        )
    )
    marks = Marks()
    return FrontDesk(calling, marks), marks, control, clock  # type: ignore[arg-type]


CONTEXT = CallContext(
    call_id=1, channel="phone", call_connection_id="c-1", server_call_id=None, recording="off"
)


def ring_event(kind: str) -> CallbackEvent:
    return CallbackEvent(kind, "c-1", None, {"operationContext": HANDOFF_CONTEXT})


@pytest.mark.anyio
async def test_a_second_handoff_of_a_call_keeps_its_own_ring(settings: Settings) -> None:
    desk, marks, _, clock = make_desk(settings)
    summary = HandoffSummary(reason="asked_for_person", urgency="routine")

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(desk.hand_off, 1, summary)
            await anyio.wait_all_tasks_blocked()
            first = desk.ringing()
            tasks.start_soon(desk.hand_off, 1, summary)
            await anyio.wait_all_tasks_blocked()
            second = desk.ringing()
            await clock.advance(settings.handoff_ring_seconds + HANDOFF_RING_GRACE_SECONDS)

    assert first != second
    assert desk.ringing() == []
    assert marks.marked == [(1, "missed"), (1, "missed")]


@pytest.mark.anyio
async def test_an_answer_the_moment_the_ring_is_given_up_is_taken_off_once(
    settings: Settings,
) -> None:
    """The desk answers just as the app gives up, before the handoff has settled: it is
    taken off once, its ring is not taken back, and nothing is left to take off again."""
    desk, marks, control, _ = make_desk(settings)
    summary = HandoffSummary(reason="asked_for_person", urgency="routine")

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(desk.hand_off, 1, summary)
            await anyio.wait_all_tasks_blocked()
            [ring] = desk.ringing()
            ring.decide(False)  # the backstop gives up
            await desk.on_call_event(CONTEXT, ring_event("AddParticipantSucceeded"))
            await desk.on_call_event(CONTEXT, ring_event("AddParticipantSucceeded"))  # again
        await desk.on_call_event(CONTEXT, ring_event("AddParticipantSucceeded"))  # and later

    assert control.removed == [("c-1", "8:acs:example-resource_desk")]
    assert control.cancelled_rings == []  # the desk took the ring: nothing left ringing
    assert marks.marked == [(1, "missed")]


class LeavingPage:
    """An events socket whose page leaves while an event is sent to it."""

    def __init__(self, desk: FrontDesk) -> None:
        self.app = SimpleNamespace(state=SimpleNamespace(front_desk=desk))
        self.headers: dict[str, str] = {}
        self.accepted = anyio.Event()
        self.sent: list[dict[str, Any]] = []

    async def accept(self) -> None:
        self.accepted.set()

    async def send_json(self, event: dict[str, Any]) -> None:
        self.sent.append(event)
        raise WebSocketDisconnect(1001)

    async def receive(self) -> dict[str, Any]:
        await anyio.sleep_forever()
        raise AssertionError("unreachable")


@pytest.mark.anyio
@pytest.mark.parametrize("while_sending", ["a ringing card", "a later event"])
async def test_a_page_that_leaves_while_it_is_sent_an_event_ends_cleanly(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, while_sending: str
) -> None:
    monkeypatch.setattr(front_desk.call_page, "is_owner", lambda request: True)
    desk, _, _, _ = make_desk(settings)
    summary = HandoffSummary(reason="asked_for_person", urgency="routine")
    if while_sending == "a ringing card":
        desk._rings[1] = Ring(1, summary, AT)
    page = LeavingPage(desk)

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(front_desk_events, page)
            await page.accepted.wait()
            await anyio.wait_all_tasks_blocked()
            desk.pages.publish({"type": "answered", "callId": 1})

    assert len(page.sent) == 1
    desk.pages.publish({"type": "answered", "callId": 1})  # the page is gone from the feed
    assert len(page.sent) == 1
