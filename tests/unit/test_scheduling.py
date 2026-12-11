from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from receptionist.scheduling import (
    BOOKING_HORIZON,
    CHANGE_NOTICE,
    Interval,
    Provider,
    Slot,
    can_book,
    can_change,
    check_slot,
    free_slots,
)

TZ = ZoneInfo("America/New_York")
DR_ADAMS = Provider(id=1, name="Dr. Adams", role="dentist")
DR_BROOKS = Provider(id=2, name="Dr. Brooks", role="dentist")
HYGIENIST = Provider(id=3, name="Casey Hall", role="hygienist")
STAFF = [HYGIENIST, DR_BROOKS, DR_ADAMS]
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=TZ)  # a Friday morning
MONDAY = date(2026, 12, 14)
FRIDAY = date(2026, 12, 18)


def local(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), TZ)


def starts(slots: list[Slot], provider: Provider) -> list[time]:
    return [
        slot.start.timetz().replace(tzinfo=None)
        for slot in slots
        if slot.provider_id == provider.id
    ]


def grid(first: time, last: time) -> list[time]:
    """Every half hour from `first` to `last` inclusive."""
    day = date(2000, 1, 1)
    current, end = datetime.combine(day, first), datetime.combine(day, last)
    times = []
    while current <= end:
        times.append(current.time())
        current += timedelta(minutes=30)
    return times


def test_slots_respect_opening_hours() -> None:
    slots = free_slots("checkup", MONDAY, [], STAFF, NOW)

    assert starts(slots, DR_BROOKS) == grid(time(8), time(16, 30))
    for slot in slots:
        assert local(MONDAY, 8) <= slot.start
        assert slot.end <= local(MONDAY, 17)
        assert slot.end - slot.start == timedelta(minutes=30)
    assert free_slots("checkup", date(2026, 12, 19), [], STAFF, NOW) == []  # Saturday
    assert free_slots("checkup", date(2026, 12, 20), [], STAFF, NOW) == []  # Sunday


def test_slots_are_ordered_by_time_then_provider() -> None:
    slots = free_slots("checkup", MONDAY, [], STAFF, NOW)

    assert slots == sorted(slots, key=lambda slot: (slot.start, slot.provider_id))
    assert slots[0] == Slot(local(MONDAY, 8), local(MONDAY, 8, 30), 2, "Dr. Brooks")


def test_friday_closes_at_14() -> None:
    checkups = free_slots("checkup", FRIDAY, [], STAFF, NOW)
    cleanings = free_slots("cleaning", FRIDAY, [], STAFF, NOW)

    assert starts(checkups, DR_BROOKS) == grid(time(8), time(13, 30))
    assert starts(cleanings, HYGIENIST) == grid(time(8), time(13))
    assert all(slot.end <= local(FRIDAY, 14) for slot in [*checkups, *cleanings])


def test_cleaning_needs_hygienist_60_min() -> None:
    slots = free_slots("cleaning", MONDAY, [], STAFF, NOW)

    assert {slot.provider_id for slot in slots} == {HYGIENIST.id}
    assert all(slot.end - slot.start == timedelta(minutes=60) for slot in slots)
    assert starts(slots, HYGIENIST) == grid(time(8), time(16))
    assert free_slots("cleaning", MONDAY, [], [DR_ADAMS, DR_BROOKS], NOW) == []
    assert free_slots("cleaning", MONDAY, [], [HYGIENIST], NOW) == slots


def test_booked_interval_blocks_overlapping_slots_of_that_provider_only() -> None:
    booked = [
        Interval(HYGIENIST.id, local(MONDAY, 10).astimezone(UTC), local(MONDAY, 11).astimezone(UTC))
    ]

    cleanings = starts(free_slots("cleaning", MONDAY, booked, STAFF, NOW), HYGIENIST)
    checkups = free_slots("checkup", MONDAY, booked, STAFF, NOW)

    assert time(9) in cleanings and time(11) in cleanings
    assert {time(9, 30), time(10), time(10, 30)}.isdisjoint(cleanings)
    assert time(10) in starts(checkups, DR_BROOKS)


def test_past_slots_are_never_offered() -> None:
    now = local(MONDAY, 10)

    slots = free_slots("checkup", MONDAY, [], STAFF, now)

    assert starts(slots, DR_BROOKS)[0] == time(10, 30)
    assert all(slot.start > now for slot in slots)
    assert free_slots("checkup", date(2026, 12, 10), [], STAFF, NOW) == []


