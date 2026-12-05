"""Admin panel: login, conversations, replies as a person, bookings, knowledge base."""

import sqlite3
import threading
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.auth import COOKIE_NAME, MAX_FAILURES, AdminAuth
from app.config import Settings
from app.db import Database
from app.llm.base import TurnResult
from app.main import create_app

PASSWORD = "test-admin-password"
BOOKING_INPUT = {
    "patient_name": "Maria Souza",
    "phone": "11988887777",
    "service_id": "limpeza",
    "date": "2026-12-07",
    "time": "14:00",
}
HANDOFF_TURN = [("tool", "handoff_to_human", {"reason": "Quer negociar o valor"}), ("text", "Vou chamar um atendente.")]


def post(client, text, conversation_id=None):
    return client.post("/api/chat", json={"conversation_id": conversation_id, "message": text})


@pytest.fixture
def admin(make_client):
    """A logged-in admin client plus the scripted AI behind it."""

    def _make(turns=None, **overrides):
        client, provider = make_client(turns, admin_password=PASSWORD, secret_key="test-secret", **overrides)
        assert client.post("/api/admin/login", json={"password": PASSWORD}).status_code == 200
        return client, provider

    return _make


# ---- login ---------------------------------------------------------------------

def test_panel_is_off_without_a_password(make_client):
    client, _ = make_client()
    assert client.get("/api/admin/session").json()["enabled"] is False
    assert client.post("/api/admin/login", json={"password": ""}).status_code == 503
    assert client.get("/api/admin/summary").status_code == 503


def test_admin_endpoints_need_login(make_client):
    client, _ = make_client(admin_password=PASSWORD)
    for path in ("/api/admin/summary", "/api/admin/conversations", "/api/admin/knowledge", "/api/admin/bookings"):
        assert client.get(path).status_code == 401, path
    assert client.put("/api/admin/knowledge", json={}).status_code == 401
    assert client.post("/api/admin/conversations/x/reply", json={"text": "oi"}).status_code == 401


def test_login_logout(make_client):
    client, _ = make_client(admin_password=PASSWORD)
    assert client.post("/api/admin/login", json={"password": "wrong"}).status_code == 401
    response = client.post("/api/admin/login", json={"password": PASSWORD})
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert client.get("/api/admin/session").json()["authenticated"] is True
    assert client.get("/api/admin/summary").status_code == 200
    client.post("/api/admin/logout")
    assert client.get("/api/admin/summary").status_code == 401


def test_too_many_wrong_passwords_are_blocked(make_client):
    client, _ = make_client(admin_password=PASSWORD)
    for _ in range(MAX_FAILURES):
        assert client.post("/api/admin/login", json={"password": "nope"}).status_code == 401
    blocked = client.post("/api/admin/login", json={"password": PASSWORD})
    assert blocked.status_code == 429


def test_tokens_are_signed_and_expire():
    auth = AdminAuth(Settings(admin_password=PASSWORD, secret_key="k", admin_session_hours=1))
    token = auth.make_token()
    assert auth.token_is_valid(token)
    expires, nonce, signature = token.split(".")
    assert not auth.token_is_valid(f"{int(expires) + 999}.{nonce}.{signature}")   # tampered
    assert not auth.token_is_valid(token, now=time.time() + 2 * 3600)             # expired
    other = AdminAuth(Settings(admin_password=PASSWORD, secret_key="different"))
    assert not other.token_is_valid(token)                                         # other key
    assert not auth.token_is_valid("garbage")


def test_forged_cookie_is_rejected(make_client):
    client, _ = make_client(admin_password=PASSWORD, secret_key="k")
    client.cookies.set(COOKIE_NAME, "9999999999.abcd.0000")
    assert client.get("/api/admin/summary").status_code == 401


def test_admin_page_is_served(make_client):
    client, _ = make_client()
    page = client.get("/admin")
    assert page.status_code == 200
    assert "Painel da clínica" in page.text


# ---- conversations -------------------------------------------------------------

