"""The front desk's parts that need no database: cards, the page feed and ring bookkeeping.
The handoff end to end is in tests/integration/test_front_desk.py."""

from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any

import anyio
import pytest
from starlette.websockets import WebSocketDisconnect

from fakes.fake_acs import FakeCallControl, FakeIdentities
from fakes.fake_clock import FakeClock
from receptionist import front_desk
from receptionist.acs import AcsTokenVerifier
from receptionist.call import HandoffSummary
from receptionist.calling import ActiveCall, Calling, CallingHooks
from receptionist.config import Settings
from receptionist.db import HandoffStatus
from receptionist.front_desk import (
    FrontDesk,
    PageFeed,
    Ring,
    _remember,
    _until_closed,
    _when,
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


@pytest.mark.anyio
async def test_a_second_handoff_of_a_call_keeps_its_own_ring(settings: Settings) -> None:
    calling = Calling(
        settings=settings,
        hooks=CallingHooks(),
        control=FakeCallControl(),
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
    desk = FrontDesk(calling, marks)  # type: ignore[arg-type]
    summary = HandoffSummary(reason="asked_for_person", urgency="routine")

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(desk.hand_off, 1, summary)
            await anyio.wait_all_tasks_blocked()
            first = desk.ringing()
            tasks.start_soon(desk.hand_off, 1, summary)
            await anyio.wait_all_tasks_blocked()
            second = desk.ringing()
            await clock.advance(settings.handoff_ring_seconds)

    assert first != second
    assert desk.ringing() == []
    assert marks.marked == [(1, "missed"), (1, "missed")]
