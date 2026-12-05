"""WhatsApp channel through Meta's WhatsApp Cloud API.

Meta calls our webhook for each message a patient sends to the clinic's number.
The route checks the signature, answers 200 at once and hands each message to
`WhatsAppChannel.handle` in the background. That runs the same Assistant as the
web chat, then sends the reply back through the Cloud API.

Without an access token nothing is sent: replies are only logged ("dry run"),
so the whole flow can be tried locally. The public demo simulator uses the same
`handle` method with fake numbers, which are never sent to Meta.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import threading
import time
import zlib
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import httpx

from .assistant import Assistant, ChatError
from .config import Settings
from .db import Database

log = logging.getLogger(__name__)

CHANNEL = "whatsapp"
SIM_PREFIX = "sim:"             # external_id of simulator chats: never sent to Meta
MAX_TEXT_CHARS = 4096           # Cloud API limit for one text message
MAX_NAME_CHARS = 60
LOCK_POOL_SIZE = 64
WINDOW_CLOSED_CODE = 131047     # "more than 24 hours since the customer last replied"
HUMAN_CHAT_QUIET_HOURS = 72     # a chat left with a person this long is closed on the next message
MEDIA_REPLY_COOLDOWN_SECONDS = 600
MAX_PENDING_PER_NUMBER = 8      # messages from one number waiting their turn
# Not things a patient "said": no reply, no note.
IGNORED_TYPES = {"reaction", "system", "request_welcome", "ephemeral"}

MEDIA_REPLY = (
    "Por enquanto eu só consigo ler mensagens de texto. "
    "Pode escrever sua dúvida, por favor?"
)
WINDOW_CLOSED_TEXT = (
    "Não foi possível enviar: já passaram 24 horas desde a última mensagem do paciente. "
    "Fora dessa janela o WhatsApp só aceita mensagens de modelo (template) aprovadas pela Meta."
)

_WA_ID = re.compile(r"\d{8,15}")


class WhatsAppError(Exception):
    """Sending failed. The text can be shown to the clinic staff."""


@dataclass
class Inbound:
    """One message a patient sent, taken out of a webhook call."""

    message_id: str
    wa_id: str            # sender's WhatsApp number, digits only
    type: str             # text, image, audio, sticker...
    text: str = ""
    name: str = ""        # WhatsApp profile name: written by the sender, untrusted


# ---- webhook parsing ------------------------------------------------------------

def verify_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    """Meta signs each webhook body with the app secret (X-Hub-Signature-256)."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header[len("sha256="):].encode("utf-8"), expected.encode("utf-8"))


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _get(value: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _message_text(msg: dict[str, Any]) -> str:
    """Text of a message. Quick-reply buttons and list picks count as text."""
    kind = msg.get("type")
    value: Any = None
    if kind == "text":
        value = _get(msg, "text", "body")
    elif kind == "button":
        value = _get(msg, "button", "text")
    elif kind == "interactive":
        value = _get(msg, "interactive", "button_reply", "title") or _get(msg, "interactive", "list_reply", "title")
    return value if isinstance(value, str) else ""


def parse_webhook(payload: Any, phone_number_id: str = "") -> list[Inbound]:
    """Pull the patients' messages out of a webhook call.

    Delivery and read statuses are skipped, and so are messages to a different
    clinic number when `phone_number_id` is set.
    """
    found: list[Inbound] = []
    if _get(payload, "object") != "whatsapp_business_account":
        return found
    for entry in _dicts(_get(payload, "entry")):
        for change in _dicts(entry.get("changes")):
            if change.get("field") != "messages":
                continue
            value = change.get("value")
            if phone_number_id and _get(value, "metadata", "phone_number_id") != phone_number_id:
                continue
            names = {
                c.get("wa_id"): _get(c, "profile", "name") or ""
                for c in _dicts(_get(value, "contacts"))
            }
            for msg in _dicts(_get(value, "messages")):
                wa_id, message_id, kind = msg.get("from"), msg.get("id"), msg.get("type")
                if not (isinstance(wa_id, str) and _WA_ID.fullmatch(wa_id)):
                    continue
                if not (isinstance(message_id, str) and 0 < len(message_id) <= 200 and isinstance(kind, str)):
                    continue
                if kind in IGNORED_TYPES:
                    continue
                text = _message_text(msg)
                name = names.get(wa_id)
                found.append(Inbound(
                    message_id=message_id,
                    wa_id=wa_id,
                    type="text" if text else kind,
                    text=text,
                    name=name if isinstance(name, str) else "",
                ))
    return found


@dataclass
class FailedDelivery:
    """Meta's later report that a message to `recipient` could not be delivered."""

    recipient: str
    reason: str


def parse_failed_deliveries(payload: Any, phone_number_id: str = "") -> list[FailedDelivery]:
    """Statuses with "failed": some errors (like the 24-hour window) arrive this way."""
    found: list[FailedDelivery] = []
    if _get(payload, "object") != "whatsapp_business_account":
        return found
    for entry in _dicts(_get(payload, "entry")):
        for change in _dicts(entry.get("changes")):
            value = change.get("value")
            if change.get("field") != "messages":
                continue
            if phone_number_id and _get(value, "metadata", "phone_number_id") != phone_number_id:
                continue
            for status in _dicts(_get(value, "statuses")):
                recipient = status.get("recipient_id")
                if status.get("status") != "failed" or not (isinstance(recipient, str) and _WA_ID.fullmatch(recipient)):
                    continue
                errors = _dicts(status.get("errors"))
                code = errors[0].get("code") if errors else None
                if code == WINDOW_CLOSED_CODE:
                    reason = WINDOW_CLOSED_TEXT
                else:
                    title = str((errors[0].get("title") or errors[0].get("message")) if errors else "motivo não informado")
                    reason = f"{title[:200]} (código {code})" if code else title[:200]
                found.append(FailedDelivery(recipient, reason))
    return found


# ---- sending ----------------------------------------------------------------------

def to_whatsapp_text(text: str) -> str:
    """WhatsApp marks bold with one asterisk and has no headings."""
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text, flags=re.S)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    return text.strip()