def test_no_slot_beyond_8_weeks() -> None:
    last_day = NOW.date() + BOOKING_HORIZON  # Friday, 8 weeks on

    for offset in range(BOOKING_HORIZON.days + 7):
        day = NOW.date() + timedelta(days=offset)
        assert all(
            slot.start <= NOW + BOOKING_HORIZON
            for slot in free_slots("checkup", day, [], STAFF, NOW)
        )
    assert starts(free_slots("checkup", last_day, [], STAFF, NOW), DR_BROOKS) == [
        time(8),
        time(8, 30),
        time(9),
    ]
    assert free_slots("checkup", last_day + timedelta(days=3), [], STAFF, NOW) == []
    assert can_book(NOW + BOOKING_HORIZON, NOW) == "ok"
    assert can_book(NOW + BOOKING_HORIZON + timedelta(minutes=30), NOW) == "beyond_horizon"


def test_emergency_slots_reserved() -> None:
    checkups = free_slots("checkup", MONDAY, [], STAFF, NOW)
    emergencies = free_slots("emergency_exam", MONDAY, [], STAFF, NOW)

    # The lowest-id dentist keeps 08:00 and 13:00 free; the other dentist does not.
    assert {time(8), time(13)}.isdisjoint(starts(checkups, DR_ADAMS))
    assert {time(8), time(13)} <= set(starts(checkups, DR_BROOKS))
    assert {time(8), time(13)} <= set(starts(emergencies, DR_ADAMS))
    assert starts(emergencies, DR_ADAMS) == grid(time(8), time(16, 30))
    friday = free_slots("checkup", FRIDAY, [], [DR_BROOKS], NOW)
    assert {time(8), time(13)}.isdisjoint(starts(friday, DR_BROOKS))


def test_no_free_slot_day_returns_empty() -> None:
    booked = [
        Interval(dentist.id, local(MONDAY, 8), local(MONDAY, 17))
        for dentist in (DR_ADAMS, DR_BROOKS)
    ]

    assert free_slots("checkup", MONDAY, booked, STAFF, NOW) == []
    assert free_slots("emergency_exam", MONDAY, booked, STAFF, NOW) == []


def test_holiday_has_no_slots_and_cannot_be_booked() -> None:
    christmas = date(2026, 12, 25)

    assert free_slots("checkup", christmas, [], STAFF, NOW) == []
    assert can_book(local(christmas, 10), NOW) == "outside_hours"


def test_slots_follow_local_time_across_daylight_saving() -> None:
    now = datetime(2027, 3, 1, 9, tzinfo=TZ)
    after_change = date(2027, 3, 15)  # clocks went forward on 2027-03-14

    slots = free_slots("checkup", after_change, [], STAFF, now)

    assert slots[0].start.astimezone(UTC) == datetime(2027, 3, 15, 12, tzinfo=UTC)


def test_unknown_appointment_type_is_rejected() -> None:
    with pytest.raises(ValueError, match="whitening"):
        free_slots("whitening", MONDAY, [], STAFF, NOW)


@pytest.mark.parametrize(
    ("slot_start", "expected"),
    [
        (local(MONDAY, 8), "ok"),
        (local(MONDAY, 16, 30), "ok"),
        (local(MONDAY, 7, 30), "outside_hours"),
        (local(MONDAY, 17), "outside_hours"),
        (local(FRIDAY, 14), "outside_hours"),
        (local(date(2026, 12, 19), 10), "outside_hours"),
        (NOW, "in_past"),
        (NOW - timedelta(days=1), "in_past"),
        (local(MONDAY, 10) + timedelta(weeks=9), "beyond_horizon"),
        (local(MONDAY, 16, 45), "outside_hours"),  # off the grid, would end after closing
        (local(MONDAY, 16, 59), "outside_hours"),
        (local(MONDAY, 10, 15), "outside_hours"),  # off the grid
        (local(MONDAY, 10) + timedelta(seconds=1), "outside_hours"),
        (local(FRIDAY, 13, 45), "outside_hours"),
        (local(FRIDAY, 13, 30), "ok"),
    ],
)
def test_can_book(slot_start: datetime, expected: str) -> None:
    assert can_book(slot_start, NOW) == expected


