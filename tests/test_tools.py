import json

import pytest

from app.db import SlotTaken
from app.tools import ToolContext


@pytest.fixture
def ctx(db, kb, settings):
    conv_id = db.create_conversation()
    return ToolContext(db, kb, settings, conv_id)


def book(ctx, **overrides):
    args = {
        "patient_name": "Maria Souza",
        "phone": "(11) 98888-7777",
        "service_id": "limpeza",
        "date": "2026-12-07",
        "time": "14:00",
    }
    args.update(overrides)
    return ctx.execute("book_appointment", args)


def test_check_slots_lists_free_times(ctx):
    outcome = ctx.execute("check_available_slots", {"date": "2026-12-07", "service_id": "avaliacao"})
    assert not outcome.is_error
    data = json.loads(outcome.content)
    assert data["weekday"] == "segunda-feira"
    assert "08:00" in data["free_times"]


def test_check_slots_on_closed_day_suggests_next_days(ctx):
    outcome = ctx.execute("check_available_slots", {"date": "2026-12-06", "service_id": "limpeza"})
    data = json.loads(outcome.content)
    assert data["free_times"] == []
    assert data["next_days_with_free_times"][0]["date"] == "2026-12-07"


def test_unknown_service_is_an_error_listing_valid_ids(ctx):
    outcome = ctx.execute("check_available_slots", {"date": "2026-12-07", "service_id": "implante"})
    assert outcome.is_error
    assert "limpeza" in outcome.content


def test_bad_date_format_is_an_error(ctx):
    outcome = ctx.execute("check_available_slots", {"date": "07/12/2026", "service_id": "limpeza"})
    assert outcome.is_error
    assert "AAAA-MM-DD" in outcome.content


def test_booking_saves_and_reports_an_event(ctx, db):
    outcome = book(ctx)
    assert not outcome.is_error, outcome.content
    data = json.loads(outcome.content)
    assert data["status"] == "confirmed"
    saved = db.get_booking(data["booking_id"])
    assert saved["phone"] == "11988887777"
    assert saved["start_at"] == "2026-12-07T14:00"
    assert saved["end_at"] == "2026-12-07T15:00"
    assert ctx.events[0]["type"] == "booking"


def test_same_slot_cannot_be_booked_twice(ctx):
    assert not book(ctx).is_error
    second = book(ctx, patient_name="João Lima")
    assert second.is_error
    assert "não está disponível" in second.content


def test_invalid_phone_and_name_are_refused(ctx):
    assert "Telefone" in book(ctx, phone="1234").content
    assert "Nome" in book(ctx, patient_name="A").content


def test_database_refuses_overlap_even_without_the_slot_check(db):
    args = dict(conversation_id=None, patient_name="Ana", phone="11999990000",
                service_id="limpeza", service_name="Limpeza")
    db.create_booking(start_at="2026-12-07T09:00", end_at="2026-12-07T10:00", **args)
    with pytest.raises(SlotTaken):
        db.create_booking(start_at="2026-12-07T09:30", end_at="2026-12-07T10:30", **args)


def test_handoff_marks_the_conversation_for_a_human(ctx, db):
    outcome = ctx.execute("handoff_to_human", {"reason": "Quer negociar o valor do canal"})
    assert not outcome.is_error
    assert db.get_conversation(ctx.conversation_id)["status"] == "human"
    assert db.list_handoffs("open")[0]["reason"] == "Quer negociar o valor do canal"


def test_unknown_tool_is_an_error(ctx):
    assert ctx.execute("delete_everything", {}).is_error


def test_wrong_arguments_are_an_error(ctx):
    assert ctx.execute("check_available_slots", {"date": "2026-12-07"}).is_error