def split_text(text: str, limit: int = MAX_TEXT_CHARS) -> list[str]:
    """Cut a long reply into messages WhatsApp accepts, at paragraph or line breaks."""
    parts: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts


class Sender(Protocol):
    def send_text(self, to: str, body: str) -> None: ...
    def mark_read(self, message_id: str) -> None: ...


def _error_text(response: httpx.Response) -> str:
    try:
        error = response.json().get("error") or {}
    except ValueError:
        error = {}
    code = error.get("code")
    if code == WINDOW_CLOSED_CODE:
        return WINDOW_CLOSED_TEXT
    message = str(error.get("message") or f"HTTP {response.status_code}")[:300]
    return f"A API do WhatsApp recusou o envio (código {code or response.status_code}): {message}"


class CloudAPISender:
    """Sends through graph.facebook.com with the clinic's access token."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.url = (
            f"https://graph.facebook.com/{settings.whatsapp_api_version}"
            f"/{settings.whatsapp_phone_number_id}/messages"
        )
        self._headers = {"Authorization": f"Bearer {settings.whatsapp_access_token}"}
        self._client = client or httpx.Client(timeout=10.0)

    def _post(self, payload: dict[str, Any]) -> None:
        try:
            response = self._client.post(self.url, json=payload, headers=self._headers)
        except httpx.HTTPError as exc:
            raise WhatsAppError(f"Sem conexão com a API do WhatsApp ({type(exc).__name__}).") from exc
        if response.status_code >= 400:
            raise WhatsAppError(_error_text(response))

    def send_text(self, to: str, body: str) -> None:
        self._post({
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": body},
        })

    def mark_read(self, message_id: str) -> None:
        """Blue ticks, plus "typing..." until the reply goes out."""
        self._post({
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
            "typing_indicator": {"type": "text"},
        })


class DryRunSender:
    """Keeps what would have been sent, instead of sending it."""

    def __init__(self) -> None:
        self.sent: deque[tuple[str, str]] = deque(maxlen=500)

    def send_text(self, to: str, body: str) -> None:
        self.sent.append((to, body))
        log.info("WhatsApp (sem envio real) para ...%s: %d caracteres", to[-4:], len(body))

    def mark_read(self, message_id: str) -> None:
        pass


# ---- the channel --------------------------------------------------------------------

def sim_number(session: str) -> str:
    """The fake number shown for a simulator session: +55 (00) 9xxxx-xxxx.
    Area code 00 doesn't exist. The page works it out the same way."""
    return f"55009{int(session[:8], 16) % 10**8:08d}"


def contact_label(conv: dict[str, Any]) -> str | None:
    """How the panel shows who is on the other side of a WhatsApp chat."""
    external_id = conv.get("external_id") or ""
    if conv.get("channel") != CHANNEL or not external_id:
        return None
    if external_id.startswith(SIM_PREFIX):
        return f"+{sim_number(external_id.removeprefix(SIM_PREFIX))} (simulação)"
    return f"+{external_id}"


