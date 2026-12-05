"""Tests added after the first code review: booking caps, limits that could be
bypassed, unexpected errors, visitor IP handling and knowledge-base checks."""

import copy
import json
import sqlite3
import threading

import anthropic
import pytest
from starlette.requests import Request

from app.assistant import ERROR_REPLY
from app.db import Database
from app.knowledge import KnowledgeBase, KnowledgeError, validate
from app.llm.base import LLMError
from app.llm.claude import ClaudeProvider
from app.main import client_key
from app.tools import TOOL_SPECS, ToolContext, ToolOutcome
from tests.test_claude_provider import FakeClient, TOOL_USE, message


def book(ctx, **overrides):
    args = {
        "patient_name": "Maria Souza",
        "phone": "11988887777",
        "service_id": "avaliacao",
        "date": "2026-12-07",
        "time": "08:00",
    }
    args.update(overrides)
    return ctx.execute("book_appointment", args)


def post(client, message_text, conversation_id=None):
    return client.post("/api/chat", json={"conversation_id": conversation_id, "message": message_text})


# ---- booking caps --------------------------------------------------------

def test_one_conversation_cannot_book_more_than_the_cap(db, kb, settings):
    ctx = ToolContext(db, kb, settings, db.create_conversation())
    assert not book(ctx, time="08:00").is_error
    assert not book(ctx, time="09:00", phone="11977776666").is_error
    third = book(ctx, time="10:00", phone="11966665555")
    assert third.is_error
    assert "já tem 2 agendamento" in third.content


def test_one_phone_cannot_book_more_than_the_cap(db, kb, settings):
    for hour in ("08:00", "09:00"):
        ctx = ToolContext(db, kb, settings, db.create_conversation())
        assert not book(ctx, time=hour).is_error
    ctx = ToolContext(db, kb, settings, db.create_conversation())
    third = book(ctx, time="10:00")
    assert third.is_error
    assert "Este telefone" in third.content


def test_two_people_booking_the_same_slot_at_once_get_one_booking(db, kb, settings):
    barrier = threading.Barrier(2)
    outcomes = []

    def worker(phone):
        ctx = ToolContext(db, kb, settings, db.create_conversation())
        barrier.wait()
        outcomes.append(book(ctx, phone=phone))

    threads = [threading.Thread(target=worker, args=(p,)) for p in ("11911112222", "11933334444")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(o.is_error for o in outcomes) == [False, True]
    assert len(db.list_bookings()) == 1


# ---- unexpected errors -----------------------------------------------------

def test_unexpected_tool_error_becomes_an_error_result(db, kb, settings, monkeypatch):
    def broken(**kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "create_booking", broken)
    ctx = ToolContext(db, kb, settings, db.create_conversation())
    outcome = book(ctx)
    assert outcome.is_error
    assert "Erro interno" in outcome.content


def test_claude_loop_answers_every_tool_call_even_if_execute_raises():
    client = FakeClient([
        message("tool_use", [TOOL_USE]),
        message("end_turn", [{"type": "text", "text": "Desculpe, tive um erro."}]),
    ])

    def explode(name, args):
        raise RuntimeError("boom")

    ClaudeProvider("claude-opus-5-5", client=client).run_turn(
        system="S", history=[], context="c", user_text="u", tools=TOOL_SPECS, execute=explode,
    )
    result_block = client.requests[1]["messages"][-1]["content"][0]
    assert result_block["tool_use_id"] == "toolu_1"
    assert result_block["is_error"] is True


def test_tool_use_stop_without_tool_blocks_is_treated_as_the_final_answer():
    client = FakeClient([message("tool_use", [{"type": "text", "text": "Oi!"}])])
    result = ClaudeProvider("claude-opus-5-5", client=client).run_turn(
        system="S", history=[], context="c", user_text="u", tools=TOOL_SPECS,
        execute=lambda n, a: ToolOutcome("x"),
    )
    assert result.reply == "Oi!"
    assert len(client.requests) == 1


def test_sdk_errors_become_llm_errors():
    class Broken(FakeClient):
        def create(self, **params):
            raise anthropic.AnthropicError("Could not resolve authentication method")

    with pytest.raises(LLMError):
        ClaudeProvider("claude-opus-5-5", client=Broken([])).run_turn(
            system="S", history=[], context="c", user_text="u", tools=TOOL_SPECS,
            execute=lambda n, a: ToolOutcome("x"),
        )


def test_empty_reply_without_tools_is_not_saved(make_client, settings):
    client, _ = make_client([[("text", "")]])
    data = post(client, "Oi").json()
    assert data["reply"] == ERROR_REPLY
    conv = Database(settings.database_path).get_conversation(data["conversation_id"])
    assert conv["llm_history"] == []


# ---- limits ----------------------------------------------------------------

HANDOFF_TURN = [("tool", "handoff_to_human", {"reason": "pediu uma pessoa"}), ("text", "Vou chamar alguém.")]


def test_messages_to_a_human_count_against_the_visitor_limit(make_client):
    client, _ = make_client([HANDOFF_TURN], daily_messages_per_ip=3)
    conv_id = post(client, "Quero falar com uma pessoa").json()["conversation_id"]
    assert post(client, "oi", conv_id).json()["reply"] is None
    assert post(client, "oi?", conv_id).json()["reply"] is None
    fourth = post(client, "alô", conv_id).json()
    assert "limite de mensagens de hoje" in fourth["reply"]


def test_messages_to_a_human_count_against_the_conversation_limit(make_client):
    client, _ = make_client([HANDOFF_TURN], max_messages_per_conversation=2)
    conv_id = post(client, "Quero falar com uma pessoa").json()["conversation_id"]
    assert post(client, "oi", conv_id).json()["reply"] is None
    third = post(client, "alô", conv_id).json()
    assert "limite de mensagens da demonstração" in third["reply"]


def test_visitor_over_the_limit_does_not_create_conversations(make_client, settings):
    client, _ = make_client(daily_messages_per_ip=1)
    post(client, "1")
    blocked = post(client, "2").json()
    assert blocked["conversation_id"] is None
    with Database(settings.database_path).connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 1


def test_a_rejected_message_does_not_use_up_other_counters(db):
    assert db.try_consume("2026-12-04", {"a": 1, "b": 5}) is None
    assert db.try_consume("2026-12-04", {"a": 1, "b": 5}) == "a"
    assert db.usage_count("2026-12-04", "b") == 1


def test_counters_start_again_on_a_new_day(db):
    assert db.try_consume("2026-12-04", {"global": 1}) is None
    assert db.try_consume("2026-12-04", {"global": 1}) == "global"
    assert db.try_consume("2026-12-05", {"global": 1}) is None


def test_old_demo_bookings_expire(make_client, settings):
    client, _ = make_client(demo_booking_ttl_hours=24)
    db = Database(settings.database_path)
    booking_id = db.create_booking(
        conversation_id=None, patient_name="Ana", phone="11999990000",
        service_id="limpeza", service_name="Limpeza",
        start_at="2026-12-07T09:00", end_at="2026-12-07T10:00",
    )
    with db.connect() as conn:
        conn.execute("UPDATE bookings SET created_at = '2026-01-01T00:00:00+00:00' WHERE id = ?", (booking_id,))
    post(client, "Oi")
    assert db.get_booking(booking_id)["status"] == "expired"


# ---- visitor address -------------------------------------------------------

def fake_request(headers=None, client=("203.0.113.9", 5000)):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "headers": raw, "client": client})


