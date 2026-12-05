"""The actions the assistant can take: check free times, book, hand off to a human.

Tool specs are provider-neutral JSON Schema; each LLM provider converts them to
its own format. Results are short JSON strings the model reads.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from .config import Settings
from .db import Database, SlotTaken
from .knowledge import WEEKDAY_PT, WEEKDAYS, KnowledgeBase
from .scheduling import FMT, BookingError, free_slots, parse_date, parse_time, validate_booking_time

log = logging.getLogger(__name__)

@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class ToolOutcome:
    content: str
    is_error: bool = False


def _schema(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


TOOL_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="check_available_slots",
        description=(
            "Lista os horários livres da clínica em uma data para um serviço. "
            "Use sempre antes de sugerir ou confirmar um horário. "
            "Se a data não tiver horários, a resposta traz os próximos dias com vagas."
        ),
        input_schema=_schema({
            "date": {"type": "string", "description": "Data no formato AAAA-MM-DD."},
            "service_id": {"type": "string", "description": "id do serviço, como está na base de conhecimento."},
        }),
    ),
    ToolSpec(
        name="book_appointment",
        description=(
            "Agenda uma consulta. Só chame depois que o paciente confirmou nome, telefone, "
            "serviço, data e horário, e depois de conferir o horário com check_available_slots."
        ),
        input_schema=_schema({
            "patient_name": {"type": "string", "description": "Nome completo do paciente."},
            "phone": {"type": "string", "description": "Telefone com DDD."},
            "service_id": {"type": "string", "description": "id do serviço."},
            "date": {"type": "string", "description": "Data no formato AAAA-MM-DD."},
            "time": {"type": "string", "description": "Horário de início no formato HH:MM."},
        }),
    ),
    ToolSpec(
        name="handoff_to_human",
        description=(
            "Passa a conversa para um atendente humano. Use quando o paciente pedir, "
            "quando a pergunta não estiver na base de conhecimento e ele quiser uma resposta, "
            "ou quando houver reclamação, problema com pagamento ou caso delicado."
        ),
        input_schema=_schema({
            "reason": {"type": "string", "description": "Resumo curto do motivo, para o atendente."},
        }),
    ),
]


@dataclass
class ToolContext:
    """Everything a tool call needs, for one conversation turn."""

    db: Database
    kb: KnowledgeBase
    settings: Settings
    conversation_id: str
    events: list[dict[str, Any]] = field(default_factory=list)

    def execute(self, name: str, tool_input: dict[str, Any]) -> ToolOutcome:
        handler = _HANDLERS.get(name)
        if handler is None:
            return ToolOutcome(f"Ferramenta desconhecida: {name}", is_error=True)
        try:
            args = {k: str(v) for k, v in tool_input.items()}
            return handler(self, **args)
        except BookingError as exc:
            return ToolOutcome(str(exc), is_error=True)
        except TypeError:
            return ToolOutcome(f"Parâmetros inválidos para {name}.", is_error=True)
        except Exception:
            # Never let a tool crash the turn: the model gets an error result and
            # the history stays valid (every tool call has a result).
            log.exception("Tool %s failed", name)
            return ToolOutcome(
                "Erro interno ao executar a ação. Peça desculpas e ofereça um atendente.",
                is_error=True,
            )


def _get_service(ctx: ToolContext, service_id: str) -> dict[str, Any]:
    service = ctx.kb.service(service_id.strip())
    if service is None:
        valid = ", ".join(ctx.kb.service_ids())
        raise BookingError(f"Serviço '{service_id}' não existe. ids válidos: {valid}.")
    return service


def _check_available_slots(ctx: ToolContext, date: str, service_id: str) -> ToolOutcome:
    service = _get_service(ctx, service_id)
    hours = ctx.kb.data["hours"]
    now = ctx.settings.now()
    day = parse_date(date)
    slots = free_slots(ctx.db, hours, day, int(service["duration_minutes"]), now)
    result: dict[str, Any] = {
        "date": day.isoformat(),
        "weekday": WEEKDAY_PT[WEEKDAYS[day.weekday()]],
        "service": service["name"],
        "duration_minutes": service["duration_minutes"],
        "free_times": [s.label for s in slots],
    }
    if not slots:
        # Look ahead so the assistant can offer alternatives in the same reply.
        suggestions = []
        last_day = now.date() + timedelta(days=int(hours["booking_window_days"]))
        probe = day + timedelta(days=1)
        while probe <= last_day and len(suggestions) < 3:
            probe_slots = free_slots(ctx.db, hours, probe, int(service["duration_minutes"]), now)
            if probe_slots:
                suggestions.append({
                    "date": probe.isoformat(),
                    "weekday": WEEKDAY_PT[WEEKDAYS[probe.weekday()]],
                    "first_free_times": [s.label for s in probe_slots[:4]],
                })
            probe += timedelta(days=1)
        result["next_days_with_free_times"] = suggestions
    return ToolOutcome(json.dumps(result, ensure_ascii=False))


_PHONE_DIGITS = re.compile(r"\D")


def _book_appointment(
    ctx: ToolContext, patient_name: str, phone: str, service_id: str, date: str, time: str
) -> ToolOutcome:
    name = " ".join(patient_name.split())
    if not 2 <= len(name) <= 80:
        raise BookingError("Nome inválido. Peça o nome completo do paciente.")
    digits = _PHONE_DIGITS.sub("", phone)
    if not 10 <= len(digits) <= 13:
        raise BookingError("Telefone inválido. Peça o telefone com DDD.")
    service = _get_service(ctx, service_id)
    day = parse_date(date)
    start_time = parse_time(time)

    now_text = ctx.settings.now().strftime(FMT)
    limit = ctx.settings.max_bookings_per_conversation
    if ctx.db.count_upcoming_bookings(after=now_text, conversation_id=ctx.conversation_id) >= limit:
        raise BookingError(
            f"Esta conversa já tem {limit} agendamento(s). Para marcar mais consultas, "
            "ofereça passar para um atendente."
        )
    limit = ctx.settings.max_bookings_per_phone
    if ctx.db.count_upcoming_bookings(after=now_text, phone=digits) >= limit:
        raise BookingError(
            f"Este telefone já tem {limit} consulta(s) marcada(s). Para marcar mais, "
            "ofereça passar para um atendente."
        )

    slot = validate_booking_time(
        ctx.db, ctx.kb.data["hours"], day, start_time, int(service["duration_minutes"]),
        ctx.settings.now(),
    )
    try:
        booking_id = ctx.db.create_booking(
            conversation_id=ctx.conversation_id,
            patient_name=name,
            phone=digits,
            service_id=service["id"],
            service_name=service["name"],
            start_at=slot.start.strftime(FMT),
            end_at=slot.end.strftime(FMT),
        )
    except SlotTaken:
        raise BookingError("Esse horário acabou de ser ocupado. Consulte os horários livres de novo.")
    booking = {
        "booking_id": booking_id,
        "patient_name": name,
        "service": service["name"],
        "date": day.isoformat(),
        "weekday": WEEKDAY_PT[WEEKDAYS[day.weekday()]],
        "time": slot.label,
        "price": service["price"],
    }
    ctx.events.append({"type": "booking", **booking})
    return ToolOutcome(json.dumps({"status": "confirmed", **booking}, ensure_ascii=False))


def _handoff_to_human(ctx: ToolContext, reason: str) -> ToolOutcome:
    reason = " ".join(reason.split())[:500] or "Paciente pediu atendimento humano."
    handoff_id = ctx.db.create_handoff(ctx.conversation_id, reason)
    ctx.db.set_status(ctx.conversation_id, "human")
    ctx.events.append({"type": "handoff", "handoff_id": handoff_id, "reason": reason})
    return ToolOutcome(json.dumps({
        "status": "handed_off",
        "note": "Um atendente vai continuar esta conversa. Avise o paciente com uma frase curta.",
    }, ensure_ascii=False))


_HANDLERS = {
    "check_available_slots": _check_available_slots,
    "book_appointment": _book_appointment,
    "handoff_to_human": _handoff_to_human,
}
