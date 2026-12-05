from datetime import date, time

import pytest

from app.scheduling import BookingError, free_slots, validate_booking_time
from tests.conftest import NOW


def labels(slots):
    return [s.label for s in slots]


def test_monday_slots_for_one_hour_service(db, kb):
    slots = free_slots(db, kb.data["hours"], date(2026, 12, 7), 60, NOW)
    assert labels(slots) == [
        "08:00", "08:30", "09:00", "09:30", "10:00", "10:30", "11:00",
        "13:00", "13:30", "14:00", "14:30", "15:00", "15:30", "16:00", "16:30", "17:00",
    ]


def test_saturday_has_only_the_morning(db, kb):
    slots = free_slots(db, kb.data["hours"], date(2026, 12, 5), 30, NOW)
    assert labels(slots)[0] == "08:00"
    assert labels(slots)[-1] == "11:30"


def test_sunday_and_holidays_are_closed(db, kb):
    hours = kb.data["hours"]
    assert free_slots(db, hours, date(2026, 12, 6), 30, NOW) == []
    assert free_slots(db, hours, date(2026, 12, 25), 30, NOW) == []


def test_today_respects_minimum_notice(db, kb):
    # It is 10:00 and the clinic needs 60 minutes of notice.
    slots = free_slots(db, kb.data["hours"], date(2026, 12, 4), 30, NOW)
    assert labels(slots)[0] == "11:00"


def test_past_dates_and_far_dates_are_refused(db, kb):
    hours = kb.data["hours"]
    with pytest.raises(BookingError, match="já passou"):
        free_slots(db, hours, date(2026, 12, 3), 30, NOW)
    with pytest.raises(BookingError, match="30 dias"):
        free_slots(db, hours, date(2027, 1, 4), 30, NOW)


def test_bookings_block_overlapping_starts(db, kb):
    db.create_booking(
        conversation_id=None, patient_name="Ana", phone="11999990000",
        service_id="limpeza", service_name="Limpeza",
        start_at="2026-12-07T09:00", end_at="2026-12-07T10:00",
    )
    slots = labels(free_slots(db, kb.data["hours"], date(2026, 12, 7), 60, NOW))
    assert "08:00" in slots          # ends exactly when the booking starts
    assert "08:30" not in slots
    assert "09:00" not in slots
    assert "09:30" not in slots
    assert "10:00" in slots          # starts exactly when the booking ends


def test_lunch_break_time_is_not_bookable(db, kb):
    with pytest.raises(BookingError, match="não está disponível"):
        validate_booking_time(db, kb.data["hours"], date(2026, 12, 7), time(11, 30), 60, NOW)