def test_conversation_list_and_detail(admin):
    client, _ = admin([[
        ("tool", "book_appointment", BOOKING_INPUT),
        ("text", "Marcado!"),
    ], HANDOFF_TURN])
    booked = post(client, "Pode marcar").json()["conversation_id"]
    handed = post(client, "Quero falar com alguém").json()["conversation_id"]

    items = client.get("/api/admin/conversations").json()
    assert {c["id"] for c in items} == {booked, handed}
    waiting = client.get("/api/admin/conversations?status=human").json()
    assert [c["id"] for c in waiting] == [handed]
    assert waiting[0]["open_handoff"] == "Quer negociar o valor"

    detail = client.get(f"/api/admin/conversations/{booked}").json()
    roles = [m["role"] for m in detail["messages"]]
    assert roles == ["user", "note", "assistant"]
    assert detail["bookings"][0]["patient_name"] == "Maria Souza"


def test_agent_reply_takes_over_and_the_visitor_sees_it(admin):
    client, provider = admin([[("text", "Oi!")]])
    first = post(client, "Oi").json()
    conv_id = first["conversation_id"]
    seen = first["last_message_id"]

    reply = client.post(f"/api/admin/conversations/{conv_id}/reply", json={"text": "Olá, aqui é a Júlia."})
    assert reply.status_code == 200

    update = client.get(f"/api/conversations/{conv_id}?after={seen}").json()
    assert update["status"] == "human"
    assert [(m["role"], m["content"]) for m in update["messages"]] == [("agent", "Olá, aqui é a Júlia.")]

    answer = post(client, "Oi Júlia", conv_id).json()
    assert answer["reply"] is None
    assert len(provider.calls) == 1          # the AI stayed quiet


def test_returning_to_the_ai_passes_on_what_was_said(admin, settings):
    client, provider = admin([HANDOFF_TURN, [("text", "Certo!")], [("text", "De nada!")]])
    conv_id = post(client, "Quero falar com uma pessoa").json()["conversation_id"]
    post(client, "Consigo desconto no canal?", conv_id)
    client.post(f"/api/admin/conversations/{conv_id}/reply", json={"text": "Conseguimos 10% à vista."})

    back = client.post(f"/api/admin/conversations/{conv_id}/return-to-bot")
    assert back.json()["status"] == "bot"
    assert Database(settings.database_path).list_handoffs("open") == []

    post(client, "Ótimo, então quero marcar", conv_id)
    context = provider.calls[1]["context"]
    assert "Paciente: Consigo desconto no canal?" in context
    assert "Atendente: Conseguimos 10% à vista." in context
    assert "Ótimo, então quero marcar" not in context      # the new message goes separately

    post(client, "Obrigada", conv_id)
    assert "Atendente:" not in provider.calls[2]["context"]  # passed on once only


def test_a_message_whose_ai_turn_failed_is_passed_on_next_time(make_client):
    client, provider = make_client([[("error",)], [("text", "Agora sim.")]])
    conv_id = post(client, "Vocês abrem sábado?").json()["conversation_id"]
    post(client, "Alô?", conv_id)
    assert "Paciente: Vocês abrem sábado?" in provider.calls[1]["context"]


def test_take_over_without_replying(admin):
    client, provider = admin([[("text", "Oi!")]])
    conv_id = post(client, "Oi").json()["conversation_id"]
    assert client.post(f"/api/admin/conversations/{conv_id}/take-over").json()["status"] == "human"
    assert post(client, "Tem alguém?", conv_id).json()["reply"] is None
    assert len(provider.calls) == 1


def test_unknown_conversation_is_404(admin):
    client, _ = admin()
    assert client.get("/api/admin/conversations/nope").status_code == 404
    assert client.post("/api/admin/conversations/nope/reply", json={"text": "oi"}).status_code == 404


def test_empty_agent_reply_is_refused(admin):
    client, _ = admin([[("text", "Oi!")]])
    conv_id = post(client, "Oi").json()["conversation_id"]
    assert client.post(f"/api/admin/conversations/{conv_id}/reply", json={"text": "   "}).status_code == 400


