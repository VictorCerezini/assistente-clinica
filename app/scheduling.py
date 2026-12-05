"""Opening hours, free slots and booking rules.

One dentist chair is assumed: two bookings can't overlap.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from .db import Database
from .knowledge import WEEKDAYS

FMT = "%Y-%m-%dT%H:%M"


class BookingError(ValueError):
    """A booking request breaks one of the clinic's rules. The message is user-facing (pt-BR)."""


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime

    @property
    def label(self) -> str:
        return self.start.strftime("%H:%M")


def parse_date(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError as exc:
        raise BookingError(f"Data inválida: '{text}'. Use o formato AAAA-MM-DD.") from exc


def parse_time(text: str) -> time:
    try:
        return time.fromisoformat(text.strip())
    except ValueError as exc:
        raise BookingError(f"Horário inválido: '{text}'. Use o formato HH:MM.") from exc


def _opening_intervals(hours: dict[str, Any], day: date) -> list[tuple[datetime, datetime]]:
    if day.isoformat() in hours.get("closed_dates", []):
        return []
    weekday = WEEKDAYS[day.weekday()]
    intervals = []
    for start_text, end_text in hours["weekly"].get(weekday, []):
        start = datetime.combine(day, time.fromisoformat(start_text))
        end = datetime.combine(day, time.fromisoformat(end_text))
        intervals.append((start, end))
    return intervals


def check_date_allowed(hours: dict[str, Any], day: date, now: datetime) -> None:
    """Raise BookingError if `day` is in the past or beyond the booking window."""
    today = now.date()
    if day < today:
        raise BookingError("Essa data já passou. Escolha uma data a partir de hoje.")
    window = int(hours["booking_window_days"])
    if day > today + timedelta(days=window):
        raise BookingError(f"Só é possível agendar com até {window} dias de antecedência.")


def free_slots(
    db: Database,
    hours: dict[str, Any],
    day: date,
    duration_minutes: int,
    now: datetime,
) -> list[Slot]:
    """Start times on `day` where a `duration_minutes` appointment fits.

    `now` must be clinic-local; it is compared as a naive local time.
    """
    check_date_allowed(hours, day, now)
    step = timedelta(minutes=int(hours["slot_minutes"]))
    duration = timedelta(minutes=duration_minutes)
    earliest = now.replace(tzinfo=None) + timedelta(minutes=int(hours["min_notice_minutes"]))

    day_start = datetime.combine(day, time.min)
    day_end = day_start + timedelta(days=1)
    taken = [
        (datetime.strptime(b["start_at"], FMT), datetime.strptime(b["end_at"], FMT))
        for b in db.bookings_between(day_start.strftime(FMT), day_end.strftime(FMT))
    ]

    slots: list[Slot] = []
    for open_at, close_at in _opening_intervals(hours, day):
        start = open_at
        while start + duration <= close_at:
            end = start + duration
            overlaps = any(s < end and e > start for s, e in taken)
            if start >= earliest and not overlaps:
                slots.append(Slot(start, end))
            start += step
    return slots


def validate_booking_time(
    db: Database,
    hours: dict[str, Any],
    day: date,
    start_time: time,
    duration_minutes: int,
    now: datetime,
) -> Slot:
    """Return the slot if it is free and allowed, else raise BookingError."""
    wanted = datetime.combine(day, start_time)
    for slot in free_slots(db, hours, day, duration_minutes, now):
        if slot.start == wanted:
            return slot
    raise BookingError(
        f"O horário {start_time.strftime('%H:%M')} de {day.strftime('%d/%m/%Y')} não está disponível."
        " Consulte os horários livres e escolha outro."
    )
