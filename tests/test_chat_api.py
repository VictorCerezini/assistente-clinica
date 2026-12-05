BOOKING_INPUT = {
    "patient_name": "Maria Souza",
    "phone": "11988887777",
    "service_id": "limpeza",
    "date": "2026-12-07",
    "time": "14:00",
}


def post(client, message, conversation_id=None):
    return client.post("/api/chat", json={"conversation_id": conversation_id, "message": message})


def test_page_and_clinic_info(make_client):
    client, _ = make_client()
    page = client.get("/")
    assert page.status_code == 200
    assert "Vila Aurora" in page.text
    info = client.get("/api/clinic").json()
    assert any(s["id"] == "limpeza" for s in info["services"])
    assert client.get("/api/health").json()["status"] == "ok"


def test_first_message_creates_a_conversation_and_history_carries_over(make_client):
    client, provider = make_client([[("text", "Olá! Como posso ajudar?")], [("text", "Claro.")]])
    first = post(client, "Oi").json()
    assert first["reply"] == "Olá! Como posso ajudar?"
    assert first["status"] == "bot"
    conv_id = first["conversation_id"]

    second = post(client, "Quero agendar", conv_id).json()
    assert second["conversation_id"] == conv_id
    # The second AI turn received the first exchange as history.
    assert provider.calls[1]["history"][-1] == {"role": "assistant", "content": "Olá! Como posso ajudar?"}


def test_date_goes_in_the_message_not_the_system_prompt(make_client):
    client, provider = make_client([[("text", "Oi!")]])
    post(client, "Oi")
    call = provider.calls[0]
    assert "04/12/2026" in call["context"]
    assert "sexta-feira" in call["context"]
    assert "04/12/2026" not in call["system"]
    assert "Clínica Odontológica Vila Aurora" in call["system"]
    assert "Alfa Odonto" in call["system"]


def test_booking_flow_returns_an_event_and_saves_notes(make_client, settings):
    client, _ = make_client([[
        ("tool", "check_available_slots", {"date": "2026-12-07", "service_id": "limpeza"}),
        ("tool", "book_appointment", BOOKING_INPUT),
        ("text", "Pronto, Maria! Sua limpeza está marcada."),
    ]])
    data = post(client, "Sim, pode confirmar").json()
    assert data["events"][0]["type"] == "booking"
    assert data["events"][0]["time"] == "14:00"

    conv = client.get(f"/api/conversations/{data['conversation_id']}").json()
    roles = [m["role"] for m in conv["messages"]]
    assert roles == ["user", "assistant"]          # notes are hidden from the widget

    from app.db import Database
    db = Database(settings.database_path)
    assert len(db.list_bookings()) == 1


def test_handoff_stops_the_ai_for_that_conversation(make_client):
    client, provider = make_client([[
        ("tool", "handoff_to_human", {"reason": "Paciente pediu uma pessoa"}),
        ("text", "Certo, vou chamar um atendente."),
    ]])
    first = post(client, "Quero falar com uma pessoa").json()
    assert first["status"] == "human"

    second = post(client, "Oi, alguém aí?", first["conversation_id"]).json()
    assert second["reply"] is None
    assert second["status"] == "human"
    assert len(provider.calls) == 1                 # the AI was not called again


def test_empty_and_too_long_messages_are_refused(make_client):
    client, provider = make_client(max_message_chars=20)
    assert post(client, "   ").status_code == 400
    response = post(client, "x" * 21)
    assert response.status_code == 400
    assert "20 caracteres" in response.json()["detail"]
    assert provider.calls == []


def test_conversation_message_limit(make_client):
    client, provider = make_client(max_messages_per_conversation=2)
    conv_id = post(client, "1").json()["conversation_id"]
    post(client, "2", conv_id)
    third = post(client, "3", conv_id).json()
    assert "limite" in third["reply"]
    assert len(provider.calls) == 2


def test_daily_limit_per_visitor(make_client):
    client, provider = make_client(daily_messages_per_ip=2)
    post(client, "1")
    post(client, "2")
    third = post(client, "3").json()
    assert "limite de mensagens de hoje" in third["reply"]
    assert len(provider.calls) == 2


def test_global_daily_limit(make_client):
    client, provider = make_client(daily_message_limit=1)
    post(client, "1")
    second = post(client, "2").json()
    assert "atingiu o limite" in second["reply"]
    assert len(provider.calls) == 1


def test_ai_failure_gives_a_friendly_reply_and_keeps_old_history(make_client, settings):
    client, _ = make_client([[("text", "Oi!")], [("error",)]])
    conv_id = post(client, "Oi").json()["conversation_id"]
    failed = post(client, "Tudo bem?", conv_id).json()
    assert "problema" in failed["reply"]

    from app.db import Database
    history = Database(settings.database_path).get_conversation(conv_id)["llm_history"]
    assert history[-1] == {"role": "assistant", "content": "Oi!"}


def test_ai_failure_after_a_booking_keeps_the_booking_in_history(make_client, settings):
    client, _ = make_client([[("tool", "book_appointment", BOOKING_INPUT), ("error",)]])
    data = post(client, "Pode confirmar").json()
    assert "Agendamento confirmado" in data["reply"]
    assert data["events"][0]["type"] == "booking"

    from app.db import Database
    history = Database(settings.database_path).get_conversation(data["conversation_id"])["llm_history"]
    assert "confirmed" in history[-1]["content"]


def test_unknown_conversation_id_starts_a_new_one(make_client):
    client, _ = make_client([[("text", "Oi!")]])
    data = post(client, "Oi", "does-not-exist").json()
    assert data["conversation_id"] != "does-not-exist"
    assert client.get("/api/conversations/does-not-exist").status_code == 404