# ---- bookings ----------------------------------------------------------------------

def test_cancelling_a_booking_frees_the_slot(admin):
    client, _ = admin([
        [("tool", "book_appointment", BOOKING_INPUT), ("text", "Marcado!")],
        [("tool", "book_appointment", {**BOOKING_INPUT, "patient_name": "João Lima", "phone": "11977776666"}),
         ("text", "Marcado!")],
    ])
    post(client, "Pode marcar")
    booking = client.get("/api/admin/bookings").json()[0]
    assert booking["status"] == "confirmed"

    assert client.post(f"/api/admin/bookings/{booking['id']}/cancel").status_code == 200
    assert client.post(f"/api/admin/bookings/{booking['id']}/cancel").status_code == 409
    assert client.post("/api/admin/bookings/999/cancel").status_code == 404

    second = post(client, "Quero esse mesmo horário").json()
    assert second["events"][0]["type"] == "booking"       # the freed slot can be booked again


def test_summary_counts(admin):
    client, _ = admin([
        [("tool", "book_appointment", BOOKING_INPUT), ("text", "Marcado!")],
        HANDOFF_TURN,
    ])
    post(client, "Pode marcar")
    post(client, "Quero falar com alguém")
    summary = client.get("/api/admin/summary").json()
    assert summary["open_handoffs"] == 1
    assert summary["human_conversations"] == 1
    assert summary["upcoming_bookings"] == 1
    assert summary["conversations_today"] == 2
    assert summary["messages_today"] == 2


# ---- knowledge base ------------------------------------------------------------------

def test_editing_the_knowledge_base_updates_page_and_assistant(admin):
    client, provider = admin([[("text", "Oi!")]])
    kb = client.get("/api/admin/knowledge").json()
    kb["services"][1]["price"] = "R$ 199,00"
    kb["faq"].append({"question": "Tem wi-fi?", "answer": "Sim, a senha está na recepção."})
    assert client.put("/api/admin/knowledge", json=kb).status_code == 200

    page_info = client.get("/api/clinic").json()
    assert page_info["services"][1]["price"] == "R$ 199,00"
    post(client, "Oi")
    assert "R$ 199,00" in provider.calls[0]["system"]
    assert "Tem wi-fi?" in provider.calls[0]["system"]


@pytest.mark.parametrize("breakage", [
    lambda kb: kb["hours"]["weekly"].update(monday=[["9", "12:00"]]),
    lambda kb: kb.update(services="não é uma lista"),
    lambda kb: kb["faq"].append("não é um objeto"),
    lambda kb: kb.pop("hours"),
])
def test_bad_knowledge_edits_get_a_clear_400(admin, breakage):
    client, _ = admin()
    kb = client.get("/api/admin/knowledge").json()
    breakage(kb)
    response = client.put("/api/admin/knowledge", json=kb)
    assert response.status_code == 400
    assert response.json()["detail"].startswith("Não foi possível salvar")


def test_knowledge_body_must_be_an_object(admin):
    client, _ = admin()
    assert client.put("/api/admin/knowledge", json=["x"]).status_code in (400, 422)


# ---- storage ---------------------------------------------------------------------------

