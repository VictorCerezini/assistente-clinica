"""WhatsApp channel: webhook checks, replies, chats per number, the panel and the simulator."""

import hashlib
import hmac
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.llm.fake import ScriptedProvider
from app.main import create_app
from app.whatsapp import (
    MEDIA_REPLY,
    WINDOW_CLOSED_TEXT,
    CloudAPISender,
    WhatsAppError,
    parse_webhook,
    sim_number,
    split_text,
    to_whatsapp_text,
)

SECRET = "app-secret"
VERIFY = "verify-me"
PHONE_ID = "123456"
PATIENT = "5511988887777"
PASSWORD = "test-admin-password"


class FakeSender:
    def __init__(self):
        self.sent = []
        self.read = []
        self.fail_with = None

    def send_text(self, to, body):
        if self.fail_with:
            raise WhatsAppError(self.fail_with)
        self.sent.append((to, body))

    def mark_read(self, message_id):
        self.read.append(message_id)


@pytest.fixture
def wa(settings):
    """Build a client with WhatsApp turned on, a scripted AI and a fake sender."""

    def _make(turns=None, **overrides):
        settings.whatsapp_verify_token = VERIFY
        settings.whatsapp_app_secret = SECRET
        settings.whatsapp_phone_number_id = PHONE_ID
        settings.admin_password = PASSWORD
        settings.secret_key = "k"
        for key, value in overrides.items():
            setattr(settings, key, value)
        provider, sender = ScriptedProvider(turns), FakeSender()
        client = TestClient(create_app(settings, provider, sender), headers={"X-Requested-With": "admin-panel"})
        return client, provider, sender

    return _make


def webhook(*messages, phone_id=PHONE_ID, statuses=None):
    value = {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "551130000000", "phone_number_id": phone_id},
        "contacts": [{"profile": {"name": "Maria"}, "wa_id": PATIENT}],
        "messages": list(messages),
    }
    if statuses is not None:
        value = {"messaging_product": "whatsapp", "metadata": value["metadata"], "statuses": statuses}
    return {"object": "whatsapp_business_account",
            "entry": [{"id": "WABA", "changes": [{"field": "messages", "value": value}]}]}


def text_message(body, message_id="wamid.1", sender=PATIENT):
    return {"from": sender, "id": message_id, "timestamp": "1764849600", "type": "text", "text": {"body": body}}


def deliver(client, payload, secret=SECRET):
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/webhooks/whatsapp", content=body,
                       headers={"X-Hub-Signature-256": signature, "Content-Type": "application/json"})


# ---- webhook checks ---------------------------------------------------------------

def test_meta_can_verify_the_webhook(wa):
    client, _, _ = wa()
    ok = client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    wrong = client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "42"})
    assert wrong.status_code == 403


def test_webhook_is_off_without_settings(make_client):
    client, _ = make_client()
    assert client.get("/webhooks/whatsapp").status_code == 404
    assert client.post("/webhooks/whatsapp", content=b"{}").status_code == 404


def test_unsigned_or_badly_signed_calls_are_refused(wa):
    client, provider, sender = wa([[("text", "Oi!")]])
    payload = webhook(text_message("Oi"))
    assert client.post("/webhooks/whatsapp", json=payload).status_code == 401
    assert deliver(client, payload, secret="wrong").status_code == 401
    assert provider.calls == [] and sender.sent == []


def test_bad_json_with_a_good_signature_is_a_400(wa):
    client, _, _ = wa()
    body = b"not json"
    signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    response = client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": signature})
    assert response.status_code == 400


# ---- replies --------------------------------------------------------------------------

def test_a_text_message_gets_an_ai_reply(wa, settings):
    client, provider, sender = wa([[("text", "Oi, Maria! Como posso ajudar?")]])
    assert deliver(client, webhook(text_message("Oi"))).status_code == 200

    assert sender.read == ["wamid.1"]                      # blue ticks + "typing..."
    assert sender.sent == [(PATIENT, "Oi, Maria! Como posso ajudar?")]
    context = provider.calls[0]["context"]
    assert f"+{PATIENT}" in context and "Maria" in context
    conv = Database(settings.database_path).latest_conversation("whatsapp", PATIENT)
    assert conv["channel"] == "whatsapp"
    assert [m["role"] for m in Database(settings.database_path).list_messages(conv["id"])] == ["user", "assistant"]


