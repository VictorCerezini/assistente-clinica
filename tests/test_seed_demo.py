"""The example-data script (scripts/seed_demo.py) still runs through the real app.
It also drives the README screenshots and video, so it shouldn't break quietly."""

import sys
from datetime import timedelta

import pytest

from app.config import ROOT

sys.path.insert(0, str(ROOT / "scripts"))

from make_media import Frame, Scene, build_timeline  # noqa: E402
from seed_demo import DemoProvider, seed  # noqa: E402

FMT = "%Y-%m-%dT%H:%M"


def test_the_example_chats_run_through_the_real_app(settings, db):
    settings.admin_password, settings.secret_key = "password-for-this-test", "k"
    settings.whatsapp_simulator = True
    settings.admin_cookie_secure = True                             # as on the hosted site

    done = seed(settings, DemoProvider())

    assert len(done) == 5
    now = settings.now()
    later = now + timedelta(days=60)                                # past the 30-day booking window
    bookings = db.bookings_between(now.strftime(FMT), later.strftime(FMT))
    assert sorted(b["patient_name"] for b in bookings) == ["Ana Clara Ribeiro", "Mariana Souza"]
    assert len(db.list_handoffs("open")) == 1                      # the card charge, still waiting
    staff = [m for m in db.list_messages(done["wa_handoff"]) if m["role"] == "agent"]
    assert staff and "Júlia" in staff[0]["content"]
    booked = db.list_messages(done["site_booking"])[-1]["content"]
    assert "nº" in booked and "{booking_id}" not in booked         # the booking number was filled in


def test_a_failed_tool_stops_the_script(settings):
    settings.admin_password, settings.secret_key = "password-for-this-test", "k"
    settings.max_bookings_per_phone = 0                             # every booking is refused
    with pytest.raises(SystemExit, match="book_appointment failed"):
        seed(settings, DemoProvider(), ["site_booking"])


def test_the_video_timeline_keeps_each_scene_and_its_captions():
    first = Scene(start=10.0, end=14.0, frames=[Frame(10.5, "a.jpg"), Frame(12.0, "b.jpg")],
                  captions=[(10.0, "one"), (11.5, "two")])
    empty = Scene(start=20.0, end=21.0, captions=[(20.0, "nothing recorded")])

    timeline = build_timeline([first, empty])

    frames = [seg for seg in timeline if seg["kind"] == "frame"]
    assert [f["src"] for f in frames] == ["frames/a.jpg", "frames/b.jpg"]
    assert [f["caption"] for f in frames] == ["one", "two"]
    assert [round(f["dur"], 3) for f in frames] == [2.0, 2.0]       # from scene start; until scene end
    assert timeline[0]["kind"] == timeline[-1]["kind"] == "card"    # intro and closing cards