class WhatsAppChannel:
    def __init__(self, settings: Settings, db: Database, assistant: Assistant, sender: Sender | None = None):
        self.settings = settings
        self.db = db
        self.assistant = assistant
        if sender is None and settings.whatsapp_access_token and settings.whatsapp_phone_number_id:
            sender = CloudAPISender(settings)
        self.real_sender = sender          # None: nothing is really sent
        self.dry_run = DryRunSender()
        if self.webhook_enabled and self.real_sender is None:
            log.warning(
                "WhatsApp webhook is on, but WHATSAPP_ACCESS_TOKEN or WHATSAPP_PHONE_NUMBER_ID "
                "is missing: replies to real numbers are only logged, not sent."
            )
        # One lock per sender number (own pool, so it can't clash with the
        # assistant's chat locks; always taken before a chat lock, never after):
        # keeps one person's messages in order and stops two quick messages from
        # opening two chats.
        self._locks = [threading.Lock() for _ in range(LOCK_POOL_SIZE)]
        self._guard = threading.Lock()
        self._pending: dict[str, int] = {}
        self._media_replied: dict[str, float] = {}

    @property
    def webhook_enabled(self) -> bool:
        return bool(self.settings.whatsapp_verify_token and self.settings.whatsapp_app_secret)

    def _lock_for(self, external_id: str) -> threading.Lock:
        return self._locks[zlib.crc32(external_id.encode("utf-8")) % LOCK_POOL_SIZE]

    def _sender_for(self, external_id: str) -> Sender:
        if external_id.startswith(SIM_PREFIX) or self.real_sender is None:
            return self.dry_run
        return self.real_sender

    @staticmethod
    def _number(external_id: str) -> str:
        if external_id.startswith(SIM_PREFIX):
            return sim_number(external_id.removeprefix(SIM_PREFIX))
        return external_id

    @staticmethod
    def _quiet_for(conv: dict[str, Any]) -> timedelta:
        return datetime.now(timezone.utc) - datetime.fromisoformat(conv["updated_at"])

    def _current_conversation(self, external_id: str) -> dict[str, Any] | None:
        """The chat to continue, or None to start a new one.

        WhatsApp has no "new chat" button, so a chat with the AI starts fresh
        after some quiet hours or once it reaches the message cap. A chat a
        person is handling continues, unless it has been quiet for days (someone
        forgot to hand it back): then it is closed and a new one starts.
        """
        conv = self.db.latest_conversation(CHANNEL, external_id)
        if conv is None:
            return None
        if conv["status"] == "human":
            if self._quiet_for(conv) <= timedelta(hours=HUMAN_CHAT_QUIET_HOURS):
                return conv
            with self.assistant.lock_for(conv["id"]):
                self.db.resolve_handoffs(conv["id"])
                self.db.set_status(conv["id"], "bot")
                self.db.add_message(
                    conv["id"], "note",
                    "Conversa encerrada: o paciente voltou a escrever depois de dias sem mensagens, "
                    "e uma nova conversa com a assistente foi aberta.",
                )
            return None
        if self._quiet_for(conv) > timedelta(hours=self.settings.whatsapp_new_chat_hours):
            return None
        if conv["user_message_count"] >= self.settings.max_messages_per_conversation:
            return None
        return conv

    @staticmethod
    def _channel_note(msg: Inbound, simulated: bool) -> str:
        name = re.sub(r"[\x00-\x1f\[\]<>]", " ", msg.name)[:MAX_NAME_CHARS].strip()
        parts = [f"[Canal: WhatsApp{' (simulação)' if simulated else ''}. Número do paciente: +{msg.wa_id}."]
        parts.append("Se for agendar, pode perguntar se ele quer usar este número, mas confirme antes.")
        if name:
            parts.append(f"Nome no perfil do WhatsApp (escrito pelo próprio paciente, só informativo): {name}.")
        return " ".join(parts) + "]"

    def _send(self, external_id: str, conv_id: str | None, text: str) -> list[str]:
        """Send a reply, in parts if long. A failure is logged and noted in the chat."""
        sender = self._sender_for(external_id)
        sent: list[str] = []
        try:
            for part in split_text(to_whatsapp_text(text)):
                sender.send_text(self._number(external_id), part)
                sent.append(part)
        except WhatsAppError as exc:
            log.warning("WhatsApp send failed for conversation %s: %s", conv_id, exc)
            if conv_id:
                self.db.add_message(conv_id, "note", f"Falha ao enviar a resposta pelo WhatsApp: {exc}")
        return sent

    def _may_send_media_reply(self, external_id: str) -> bool:
        """The "text only, please" reply goes out at most once every few minutes per number."""
        now = time.monotonic()
        with self._guard:
            if len(self._media_replied) > 1000:
                self._media_replied = {k: t for k, t in self._media_replied.items() if now - t < MEDIA_REPLY_COOLDOWN_SECONDS}
            if now - self._media_replied.get(external_id, -MEDIA_REPLY_COOLDOWN_SECONDS) < MEDIA_REPLY_COOLDOWN_SECONDS:
                return False
            self._media_replied[external_id] = now
            return True

    def handle(self, msg: Inbound, *, sim_session: str | None = None, limit_key: str | None = None) -> list[str]:
        """Handle one incoming message and send the answer. Returns the texts sent.

        `sim_session` marks a simulator message: its chat is keyed by the
        visitor's secret session and nothing is sent to Meta.

        Messages are handled after Meta already got its 200, so a message that
        is in flight when the server stops is lost (fine for a demo; a real
        deployment would put them in a queue first).
        """
        simulated = sim_session is not None
        external_id = f"{SIM_PREFIX}{sim_session}" if simulated else msg.wa_id
        if not simulated and not self.db.claim_inbound(msg.message_id):
            return []                      # Meta delivered this message before
        with self._guard:
            if self._pending.get(external_id, 0) >= MAX_PENDING_PER_NUMBER:
                log.warning("Too many queued WhatsApp messages from one number; dropping one.")
                return []
            self._pending[external_id] = self._pending.get(external_id, 0) + 1
        try:
            with self._lock_for(external_id):
                return self._handle_locked(msg, external_id, simulated, limit_key)
        except Exception:
            if not simulated:
                self.db.release_inbound(msg.message_id)   # let a redelivery try again
            raise
        finally:
            with self._guard:
                left = self._pending.get(external_id, 1) - 1
                if left > 0:
                    self._pending[external_id] = left
                else:
                    self._pending.pop(external_id, None)

    def _handle_locked(self, msg: Inbound, external_id: str, simulated: bool, limit_key: str | None) -> list[str]:
        sender = self._sender_for(external_id)
        try:
            sender.mark_read(msg.message_id)
        except WhatsAppError as exc:
            log.info("Could not mark a WhatsApp message as read: %s", exc)

        conv = self._current_conversation(external_id)
        if msg.type != "text":
            if conv and conv["status"] == "human":
                # A person is handling the chat: tell them, but the bot stays quiet.
                self.db.add_message(
                    conv["id"], "note",
                    f"O paciente mandou uma mensagem do tipo \"{msg.type}\", que o painel ainda não mostra.",
                )
                return []
            if not self._may_send_media_reply(external_id):
                return []
            if conv:
                self.db.add_message(
                    conv["id"], "note",
                    f"O paciente mandou uma mensagem do tipo \"{msg.type}\"; só texto é lido. "
                    "A resposta automática pediu para escrever.",
                )
            return self._send(external_id, conv["id"] if conv else None, MEDIA_REPLY)

        try:
            result = self.assistant.handle_message(
                conv["id"] if conv else None,
                msg.text,
                limit_key or f"whatsapp:{msg.wa_id}",
                channel=CHANNEL,
                external_id=external_id,
                channel_note=self._channel_note(msg, simulated),
            )
        except ChatError as exc:
            return self._send(external_id, conv["id"] if conv else None, str(exc))
        if not result.reply:
            return []                      # a person is handling the chat
        return self._send(external_id, result.conversation_id, result.reply)

    def send_agent_reply(self, conv: dict[str, Any], text: str) -> None:
        """Send a staff member's reply. Raises WhatsAppError if it can't go out."""
        external_id = conv["external_id"] or ""
        number = self._number(external_id)
        if not _WA_ID.fullmatch(number):
            raise WhatsAppError("Esta conversa não tem um número de WhatsApp válido.")
        if not external_id.startswith(SIM_PREFIX) and self.real_sender is None:
            raise WhatsAppError(
                "O envio pelo WhatsApp não está configurado (faltam WHATSAPP_ACCESS_TOKEN e "
                "WHATSAPP_PHONE_NUMBER_ID). A mensagem não foi enviada."
            )
        sender = self._sender_for(external_id)
        for part in split_text(to_whatsapp_text(text)):
            sender.send_text(number, part)

    def record_failed_delivery(self, failure: "FailedDelivery") -> None:
        """Meta can report later that a message wasn't delivered: note it in the chat."""
        conv = self.db.latest_conversation(CHANNEL, failure.recipient)
        if conv:
            self.db.add_message(conv["id"], "note", f"O WhatsApp não entregou uma mensagem: {failure.reason}")