def test_old_database_files_get_the_new_column(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE conversations (id TEXT PRIMARY KEY, channel TEXT NOT NULL DEFAULT 'web',"
        " external_id TEXT, status TEXT NOT NULL DEFAULT 'bot', llm_history TEXT NOT NULL DEFAULT '[]',"
        " user_message_count INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    conn.close()
    db = Database(path)
    conv_id = db.create_conversation()
    assert db.get_conversation(conv_id)["ai_seen_message_id"] == 0


# ---- review fixes ---------------------------------------------------------------------

def test_changes_need_the_panel_header(admin):
    client, _ = admin([[("text", "Oi!")]])
    conv_id = post(client, "Oi").json()["conversation_id"]
    del client.headers["X-Requested-With"]
    assert client.get("/api/admin/summary").status_code == 200          # reading is fine
    assert client.post(f"/api/admin/conversations/{conv_id}/take-over").status_code == 403
    assert client.put("/api/admin/knowledge", json={}).status_code == 403
    assert client.post("/api/admin/logout").status_code == 403


def test_a_burst_of_wrong_passwords_gets_only_the_allowed_tries():
    auth = AdminAuth(Settings(admin_password=PASSWORD, secret_key="k"))
    start = threading.Barrier(40)
    results = []

    def guess():
        start.wait()
        try:
            results.append(auth.check_password("nope", "same-client"))
        except HTTPException as exc:
            results.append(exc.status_code)

    threads = [threading.Thread(target=guess) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(False) == MAX_FAILURES
    assert results.count(429) == 40 - MAX_FAILURES


def test_right_password_clears_the_count_and_clients_are_separate():
    auth = AdminAuth(Settings(admin_password=PASSWORD, secret_key="k"))
    for _ in range(MAX_FAILURES - 1):
        assert auth.check_password("nope", "a") is False
    assert auth.check_password(PASSWORD, "a") is True
    for _ in range(MAX_FAILURES):
        assert auth.check_password("nope", "a") is False
    with pytest.raises(HTTPException):
        auth.check_password(PASSWORD, "a")
    assert auth.check_password(PASSWORD, "b") is True        # another visitor isn't blocked


def test_odd_cookie_text_is_just_invalid():
    auth = AdminAuth(Settings(admin_password=PASSWORD, secret_key="k"))
    assert auth.token_is_valid("9999999999.abcd.é") is False
    assert auth.token_is_valid("9999999999.ab.cd.ef") is False


def test_changing_the_password_ends_old_sessions():
    token = AdminAuth(Settings(admin_password=PASSWORD, secret_key="k")).make_token()
    assert AdminAuth(Settings(admin_password=PASSWORD, secret_key="k")).token_is_valid(token)
    assert not AdminAuth(Settings(admin_password="new-password", secret_key="k")).token_is_valid(token)


def test_replying_answers_the_request_for_a_person(admin):
    client, _ = admin([HANDOFF_TURN])
    conv_id = post(client, "Quero falar com alguém").json()["conversation_id"]
    assert client.get("/api/admin/summary").json()["open_handoffs"] == 1

    client.post(f"/api/admin/conversations/{conv_id}/reply", json={"text": "Oi, aqui é a Júlia."})
    assert client.get("/api/admin/summary").json()["open_handoffs"] == 0
    item = client.get("/api/admin/conversations").json()[0]
    assert item["open_handoff"] is None and item["status"] == "human"


def test_a_panel_cancellation_reaches_the_ai_but_not_the_visitor(admin):
    client, provider = admin([
        [("tool", "book_appointment", BOOKING_INPUT), ("text", "Marcado!")],
        [("text", "Vi que sua consulta foi cancelada.")],
    ])
    first = post(client, "Pode marcar").json()
    conv_id = first["conversation_id"]
    booking_id = first["events"][0]["booking_id"]

    assert client.post(f"/api/admin/bookings/{booking_id}/cancel").status_code == 200
    update = client.get(f"/api/conversations/{conv_id}?after={first['last_message_id']}").json()
    assert update["messages"] == []                       # notes stay inside the clinic

    post(client, "Minha consulta ainda está de pé?", conv_id)
    assert "Aviso do sistema: Agendamento nº" in provider.calls[1]["context"]
    assert "cancelado pela clínica" in provider.calls[1]["context"]


class BlockingProvider:
    """An AI that waits until the test lets it answer."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = []

    def run_turn(self, system, history, context, user_text, tools, execute):
        self.calls.append({"context": context})
        self.started.set()
        assert self.release.wait(10)
        reply = "Resposta da IA."
        return TurnResult(reply, history + [{"role": "user", "content": user_text},
                                            {"role": "assistant", "content": reply}], [])


def test_an_agent_reply_during_an_ai_turn_waits_and_is_not_lost(settings):
    settings.admin_password, settings.secret_key = PASSWORD, "k"
    provider = BlockingProvider()
    client = TestClient(create_app(settings, provider), headers={"X-Requested-With": "admin-panel"})
    client.post("/api/admin/login", json={"password": PASSWORD})
    db = Database(settings.database_path)
    conv_id = db.create_conversation()

    visitor = threading.Thread(target=post, args=(client, "Oi", conv_id))
    visitor.start()
    assert provider.started.wait(10)
    agent = threading.Thread(
        target=client.post, args=(f"/api/admin/conversations/{conv_id}/reply",), kwargs={"json": {"text": "Aqui é a Júlia."}}
    )
    agent.start()
    agent.join(0.3)
    assert agent.is_alive()                     # waits for the AI turn to finish
    provider.release.set()
    visitor.join(10)
    agent.join(10)

    messages = db.list_messages(conv_id)
    assert [m["role"] for m in messages][-2:] == ["note", "agent"]
    conv = db.get_conversation(conv_id)
    assert conv["status"] == "human"
    assert conv["ai_seen_message_id"] < messages[-1]["id"]   # the AI hasn't "seen" the agent's message


@pytest.mark.parametrize("breakage, message_part", [
    (lambda kb: kb.update(payment=["Pix"]), "payment"),
    (lambda kb: kb["payment"]["methods"].append(10), "payment.methods"),
    (lambda kb: kb["clinic"]["dentists"].append(None), "clinic.dentists"),
    (lambda kb: kb["clinic"].update(disclaimer=5), "clinic.disclaimer"),
    (lambda kb: kb["services"][0].update(id=7), "id inválido"),
    (lambda kb: kb["services"][0].update(id=""), "id inválido"),
    (lambda kb: kb["services"][0].update(price=None), "price"),
    (lambda kb: kb["hours"].update(closed_dates=["20261225"]), "AAAA-MM-DD"),
    (lambda kb: kb["hours"]["weekly"].update(monday=[["08:00", "12:00"], ["11:00", "13:00"]]), "sem sobrepor"),
    (lambda kb: kb["hours"]["weekly"].update(munday=[]), "dia desconhecido"),
    (lambda kb: kb["faq"][0].update(answer=["x"]), "answer"),
])
def test_values_that_would_break_the_prompt_are_refused(admin, breakage, message_part):
    client, _ = admin()
    kb = client.get("/api/admin/knowledge").json()
    breakage(kb)
    response = client.put("/api/admin/knowledge", json=kb)
    assert response.status_code == 400
    assert message_part in response.json()["detail"]


def test_extra_fields_survive_a_save(admin):
    client, _ = admin()
    kb = client.get("/api/admin/knowledge").json()
    kb["services"][0]["notes"] = "campo extra"
    kb["extra_section"] = {"a": 1}
    assert client.put("/api/admin/knowledge", json=kb).status_code == 200
    again = client.get("/api/admin/knowledge").json()
    assert again["services"][0]["notes"] == "campo extra"
    assert again["extra_section"] == {"a": 1}


def test_old_chats_are_marked_as_already_seen_by_the_ai(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE conversations (id TEXT PRIMARY KEY, channel TEXT NOT NULL DEFAULT 'web',"
        " external_id TEXT, status TEXT NOT NULL DEFAULT 'bot', llm_history TEXT NOT NULL DEFAULT '[]',"
        " user_message_count INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL,"
        " role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL);"
        "INSERT INTO conversations (id, created_at, updated_at) VALUES ('old', 'x', 'x'), ('empty', 'x', 'x');"
        "INSERT INTO messages (conversation_id, role, content, created_at) VALUES"
        " ('old', 'user', 'oi', 'x'), ('old', 'assistant', 'olá', 'x');"
    )
    conn.close()
    db = Database(path)
    assert db.get_conversation("old")["ai_seen_message_id"] == 2
    assert db.get_conversation("empty")["ai_seen_message_id"] == 0