def test_a_repeated_delivery_is_handled_once(wa):
    client, provider, sender = wa([[("text", "Oi!")], [("text", "De novo?")]])
    deliver(client, webhook(text_message("Oi")))
    deliver(client, webhook(text_message("Oi")))
    assert len(provider.calls) == 1 and len(sender.sent) == 1


def test_statuses_and_other_numbers_are_ignored(wa):
    client, provider, sender = wa([[("text", "Oi!")]])
    deliver(client, webhook(statuses=[{"id": "wamid.9", "status": "delivered", "recipient_id": PATIENT}]))
    deliver(client, webhook(text_message("Oi"), phone_id="999"))
    assert provider.calls == [] and sender.sent == []


def test_the_chat_continues_then_starts_fresh_after_quiet_hours(wa, settings):
    client, provider, _ = wa([[("text", "Oi!")], [("text", "Claro.")], [("text", "Olá de novo!")]])
    deliver(client, webhook(text_message("Oi", "wamid.1")))
    deliver(client, webhook(text_message("E amanhã?", "wamid.2")))
    db = Database(settings.database_path)
    first = db.latest_conversation("whatsapp", PATIENT)
    assert first["user_message_count"] == 2
    assert len(provider.calls[1]["history"]) > 0           # same chat, history carried on

    with sqlite3.connect(settings.database_path) as conn:
        conn.execute("UPDATE conversations SET updated_at = '2020-01-01T00:00:00+00:00'")
    deliver(client, webhook(text_message("Bom dia", "wamid.3")))
    assert db.latest_conversation("whatsapp", PATIENT)["id"] != first["id"]
    assert provider.calls[2]["history"] == []


def test_a_chat_with_a_person_stays_with_the_person(wa, settings):
    client, provider, sender = wa([[("tool", "handoff_to_human", {"reason": "Quer uma pessoa"}), ("text", "Vou chamar alguém.")]])
    deliver(client, webhook(text_message("Quero falar com uma pessoa", "wamid.1")))
    a_day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    with sqlite3.connect(settings.database_path) as conn:   # quiet longer than a chat with the AI may be
        conn.execute("UPDATE conversations SET updated_at = ?", (a_day_ago,))
    deliver(client, webhook(text_message("Alô?", "wamid.2")))

    assert len(provider.calls) == 1                        # the AI stayed quiet
    assert len(sender.sent) == 1                           # nothing automatic sent
    conv = Database(settings.database_path).latest_conversation("whatsapp", PATIENT)
    assert conv["user_message_count"] == 2


def test_media_gets_a_polite_text_only_reply(wa):
    client, provider, sender = wa()
    audio = {"from": PATIENT, "id": "wamid.a", "timestamp": "1", "type": "audio", "audio": {"id": "media1"}}
    deliver(client, webhook(audio))
    assert sender.sent == [(PATIENT, MEDIA_REPLY)]
    assert provider.calls == []


def test_button_replies_count_as_text(wa):
    client, provider, _ = wa([[("text", "Ótimo!")]])
    button = {"from": PATIENT, "id": "wamid.b", "timestamp": "1", "type": "interactive",
              "interactive": {"type": "button_reply", "button_reply": {"id": "yes", "title": "Sim, pode marcar"}}}
    deliver(client, webhook(button))
    assert provider.calls[0]["user_text"] == "Sim, pode marcar"


def test_a_failed_send_is_noted_for_the_staff(wa, settings):
    client, _, sender = wa([[("text", "Oi!")]])
    sender.fail_with = "A API do WhatsApp recusou o envio (código 190): token expirado"
    deliver(client, webhook(text_message("Oi")))
    db = Database(settings.database_path)
    messages = db.list_messages(db.latest_conversation("whatsapp", PATIENT)["id"])
    assert messages[-1]["role"] == "note" and "token expirado" in messages[-1]["content"]


def test_each_number_has_its_own_daily_limit(wa):
    client, provider, sender = wa([[("text", "Oi!")]], daily_messages_per_ip=1)
    deliver(client, webhook(text_message("Oi", "wamid.1")))
    deliver(client, webhook(text_message("Oi de novo", "wamid.2")))
    assert len(provider.calls) == 1
    assert "limite" in sender.sent[-1][1]


def test_formatting_and_long_replies():
    assert to_whatsapp_text("## Preços\nA **limpeza** custa R$ 180,00.") == "Preços\nA *limpeza* custa R$ 180,00."
    long_text = "\n\n".join(["parágrafo " * 60] * 20)
    parts = split_text(long_text)
    assert len(parts) > 1 and all(len(p) <= 4096 for p in parts)
    assert "".join(p.replace(" ", "").replace("\n", "") for p in parts) == long_text.replace(" ", "").replace("\n", "")


