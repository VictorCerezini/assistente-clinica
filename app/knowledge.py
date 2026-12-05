"""The clinic's knowledge base: a JSON file the owner can edit.

The assistant may only answer from what is written here.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from datetime import date, time
from pathlib import Path
from typing import Any

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
SERVICE_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
WEEKDAY_PT = {
    "monday": "segunda-feira",
    "tuesday": "terça-feira",
    "wednesday": "quarta-feira",
    "thursday": "quinta-feira",
    "friday": "sexta-feira",
    "saturday": "sábado",
    "sunday": "domingo",
}


class KnowledgeError(ValueError):
    """The knowledge base file is missing something it needs."""


def _hhmm(value: Any, where: str) -> time:
    try:
        if not isinstance(value, str) or len(value) != 5:
            raise ValueError
        return time.fromisoformat(value)
    except ValueError:
        raise KnowledgeError(f"{where}: horário inválido {value!r} (use HH:MM)") from None


def _int_between(value: Any, where: str, low: int, high: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise KnowledgeError(f"{where}: precisa ser um número inteiro entre {low} e {high}")


def _dict(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise KnowledgeError(f"{where}: precisa ser um objeto")
    return value


def _list(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise KnowledgeError(f"{where}: precisa ser uma lista")
    return value


def _text(value: Any, where: str, required: bool = False) -> None:
    if not isinstance(value, str):
        raise KnowledgeError(f"{where}: precisa ser um texto")
    if required and not value.strip():
        raise KnowledgeError(f"{where}: não pode ficar vazio")


def _optional_text(section: dict[str, Any], key: str, where: str) -> None:
    if key in section:
        _text(section[key], f"{where}.{key}")


def _text_list(section: dict[str, Any], key: str, where: str) -> None:
    for item in _list(section.get(key, []), f"{where}.{key}"):
        _text(item, f"{where}.{key}", required=True)


def validate(kb: Any) -> None:
    """Check everything the prompt, the clinic page and the scheduling code rely
    on, so a bad edit is refused instead of breaking the assistant."""
    if not isinstance(kb, dict):
        raise KnowledgeError("o arquivo precisa ser um objeto JSON")
    try:
        _validate(kb)
    except KnowledgeError:
        raise
    except (TypeError, AttributeError, KeyError, ValueError) as exc:
        raise KnowledgeError(f"formato inválido ({type(exc).__name__}: {exc})") from None


def _validate(kb: dict[str, Any]) -> None:
    for key in ("clinic", "hours", "services", "payment", "faq"):
        if key not in kb:
            raise KnowledgeError(f"falta a seção: {key}")

    clinic = _dict(kb["clinic"], "clinic")
    _text(clinic.get("name"), "clinic.name", required=True)
    for key in ("assistant_name", "tagline", "disclaimer", "address", "phone", "email"):
        _optional_text(clinic, key, "clinic")
    _text_list(clinic, "dentists", "clinic")

    hours = _dict(kb["hours"], "hours")
    for key in ("slot_minutes", "booking_window_days", "min_notice_minutes", "weekly"):
        if key not in hours:
            raise KnowledgeError(f"hours: falta {key}")
    _int_between(hours["slot_minutes"], "hours.slot_minutes", 5, 240)
    _int_between(hours["booking_window_days"], "hours.booking_window_days", 1, 365)
    _int_between(hours["min_notice_minutes"], "hours.min_notice_minutes", 0, 7 * 24 * 60)
    weekly = _dict(hours["weekly"], "hours.weekly")
    for day in weekly:
        if day not in WEEKDAYS:
            raise KnowledgeError(f"hours.weekly: dia desconhecido {day!r}")
    for day in WEEKDAYS:
        previous_end = None
        for interval in _list(weekly.get(day, []), f"hours.weekly.{day}"):
            if not isinstance(interval, list) or len(interval) != 2:
                raise KnowledgeError(f"hours.weekly.{day}: intervalo inválido {interval!r}")
            start = _hhmm(interval[0], f"hours.weekly.{day}")
            end = _hhmm(interval[1], f"hours.weekly.{day}")
            if start >= end:
                raise KnowledgeError(f"hours.weekly.{day}: {interval[0]} precisa ser antes de {interval[1]}")
            if previous_end is not None and start < previous_end:
                raise KnowledgeError(f"hours.weekly.{day}: os horários precisam estar em ordem e sem sobrepor")
            previous_end = end
    for value in _list(hours.get("closed_dates", []), "hours.closed_dates"):
        try:
            if not isinstance(value, str) or not DATE_RE.fullmatch(value):
                raise ValueError
            date.fromisoformat(value)
        except ValueError:
            raise KnowledgeError(f"hours.closed_dates: data inválida {value!r} (use AAAA-MM-DD)") from None

    ids = set()
    for index, service in enumerate(_list(kb["services"], "services"), start=1):
        where = f"serviço {index}"
        service = _dict(service, where)
        for key in ("id", "name", "duration_minutes", "price"):
            if key not in service:
                raise KnowledgeError(f"{where}: falta o campo {key}")
        if not isinstance(service["id"], str) or not SERVICE_ID_RE.fullmatch(service["id"]):
            raise KnowledgeError(f"{where}: id inválido {service['id']!r} (use letras minúsculas, números e -)")
        where = f"serviço {service['id']}"
        _text(service["name"], f"{where}: name", required=True)
        _text(service["price"], f"{where}: price", required=True)
        _optional_text(service, "description", where)
        _int_between(service["duration_minutes"], f"{where}: duration_minutes", 5, 8 * 60)
        if service["id"] in ids:
            raise KnowledgeError(f"id de serviço repetido: {service['id']}")
        ids.add(service["id"])

    payment = _dict(kb["payment"], "payment")
    _text_list(payment, "methods", "payment")
    _text_list(payment, "insurance_plans", "payment")
    _optional_text(payment, "insurance_note", "payment")

    for index, item in enumerate(_list(kb["faq"], "faq"), start=1):
        item = _dict(item, f"pergunta {index}")
        _text(item.get("question"), f"pergunta {index}: question", required=True)
        _text(item.get("answer"), f"pergunta {index}: answer", required=True)


class KnowledgeBase:
    """Loads the JSON file and keeps the current version in memory."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {}
        self.reload()

    def reload(self) -> None:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        validate(data)
        with self._lock:
            self._data = data

    def save(self, data: dict[str, Any]) -> None:
        validate(data)
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        with self._lock:
            # A temp file of its own in the same folder, then an atomic replace.
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.stem, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(text)
                os.replace(tmp, self.path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
            self._data = data

    @property
    def data(self) -> dict[str, Any]:
        with self._lock:
            return self._data

    def service(self, service_id: str) -> dict[str, Any] | None:
        return next((s for s in self.data["services"] if s["id"] == service_id), None)

    def service_ids(self) -> list[str]:
        return [s["id"] for s in self.data["services"]]

    def as_prompt_text(self) -> str:
        """Render the knowledge base as plain text for the system prompt.

        The output only changes when the file changes, so the prompt prefix stays
        stable (good for prompt caching).
        """
        kb = self.data
        clinic = kb["clinic"]
        lines = [
            f"# {clinic['name']}",
            clinic.get("disclaimer", ""),
            f"Endereço: {clinic.get('address', '')}",
            f"Telefone: {clinic.get('phone', '')}",
            f"E-mail: {clinic.get('email', '')}",
        ]
        if clinic.get("dentists"):
            lines.append("Dentistas: " + "; ".join(clinic["dentists"]))

        lines.append("\n## Horário de funcionamento")
        for day in WEEKDAYS:
            intervals = kb["hours"]["weekly"].get(day, [])
            text = ", ".join(f"{a} às {b}" for a, b in intervals) if intervals else "fechado"
            lines.append(f"- {WEEKDAY_PT[day]}: {text}")
        if kb["hours"].get("closed_dates"):
            lines.append("Fechado também nas datas: " + ", ".join(kb["hours"]["closed_dates"]))

        lines.append("\n## Serviços (id | nome | duração | preço)")
        for s in kb["services"]:
            lines.append(f"- {s['id']} | {s['name']} | {s['duration_minutes']} min | {s['price']}")
            if s.get("description"):
                lines.append(f"  {s['description']}")

        pay = kb["payment"]
        lines.append("\n## Pagamento e convênios")
        lines.append("Formas de pagamento: " + "; ".join(pay.get("methods", [])))
        lines.append("Convênios aceitos: " + ", ".join(pay.get("insurance_plans", [])))
        if pay.get("insurance_note"):
            lines.append(pay["insurance_note"])

        lines.append("\n## Perguntas frequentes")
        for item in kb["faq"]:
            lines.append(f"P: {item['question']}\nR: {item['answer']}")

        return "\n".join(line for line in lines if line is not None)