def test_can_book_judges_hours_in_clinic_time() -> None:
    # 13:00 UTC is 08:00 in New York in winter.
    assert can_book(datetime(2026, 12, 14, 13, tzinfo=UTC), NOW) == "ok"
    assert can_book(datetime(2026, 12, 14, 12, 30, tzinfo=UTC), NOW) == "outside_hours"


def test_change_within_24h_rejected() -> None:
    assert can_change(NOW + CHANGE_NOTICE - timedelta(minutes=1), NOW) == "within_24h"
    assert can_change(NOW + timedelta(hours=2), NOW) == "within_24h"
    assert can_change(NOW + CHANGE_NOTICE, NOW) == "ok"
    assert can_change(NOW + timedelta(days=10), NOW) == "ok"
    assert can_change(NOW - timedelta(hours=1), NOW) == "in_past"


def test_naive_datetimes_are_rejected() -> None:
    naive = datetime(2026, 12, 14, 10)

    with pytest.raises(ValueError, match="timezone"):
        can_book(naive, NOW)
    with pytest.raises(ValueError, match="timezone"):
        can_change(local(MONDAY, 10), naive)
    with pytest.raises(ValueError, match="timezone"):
        free_slots("checkup", MONDAY, [], STAFF, naive)


def test_check_slot_accepts_free_slots_only() -> None:
    assert check_slot("checkup", local(MONDAY, 10), [], STAFF, NOW) == "ok"
    assert check_slot("cleaning", local(MONDAY, 16), [], STAFF, NOW) == "ok"
    assert check_slot("checkup", local(MONDAY, 10).astimezone(UTC), [], STAFF, NOW) == "ok"


def test_check_slot_rejects_visits_that_end_after_closing() -> None:
    assert check_slot("cleaning", local(MONDAY, 16, 30), [], STAFF, NOW) == "outside_hours"
    assert check_slot("cleaning", local(FRIDAY, 13, 30), [], STAFF, NOW) == "outside_hours"
    assert check_slot("checkup", local(MONDAY, 16, 45), [], STAFF, NOW) == "outside_hours"


def test_check_slot_passes_on_can_book_reasons() -> None:
    assert check_slot("checkup", NOW - timedelta(hours=1), [], STAFF, NOW) == "in_past"
    assert check_slot("checkup", local(MONDAY, 10) + timedelta(weeks=9), [], STAFF, NOW) == (
        "beyond_horizon"
    )
    assert check_slot("checkup", local(date(2026, 12, 25), 10), [], STAFF, NOW) == "outside_hours"


def test_check_slot_keeps_emergency_holds_for_emergency_exams() -> None:
    held = [local(MONDAY, 8), local(MONDAY, 13)]

    for start in held:
        assert check_slot("checkup", start, [], [DR_ADAMS], NOW) == "unavailable"
        assert check_slot("checkup", start, [], STAFF, NOW, provider_id=DR_ADAMS.id) == (
            "unavailable"
        )
        assert check_slot("checkup", start, [], STAFF, NOW, provider_id=DR_BROOKS.id) == "ok"
        assert check_slot("emergency_exam", start, [], [DR_ADAMS], NOW) == "ok"


def test_check_slot_rejects_booked_and_unqualified_providers() -> None:
    booked = [Interval(HYGIENIST.id, local(MONDAY, 10), local(MONDAY, 11))]

    assert check_slot("cleaning", local(MONDAY, 10, 30), booked, STAFF, NOW) == "unavailable"
    assert check_slot("cleaning", local(MONDAY, 11), booked, STAFF, NOW) == "ok"
    assert check_slot("cleaning", local(MONDAY, 9), [], [DR_ADAMS, DR_BROOKS], NOW) == (
        "unavailable"
    )
    assert check_slot("checkup", local(MONDAY, 9), [], STAFF, NOW, provider_id=HYGIENIST.id) == (
        "unavailable"
    )


def test_check_slot_rejects_unknown_types_and_naive_datetimes() -> None:
    with pytest.raises(ValueError, match="whitening"):
        check_slot("whitening", local(MONDAY, 10), [], STAFF, NOW)
    with pytest.raises(ValueError, match="timezone"):
        check_slot("checkup", datetime(2026, 12, 14, 10), [], STAFF, NOW)