@pytest.mark.parametrize("payload", [
    None, [], "x", {"object": "page"}, {"object": "whatsapp_business_account", "entry": "x"},
    {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": None}]}]},
    webhook({"from": "not-a-number", "id": "w", "type": "text", "text": {"body": "oi"}}),
    webhook({"from": PATIENT, "type": "text", "text": {"body": "oi"}}),
    webhook({"from": PATIENT, "id": "w", "type": "text", "text": {"body": 5}}),
])
def test_odd_payloads_are_skipped_quietly(payload):
    found = parse_webhook(payload)
    assert all(m.text == "" for m in found)


# ---- the panel ------------------------------------------------------------------------

def test_a_staff_reply_goes_out_over_whatsapp(wa, settings):
    client, _, sender = wa([[("text", "Oi!")]])
    deliver(client, webhook(text_message("Oi")))
    client.post("/api/admin/login", json={"password": PASSWORD})
    conv_id = Database(settings.database_path).latest_conversation("whatsapp", PATIENT)["id"]

    detail = client.get(f"/api/admin/conversations/{conv_id}").json()
    assert detail["contact"] == f"+{PATIENT}"
    assert client.post(f"/api/admin/conversations/{conv_id}/reply", json={"text": "Aqui é a **Júlia**."}).status_code == 200
    assert sender.sent[-1] == (PATIENT, "Aqui é a *Júlia*.")


def test_a_staff_reply_that_whatsapp_refuses_is_not_stored(wa, settings):
    client, _, sender = wa([[("text", "Oi!")]])
    deliver(client, webhook(text_message("Oi")))
    client.post("/api/admin/login", json={"password": PASSWORD})
    db = Database(settings.database_path)
    conv_id = db.latest_conversation("whatsapp", PATIENT)["id"]

    sender.fail_with = WINDOW_CLOSED_TEXT
    response = client.post(f"/api/admin/conversations/{conv_id}/reply", json={"text": "Oi de novo"})
    assert response.status_code == 502
    assert response.json()["detail"] == WINDOW_CLOSED_TEXT
    assert "agent" not in [m["role"] for m in db.list_messages(conv_id)]
    assert db.get_conversation(conv_id)["status"] == "bot"       # nothing changed


def test_a_web_chat_reply_doesnt_touch_whatsapp(wa):
    client, _, sender = wa([[("text", "Oi!")]])
    conv_id = client.post("/api/chat", json={"message": "Oi"}).json()["conversation_id"]
    client.post("/api/admin/login", json={"password": PASSWORD})
    assert client.post(f"/api/admin/conversations/{conv_id}/reply", json={"text": "Olá"}).status_code == 200
    assert sender.sent == []


# ---- the simulator ----------------------------------------------------------------------

SESSION = "0123456789abcdef0123456789abcdef"
OTHER_SESSION = "fedcba9876543210fedcba9876543210"


def sim(client, text, session=SESSION):
    return client.post("/api/whatsapp-demo/messages", json={"session": session, "message": text})


def test_simulator_is_off_by_default(wa):
    client, _, _ = wa()
    assert client.get("/whatsapp").status_code == 404
    assert sim(client, "Oi").status_code == 404
    assert client.get("/api/clinic").json()["features"]["whatsapp_demo"] is False


def test_simulator_runs_the_whatsapp_path_without_sending(wa, settings):
    client, provider, sender = wa([[("text", "Oi! **Bem-vinda.**")]], whatsapp_simulator=True)
    assert client.get("/whatsapp").status_code == 200
    response = sim(client, "Oi").json()

    assert response["replies"] == ["Oi! *Bem-vinda.*"]
    assert response["number"] == sim_number(SESSION)
    assert sender.sent == []                                   # nothing went to Meta
    assert "(simulação)" in provider.calls[0]["context"]
    assert f"+{sim_number(SESSION)}" in provider.calls[0]["context"]

    client.post("/api/admin/login", json={"password": PASSWORD})
    detail = client.get(f"/api/admin/conversations/{response['conversation_id']}").json()
    assert detail["contact"] == f"+{sim_number(SESSION)} (simulação)"
    client.post(f"/api/admin/conversations/{response['conversation_id']}/reply", json={"text": "Oi, aqui é a Júlia."})
    assert sender.sent == []                                   # a simulated chat never reaches Meta


def test_simulator_chats_are_private_to_their_session(wa):
    client, _, _ = wa([[("text", "Oi!")], [("text", "Olá!")]], whatsapp_simulator=True)
    mine = sim(client, "Oi").json()["conversation_id"]
    theirs = sim(client, "Oi", session=OTHER_SESSION).json()["conversation_id"]
    assert mine != theirs


def test_simulator_shares_the_visitor_limit_with_the_web_chat(wa):
    client, provider, _ = wa([[("text", "Oi!")]], whatsapp_simulator=True, daily_messages_per_ip=1)
    client.post("/api/chat", json={"message": "Oi"})
    response = sim(client, "Oi").json()
    assert len(provider.calls) == 1
    assert "limite" in response["replies"][0]


@pytest.mark.parametrize("session", ["abc", "5500912345678", "G" * 32, SESSION.upper()])
def test_simulator_rejects_bad_sessions(wa, session):
    client, _, _ = wa(whatsapp_simulator=True)
    assert sim(client, "Oi", session=session).status_code == 422


# ---- review fixes ---------------------------------------------------------------------------

def image(message_id="wamid.img"):
    return {"from": PATIENT, "id": message_id, "timestamp": "1", "type": "image", "image": {"id": "m1"}}


def make_human(client, settings):
    deliver(client, webhook(text_message("Quero falar com uma pessoa", "wamid.h")))
    db = Database(settings.database_path)
    conv = db.latest_conversation("whatsapp", PATIENT)
    db.set_status(conv["id"], "human")
    return db, conv["id"]


def test_media_in_a_chat_with_a_person_only_tells_the_person(wa, settings):
    client, _, sender = wa([[("text", "Oi!")]])
    db, conv_id = make_human(client, settings)
    sent_before = len(sender.sent)
    deliver(client, webhook(image()))
    assert len(sender.sent) == sent_before                  # the bot stayed quiet
    assert "image" in db.list_messages(conv_id)[-1]["content"]


def test_reactions_are_ignored(wa):
    client, provider, sender = wa()
    reaction = {"from": PATIENT, "id": "wamid.r", "timestamp": "1", "type": "reaction",
                "reaction": {"message_id": "wamid.out", "emoji": "👍"}}
    deliver(client, webhook(reaction))
    assert sender.sent == [] and provider.calls == []


def test_the_text_only_reply_is_not_repeated_for_every_picture(wa):
    client, _, sender = wa()
    deliver(client, webhook(image("wamid.i1")))
    deliver(client, webhook(image("wamid.i2")))
    assert sender.sent == [(PATIENT, MEDIA_REPLY)]


def test_a_chat_with_a_person_at_the_cap_still_reaches_the_person(wa, settings):
    client, provider, sender = wa([[("text", "Oi!")]], max_messages_per_conversation=1)
    db, conv_id = make_human(client, settings)
    deliver(client, webhook(text_message("Ainda estou aqui", "wamid.x")))
    assert db.list_messages(conv_id)[-1]["content"] == "Ainda estou aqui"
    assert not any("Nova conversa" in body for _, body in sender.sent)


def test_a_chat_left_with_a_person_for_days_is_closed(wa, settings):
    client, provider, sender = wa([[("text", "Oi!")], [("text", "Olá de novo!")]])
    db, old_id = make_human(client, settings)
    with sqlite3.connect(settings.database_path) as conn:
        conn.execute("UPDATE conversations SET updated_at = '2020-01-01T00:00:00+00:00'")
    deliver(client, webhook(text_message("Oi, sumiram?", "wamid.late")))

    new = db.latest_conversation("whatsapp", PATIENT)
    assert new["id"] != old_id and new["status"] == "bot"
    assert db.get_conversation(old_id)["status"] == "bot"
    assert "Conversa encerrada" in db.list_messages(old_id)[-1]["content"]
    assert sender.sent[-1] == (PATIENT, "Olá de novo!")


def test_a_failed_staff_reply_changes_nothing(wa, settings):
    client, _, sender = wa([[("tool", "handoff_to_human", {"reason": "Quer uma pessoa"}), ("text", "Vou chamar.")]])
    deliver(client, webhook(text_message("Quero uma pessoa")))
    client.post("/api/admin/login", json={"password": PASSWORD})
    db = Database(settings.database_path)
    conv = db.latest_conversation("whatsapp", PATIENT)
    db.set_status(conv["id"], "bot")                         # as if a person had handed it back

    sender.fail_with = WINDOW_CLOSED_TEXT
    assert client.post(f"/api/admin/conversations/{conv['id']}/reply", json={"text": "Oi"}).status_code == 502
    assert db.get_conversation(conv["id"])["status"] == "bot"
    assert len(db.list_handoffs("open")) == 1                # still waiting for a person


def test_a_staff_reply_without_whatsapp_sending_set_up_is_refused(settings):
    settings.whatsapp_verify_token, settings.whatsapp_app_secret = VERIFY, SECRET
    settings.admin_password, settings.secret_key = PASSWORD, "k"
    client = TestClient(create_app(settings, ScriptedProvider([[("text", "Oi!")]])),
                        headers={"X-Requested-With": "admin-panel"})
    deliver(client, webhook(text_message("Oi")))
    client.post("/api/admin/login", json={"password": PASSWORD})
    conv_id = Database(settings.database_path).latest_conversation("whatsapp", PATIENT)["id"]
    response = client.post(f"/api/admin/conversations/{conv_id}/reply", json={"text": "Olá"})
    assert response.status_code == 502
    assert "não está configurado" in response.json()["detail"]


def test_a_crash_after_claiming_lets_a_redelivery_try_again(wa):
    client, provider, sender = wa([[("text", "Oi!")], [("text", "Oi de novo!")]])

    def broken(to, body):
        raise RuntimeError("bug")

    sender.send_text = broken
    deliver(client, webhook(text_message("Oi")))             # logged, not raised
    del sender.send_text                                     # back to the working method
    deliver(client, webhook(text_message("Oi")))             # Meta redelivers the same id
    assert sender.sent == [(PATIENT, "Oi de novo!")]


def test_a_huge_chunked_body_is_refused(wa):
    client, _, _ = wa()
    chunks = iter([b"x" * 600_000, b"x" * 600_000])
    assert client.post("/webhooks/whatsapp", content=chunks).status_code == 413


def test_a_failed_delivery_report_is_noted(wa, settings):
    client, _, _ = wa([[("text", "Oi!")]])
    deliver(client, webhook(text_message("Oi")))
    failed = {"id": "wamid.out", "status": "failed", "recipient_id": PATIENT,
              "errors": [{"code": 131047, "title": "Re-engagement message"}]}
    deliver(client, webhook(statuses=[failed]))
    db = Database(settings.database_path)
    last = db.list_messages(db.latest_conversation("whatsapp", PATIENT)["id"])[-1]
    assert last["role"] == "note" and "24 horas" in last["content"]


def test_one_number_cant_queue_up_without_limit(wa):
    client, provider, sender = wa([[("text", "Oi!")]])
    channel = client.app.state.whatsapp
    channel._pending[PATIENT] = 8
    deliver(client, webhook(text_message("Oi")))
    assert provider.calls == [] and sender.sent == []


# ---- sending through the Cloud API ----------------------------------------------------------

def make_sender(handler):
    settings = Settings(whatsapp_access_token="token", whatsapp_phone_number_id=PHONE_ID)
    return CloudAPISender(settings, httpx.Client(transport=httpx.MockTransport(handler)))


def test_cloud_api_request_shape():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"messages": [{"id": "wamid.out"}]})

    sender = make_sender(handler)
    sender.send_text(PATIENT, "Olá")
    sender.mark_read("wamid.in")
    assert str(seen[0].url) == f"https://graph.facebook.com/v25.0/{PHONE_ID}/messages"
    assert seen[0].headers["authorization"] == "Bearer token"
    assert json.loads(seen[0].content) == {
        "messaging_product": "whatsapp", "recipient_type": "individual", "to": PATIENT,
        "type": "text", "text": {"preview_url": False, "body": "Olá"},
    }
    assert json.loads(seen[1].content)["typing_indicator"] == {"type": "text"}


def test_cloud_api_errors_become_clear_messages():
    closed = make_sender(lambda r: httpx.Response(400, json={"error": {"code": 131047, "message": "Re-engagement message"}}))
    with pytest.raises(WhatsAppError, match="24 horas"):
        closed.send_text(PATIENT, "Oi")

    other = make_sender(lambda r: httpx.Response(401, json={"error": {"code": 190, "message": "Invalid OAuth access token"}}))
    with pytest.raises(WhatsAppError, match="código 190"):
        other.send_text(PATIENT, "Oi")

    def offline(request):
        raise httpx.ConnectError("no network")

    with pytest.raises(WhatsAppError, match="Sem conexão"):
        make_sender(offline).send_text(PATIENT, "Oi")
