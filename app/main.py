"""FastAPI app: the clinic page, the web chat API, the WhatsApp webhook,
the admin panel and a health check."""

from __future__ import annotations

import hmac
import json
import logging
import secrets
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .admin import build_admin_router
from .assistant import Assistant, ChatError
from .auth import AdminAuth
from .config import Settings
from .db import Database
from .knowledge import KnowledgeBase
from .llm.base import LLMProvider
from .net import client_key
from .whatsapp import (
    CHANNEL,
    SIM_PREFIX,
    Inbound,
    Sender,
    WhatsAppChannel,
    parse_failed_deliveries,
    parse_webhook,
    sim_number,
    verify_signature,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_WEBHOOK_BYTES = 1_000_000

log = logging.getLogger(__name__)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class ChatRequest(BaseModel):
    conversation_id: str | None = Field(default=None, max_length=64)
    message: str = Field(max_length=4000)


class SimulatorMessage(BaseModel):
    # A random secret kept by the visitor's browser: it keys the simulated chat,
    # so nobody can read or write another visitor's chat by guessing a number.
    session: str = Field(pattern=r"^[0-9a-f]{32}$")
    message: str = Field(max_length=4000)


class ChatResponse(BaseModel):
    conversation_id: str | None
    reply: str | None
    status: str
    last_message_id: int | None = None
    events: list[dict[str, Any]] = []


def build_provider(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "fake":
        from .llm.fake import ScriptedProvider

        return ScriptedProvider()
    if settings.llm_provider == "claude":
        from .llm.claude import ClaudeProvider

        return ClaudeProvider(model=settings.claude_model, effort=settings.claude_effort)
    raise ValueError(f"Unknown LLM_PROVIDER: {settings.llm_provider}")


def create_app(
    settings: Settings | None = None,
    provider: LLMProvider | None = None,
    whatsapp_sender: Sender | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    db = Database(settings.database_path)
    kb = KnowledgeBase(settings.knowledge_path)
    assistant = Assistant(settings, db, kb, provider or build_provider(settings))
    whatsapp = WhatsAppChannel(settings, db, assistant, whatsapp_sender)

    app = FastAPI(title="Assistente Clínica", docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.db = db
    app.state.kb = kb
    app.state.assistant = assistant
    app.state.auth = AdminAuth(settings)
    app.state.whatsapp = whatsapp
    app.include_router(build_admin_router())

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/admin", include_in_schema=False)
    def admin_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "admin.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "provider": assistant.provider.name}

    @app.get("/api/clinic")
    def clinic() -> dict[str, Any]:
        """Public clinic info for the page (same source the assistant uses)."""
        data = kb.data
        public_clinic_fields = ("name", "assistant_name", "tagline", "disclaimer", "address", "phone", "email", "dentists")
        return {
            "clinic": {k: data["clinic"][k] for k in public_clinic_fields if k in data["clinic"]},
            "hours": data["hours"]["weekly"],
            "services": data["services"],
            "payment": data["payment"],
            "faq": data["faq"],
            "limits": {"max_message_chars": settings.max_message_chars},
            "features": {"whatsapp_demo": settings.whatsapp_simulator},
        }

    @app.post("/api/chat", response_model=ChatResponse)
    def chat(body: ChatRequest, request: Request) -> ChatResponse:
        try:
            result = assistant.handle_message(
                body.conversation_id, body.message, client_key(request, settings.client_ip_header)
            )
        except ChatError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return ChatResponse(
            conversation_id=result.conversation_id,
            reply=result.reply,
            status=result.status,
            events=result.events,
            last_message_id=result.last_message_id,
        )

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: str, response: Response, after: int = 0) -> dict[str, Any]:
        """Messages of one chat, so the widget can restore it after a reload and
        pick up replies from a human agent (`after` = last message id it has)."""
        response.headers["Cache-Control"] = "no-store"
        conv = db.get_conversation(conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversa não encontrada.")
        messages = [m for m in db.list_messages(conversation_id, after_id=after) if m["role"] != "note"]
        return {"conversation_id": conversation_id, "status": conv["status"], "messages": messages}

    # ---- WhatsApp webhook (Meta) ------------------------------------------------

    @app.get("/webhooks/whatsapp", include_in_schema=False)
    def whatsapp_verify(request: Request) -> PlainTextResponse:
        """Meta checks the webhook URL once, with the verify token you chose."""
        if not whatsapp.webhook_enabled:
            raise HTTPException(404)
        params = request.query_params
        token = params.get("hub.verify_token", "")
        if params.get("hub.mode") == "subscribe" and hmac.compare_digest(
            token.encode("utf-8"), settings.whatsapp_verify_token.encode("utf-8")
        ):
            return PlainTextResponse(params.get("hub.challenge", ""))
        raise HTTPException(403, "Token de verificação inválido.")

    def handle_in_background(msg: Inbound) -> None:
        try:
            whatsapp.handle(msg)
        except Exception:  # never let one message break the others
            log.exception("WhatsApp message %s failed", msg.message_id)

    @app.post("/webhooks/whatsapp", include_in_schema=False)
    async def whatsapp_webhook(request: Request, background: BackgroundTasks) -> dict[str, bool]:
        """Answer Meta at once (it retries slow webhooks), then handle the messages."""
        if not whatsapp.webhook_enabled:
            raise HTTPException(404)
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            raise HTTPException(400, "Content-Length inválido.") from None
        if declared > MAX_WEBHOOK_BYTES:
            raise HTTPException(413)
        # Read with a running cap: a body sent in chunks has no Content-Length.
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_WEBHOOK_BYTES:
                raise HTTPException(413)
            chunks.append(chunk)
        body = b"".join(chunks)
        if not verify_signature(settings.whatsapp_app_secret, body, request.headers.get("x-hub-signature-256")):
            raise HTTPException(401, "Assinatura inválida.")
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise HTTPException(400, "JSON inválido.") from exc
        for msg in parse_webhook(payload, settings.whatsapp_phone_number_id):
            background.add_task(handle_in_background, msg)
        for failure in parse_failed_deliveries(payload, settings.whatsapp_phone_number_id):
            background.add_task(whatsapp.record_failed_delivery, failure)
        return {"ok": True}

    # ---- WhatsApp simulator (public demo, sends nothing) ------------------------

    def require_simulator() -> None:
        if not settings.whatsapp_simulator:
            raise HTTPException(404)

    @app.get("/whatsapp", include_in_schema=False)
    def whatsapp_demo_page() -> FileResponse:
        require_simulator()
        return FileResponse(STATIC_DIR / "whatsapp.html")

    @app.post("/api/whatsapp-demo/messages")
    def whatsapp_demo_message(body: SimulatorMessage, request: Request) -> dict[str, Any]:
        """Run a message through the same WhatsApp code path, with a fake number.
        The per-visitor limit counts the visitor's IP, like the web chat."""
        require_simulator()
        msg = Inbound(
            message_id=f"sim-{secrets.token_hex(8)}",
            wa_id=sim_number(body.session),
            type="text",
            text=body.message,
        )
        replies = whatsapp.handle(
            msg, sim_session=body.session, limit_key=client_key(request, settings.client_ip_header)
        )
        conv = db.latest_conversation(CHANNEL, SIM_PREFIX + body.session)
        return {
            "replies": replies,
            "conversation_id": conv["id"] if conv else None,
            "status": conv["status"] if conv else "bot",
            "number": msg.wa_id,
        }

    return app
