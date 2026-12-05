"""Fill a database with example chats, through the app's real code path.

    uv run python scripts/seed_demo.py               # the database set in .env
    uv run python scripts/seed_demo.py --db demo.db  # another database file
    python scripts/seed_demo.py --if-empty           # only if there are no chats yet

The AI's replies follow a fixed script, so no API key is needed and nothing is
spent. Everything else is real: the chat and simulator routes, the tools that
look up free slots and book, the database, and the panel's reply route. The
dates come from the clinic's real free slots, so bookings land on open times.
WhatsApp chats go through the simulator only; nothing is sent to Meta.

The chats are added to whatever is in the database already. If a step fails,
the script stops and the chat it was on stays half done.

The same chats drive the demo video (scripts/make_media.py).
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.knowledge import WEEKDAY_PT, WEEKDAYS, KnowledgeBase  # noqa: E402
from app.llm.base import TurnResult  # noqa: E402
from app.main import create_app  # noqa: E402
from app.scheduling import BookingError, free_slots  # noqa: E402

PANEL_HEADERS = {"X-Requested-With": "admin-panel"}


class DemoProvider:
    """Plays back scripted AI turns, like the project's fake provider, with two
    extras: a reply can quote the last tool result ("nº {booking_id}" is filled
    in after the booking tool runs), and a failed tool is recorded in
    `failures`, so a script never claims a booking that didn't happen."""

    name = "demo"

    def __init__(self, delay: float = 0.0):
        self.turns: list[list[tuple]] = []
        self.failures: list[str] = []
        self.delay = delay  # seconds of "thinking", for the video

    def run_turn(self, *, system, history, context, user_text, tools, execute) -> TurnResult:
        if self.delay:
            time.sleep(self.delay)
        if not self.turns:
            self.failures.append(f"no scripted reply left for {user_text!r}")
            raise RuntimeError(self.failures[-1])
        steps = self.turns.pop(0)
        messages = list(history) + [{"role": "user", "content": f"{context}\n{user_text}"}]
        tool_calls: list[dict[str, Any]] = []
        values: dict[str, Any] = {}
        texts: list[str] = []
        for step in steps:
            if step[0] == "tool":
                _, name, tool_input = step
                outcome = execute(name, tool_input)
                if outcome.is_error:
                    self.failures.append(f"{name} failed: {outcome.content}")
                    raise RuntimeError(self.failures[-1])
                tool_calls.append({"name": name, "input": tool_input, "is_error": False, "result": outcome.content})
                messages.append({"role": "assistant", "content": f"[tool {name}]"})
                messages.append({"role": "user", "content": f"[result] {outcome.content}"})
                try:
                    values.update(json.loads(outcome.content))
                except (ValueError, TypeError):
                    pass
            else:
                text = step[1]
                texts.append(text.format(**values) if "{" in text else text)
        reply = "\n".join(texts)
        messages.append({"role": "assistant", "content": reply})
        return TurnResult(reply=reply, history=messages, tool_calls=tool_calls)


# ---- the example chats ------------------------------------------------------------


@dataclass
class Day:
    day: date
    offered: list[str]  # the times the assistant offers
    pick: str           # the time the patient picks

    @property
    def iso(self) -> str:
        return self.day.isoformat()

    @property
    def weekday(self) -> str:
        """'quinta-feira'"""
        return WEEKDAY_PT[WEEKDAYS[self.day.weekday()]]

    @property
    def short(self) -> str:
        """'quinta', as people say it"""
        return self.weekday.split("-")[0]

    @property
    def label(self) -> str:
        """'quinta-feira, 10/12'"""
        return f"{self.weekday}, {self.day.day:02d}/{self.day.month:02d}"

    def times(self) -> str:
        """'08:00, 09:00 e 10:00'"""
        return ", ".join(self.offered[:-1]) + " e " + self.offered[-1]

    @property
    def spoken(self) -> str:
        """The picked time as people type it: '9h', '14h30'"""
        hour, minute = self.pick.split(":")
        return f"{int(hour)}h" + ("" if minute == "00" else minute)


@dataclass
class Turn:
    user: str
    steps: list[tuple]


@dataclass
class Chat:
    channel: str            # "web" or "whatsapp" (the simulator)
    turns: list[Turn]
    staff_reply: str | None = None