def test_forwarded_header_is_ignored_unless_configured():
    request = fake_request({"X-Forwarded-For": "1.1.1.1"})
    assert client_key(request) == "203.0.113.9"


def test_forwarded_header_uses_the_entry_added_by_the_proxy():
    request = fake_request({"X-Forwarded-For": "6.6.6.6, 198.51.100.7"})
    assert client_key(request, "x-forwarded-for") == "198.51.100.7"


def test_custom_client_ip_header():
    request = fake_request({"True-Client-IP": "198.51.100.8"})
    assert client_key(request, "true-client-ip") == "198.51.100.8"


def test_ipv6_visitors_are_grouped_by_64_block():
    a = client_key(fake_request(client=("2001:db8:1:2::1", 5000)))
    b = client_key(fake_request(client=("2001:db8:1:2:ffff::9", 5000)))
    assert a == b == "2001:db8:1:2::/64"


# ---- knowledge base checks -------------------------------------------------

@pytest.mark.parametrize("change, message_part", [
    (lambda kb: kb["hours"]["weekly"].update(monday=[["8:00", "12:00"]]), "HH:MM"),
    (lambda kb: kb["hours"]["weekly"].update(monday=[["12:00", "08:00"]]), "antes de"),
    (lambda kb: kb["hours"].update(closed_dates=["25/12/2026"]), "AAAA-MM-DD"),
    (lambda kb: kb["services"][0].update(duration_minutes="30"), "inteiro"),
    (lambda kb: kb["services"].append(dict(kb["services"][0])), "repetido"),
    (lambda kb: kb["hours"].update(slot_minutes=0), "entre 5 e 240"),
])
def test_bad_knowledge_edits_are_refused(kb, change, message_part):
    data = copy.deepcopy(kb.data)
    change(data)
    with pytest.raises(KnowledgeError, match=message_part):
        validate(data)


def test_saving_a_bad_knowledge_base_keeps_the_old_one(kb, settings):
    before = settings.knowledge_path.read_text(encoding="utf-8")
    data = copy.deepcopy(kb.data)
    data["services"][0]["duration_minutes"] = -5
    with pytest.raises(KnowledgeError):
        kb.save(data)
    assert settings.knowledge_path.read_text(encoding="utf-8") == before
    assert kb.data["services"][0]["duration_minutes"] == 30
    assert json.loads(before) == KnowledgeBase(settings.knowledge_path).data


# ---- public data and prompt ------------------------------------------------

def test_clinic_endpoint_only_returns_public_fields(make_client, kb, settings):
    data = copy.deepcopy(kb.data)
    data["clinic"]["internal_note"] = "segredo"
    kb.save(data)
    client, _ = make_client()
    clinic = client.get("/api/clinic").json()["clinic"]
    assert "internal_note" not in clinic
    assert clinic["assistant_name"] == "Aurora"


def test_conversation_endpoint_is_not_cached(make_client):
    client, _ = make_client([[("text", "Oi!")]])
    conv_id = post(client, "Oi").json()["conversation_id"]
    response = client.get(f"/api/conversations/{conv_id}")
    assert response.headers["cache-control"] == "no-store"


def test_system_prompt_gives_the_assistant_its_name(make_client):
    client, provider = make_client([[("text", "Oi!")]])
    post(client, "Qual é o seu nome?")
    assert "Você é Aurora" in provider.calls[0]["system"]