def find_day(settings: Settings, db: Database, kb: KnowledgeBase, service_id: str,
             after: date, afternoon: bool) -> Day:
    """The first weekday after `after` with three free times in the morning
    (on the hour) or in the afternoon (from 14:00)."""
    hours = kb.data["hours"]
    service = next(s for s in kb.data["services"] if s["id"] == service_id)
    now = settings.now()
    day = after
    for _ in range(int(hours["booking_window_days"])):
        day += timedelta(days=1)
        if day.weekday() >= 5:
            continue
        try:
            slots = free_slots(db, hours, day, int(service["duration_minutes"]), now)
        except BookingError:
            continue
        if afternoon:
            times = [s.label for s in slots if 14 <= s.start.hour < 17]
        else:
            times = [s.label for s in slots if s.start.hour < 12 and s.start.minute == 0]
        if len(times) >= 3:
            return Day(day, times[:3], times[1])
    raise SystemExit(f"No free day found for {service_id}. Is the calendar full?")


def plan_days(settings: Settings, db: Database, kb: KnowledgeBase) -> tuple[Day, Day]:
    today = settings.now().date()
    first = find_day(settings, db, kb, "limpeza", today + timedelta(days=1), afternoon=False)
    second = find_day(settings, db, kb, "infantil", first.day, afternoon=True)
    return first, second


def build_chats(first: Day, second: Day) -> dict[str, Chat]:
    """The example chats. Web replies are plain text (the site shows text as
    is); WhatsApp replies may use **bold**, which becomes WhatsApp's *bold*."""
    return {
        "site_booking": Chat("web", [
            Turn(
                f"Oi! Quanto custa uma limpeza? Tem horário na {first.short} de manhã?",
                [("tool", "check_available_slots", {"date": first.iso, "service_id": "limpeza"}),
                 ("text", f"Oi! A limpeza com aplicação de flúor custa R$ 180,00 e leva cerca de 1 hora. "
                          f"Na {first.label}, tenho estes horários de manhã: {first.times()}. "
                          "Algum fica bom para você?")],
            ),
            Turn(
                f"{first.spoken} fica ótimo. Sou Mariana Souza, (11) 90000-1234",
                [("text", "Perfeito! Confere para mim:\n"
                          "• Limpeza e aplicação de flúor\n"
                          f"• {first.label}, às {first.pick}\n"
                          "• Mariana Souza, (11) 90000-1234\n"
                          "Posso confirmar?")],
            ),
            Turn(
                "Pode confirmar!",
                [("tool", "book_appointment", {"patient_name": "Mariana Souza", "phone": "(11) 90000-1234",
                                               "service_id": "limpeza", "date": first.iso, "time": first.pick}),
                 ("text", "Prontinho, Mariana! Sua consulta está marcada (agendamento nº {booking_id}). "
                          "Se precisar cancelar ou remarcar, é só avisar com 24 horas de antecedência. Até lá!")],
            ),
        ]),
        "wa_questions": Chat("whatsapp", [
            Turn(
                "Boa tarde! Vocês aceitam convênio?",
                [("text", "Boa tarde! Aceitamos **Alfa Odonto**, **Beta Saúde Bucal** e **Gama Dental**. "
                          "A cobertura depende do seu plano. No dia, traga a carteirinha e um documento com foto.")],
            ),
            Turn(
                "E tem estacionamento?",
                [("text", "Não temos estacionamento próprio, mas há um estacionamento conveniado na mesma rua, "
                          "no número 98, com 1 hora grátis para pacientes.")],
            ),
        ]),
        "wa_handoff": Chat("whatsapp", [
            Turn(
                "Oi! Vocês fazem implante? Queria um orçamento",
                [("text", "Oi! No momento a clínica não faz implantes. Na **consulta de avaliação** (R$ 120,00), "
                          "a dentista examina e pode indicar um especialista de confiança. Quer marcar uma avaliação?")],
            ),
            Turn(
                "Prefiro falar com alguém da clínica",
                [("tool", "handoff_to_human", {"reason": "Quer orçamento de implante e prefere falar com uma pessoa."}),
                 ("text", "Claro! Já chamei uma pessoa da nossa equipe. Ela continua a conversa por aqui.")],
            ),
        ], staff_reply="Oi! Aqui é a Júlia, da recepção. Posso te passar o contato do especialista em implantes "
                       "que indicamos. Quer que eu mande aqui?"),
        "site_handoff": Chat("web", [
            Turn(
                "Fui cobrado duas vezes no cartão na minha última consulta",
                [("tool", "handoff_to_human", {"reason": "Cobrança em dobro no cartão na última consulta."}),
                 ("text", "Sinto muito pelo transtorno! Isso precisa ser visto pela nossa equipe. "
                          "Já chamei um atendente, que continua a conversa por aqui.")],
            ),
        ]),
        "wa_booking": Chat("whatsapp", [
            Turn(
                "Oi! Queria marcar uma consulta para o meu filho de 6 anos",
                [("tool", "check_available_slots", {"date": second.iso, "service_id": "infantil"}),
                 ("text", "Oi! Para crianças temos a **consulta infantil** (odontopediatria): R$ 120,00, "
                          f"cerca de 30 minutos. Na {second.label}, tenho {second.times()}. Qual prefere?")],
            ),
            Turn(
                f"Às {second.spoken}. Ana Clara Ribeiro, 11 90000-5678",
                [("text", "Ótimo! Confere para mim:\n"
                          "• Consulta infantil\n"
                          f"• {second.label}, às {second.pick}\n"
                          "• Ana Clara Ribeiro, (11) 90000-5678\n"
                          "Posso marcar?")],
            ),
            Turn(
                "Isso, pode marcar",
                [("tool", "book_appointment", {"patient_name": "Ana Clara Ribeiro", "phone": "11 90000-5678",
                                               "service_id": "infantil", "date": second.iso, "time": second.pick}),
                 ("text", "Agendado! Consulta nº {booking_id}. Traga a carteirinha do convênio, se tiver. "
                          "Para cancelar ou remarcar, avise com 24 horas de antecedência.")],
            ),
        ]),
    }


# ---- running them -----------------------------------------------------------------


def demo_settings(database_path: Path | None = None) -> Settings:
    """The .env settings, with what the example chats need. The panel password
    is random and only lives in this process."""
    settings = Settings.from_env()
    if database_path is not None:
        settings.database_path = database_path
    settings.admin_password = secrets.token_urlsafe(24)
    settings.secret_key = secrets.token_urlsafe(32)
    settings.whatsapp_simulator = True
    # Only the simulator: no webhook, and never send anything to Meta.
    settings.whatsapp_verify_token = settings.whatsapp_app_secret = settings.whatsapp_access_token = ""
    return settings


def run_chat(client: TestClient, provider: DemoProvider, chat: Chat) -> str:
    """Send one example chat through the API; returns its conversation id."""
    conv_id: str | None = None
    session = secrets.token_hex(16)
    for turn in chat.turns:
        provider.turns.append(turn.steps)
        if chat.channel == "web":
            response = client.post("/api/chat", json={"message": turn.user, "conversation_id": conv_id})
        else:
            response = client.post("/api/whatsapp-demo/messages", json={"session": session, "message": turn.user})
        response.raise_for_status()
        conv_id = response.json()["conversation_id"]
        if provider.failures:
            raise SystemExit(f"Example chat failed: {provider.failures[-1]}")
        if provider.turns:
            raise SystemExit(f"The assistant didn't ask the AI (a limit?): {response.json()}")
    if chat.staff_reply:
        client.post(f"/api/admin/conversations/{conv_id}/reply", json={"text": chat.staff_reply}).raise_for_status()
    assert conv_id is not None
    return conv_id


def seed(settings: Settings, provider: DemoProvider, names: list[str] | None = None) -> dict[str, str]:
    """Run the example chats (all, or the ones named); returns name -> conversation id."""
    app = create_app(settings, provider)
    first, second = plan_days(settings, app.state.db, app.state.kb)
    chats = build_chats(first, second)
    done: dict[str, str] = {}
    # An https address, so the login cookie comes back even when ADMIN_COOKIE_SECURE=true.
    with TestClient(app, base_url="https://testserver", headers=PANEL_HEADERS) as client:
        client.post("/api/admin/login", json={"password": settings.admin_password}).raise_for_status()
        for name in names or list(chats):
            done[name] = run_chat(client, provider, chats[name])
    return done


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", type=Path, help="database file (default: DATABASE_PATH from .env)")
    parser.add_argument("--if-empty", action="store_true",
                        help="do nothing if the database already has chats (for a server's start-up)")
    args = parser.parse_args()

    settings = demo_settings(args.db.resolve() if args.db else None)
    if args.if_empty and Database(settings.database_path).list_conversations(limit=1):
        print("The database already has chats; no examples added.")
        return
    # Today's demo traffic, or an earlier run, shouldn't stop the examples.
    settings.daily_message_limit = settings.daily_messages_per_ip = 100_000
    settings.max_bookings_per_phone = settings.max_bookings_per_conversation = 100_000
    print(f"Adding example chats to {settings.database_path}")
    done = seed(settings, DemoProvider())
    print(f"Added {len(done)} example chats.")


if __name__ == "__main__":
    main()
