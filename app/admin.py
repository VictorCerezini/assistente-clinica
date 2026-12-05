"""Admin API: log in, see chats, reply as a person, hand chats back to the AI,
manage bookings and edit the knowledge base."""

from __future__ import annotations

from datetime import datetime, time, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from .auth import COOKIE_NAME, AdminAuth
from .knowledge import KnowledgeError
from .net import client_key
from .scheduling import FMT
from .whatsapp import CHANNEL as WHATSAPP, WhatsAppError, contact_label

MAX_AGENT_REPLY_CHARS = 2000
# Headers that hosting proxies use for the visitor's address.
FORWARDING_HEADERS = ("x-forwarded-for", "x-real-ip", "true-client-ip", "cf-connecting-ip", "fly-client-ip")


class LoginBody(BaseModel):
    password: str = Field(max_length=200)


class ReplyBody(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_AGENT_REPLY_CHARS)


def _state(request: Request):
    return request.app.state


def _require_admin(request: Request) -> None:
    _state(request).auth.require(request)


def _take_over(state, conv_id: str, conv: dict[str, Any]) -> None:
    """A person is now handling the chat: the AI stops and any request for a
    person counts as answered."""
    state.db.resolve_handoffs(conv_id)
    if conv["status"] != "human":
        state.db.set_status(conv_id, "human")
        state.db.add_message(conv_id, "note", "Um atendente assumiu a conversa.")


def build_admin_router() -> APIRouter:
    router = APIRouter(prefix="/api/admin", dependencies=[Depends(AdminAuth.require_panel_request)])

    # ---- session ---------------------------------------------------------------

    @router.get("/session")
    def session(request: Request) -> dict[str, Any]:
        auth: AdminAuth = _state(request).auth
        return {
            "enabled": auth.enabled,
            "authenticated": auth.token_is_valid(request.cookies.get(COOKIE_NAME)),
            "timezone": _state(request).settings.timezone,
        }

    @router.post("/login")
    def login(body: LoginBody, request: Request, response: Response) -> dict[str, bool]:
        state = _state(request)
        auth: AdminAuth = state.auth
        if not auth.enabled:
            raise HTTPException(503, "Painel desativado: defina ADMIN_PASSWORD no arquivo .env.")
        if not auth.check_password(body.password, client_key(request, state.settings.client_ip_header)):
            raise HTTPException(401, "Senha incorreta.")
        response.set_cookie(
            COOKIE_NAME,
            auth.make_token(),
            max_age=state.settings.admin_session_hours * 3600,
            httponly=True,
            samesite="strict",
            secure=state.settings.admin_cookie_secure,
            path="/",
        )
        return {"ok": True}

    @router.post("/logout")
    def logout(request: Request, response: Response) -> dict[str, bool]:
        response.delete_cookie(COOKIE_NAME, path="/")
        return {"ok": True}

    # Everything below needs a logged-in admin.
    protected = APIRouter(dependencies=[Depends(_require_admin)])

    @protected.get("/summary")
    def summary(request: Request) -> dict[str, Any]:
        state = _state(request)
        settings, db = state.settings, state.db
        now = settings.now()
        midnight_utc = (
            datetime.combine(now.date(), time.min, tzinfo=settings.tz)
            .astimezone(timezone.utc)
            .isoformat(timespec="seconds")
        )
        return {
            "open_handoffs": len(db.list_handoffs("open")),
            "human_conversations": len(db.list_conversations(status="human", limit=1000)),
            "upcoming_bookings": db.count_upcoming_bookings(after=now.strftime(FMT)),
            "conversations_today": db.count_conversations_since(midnight_utc),
            "messages_today": db.usage_count(now.date().isoformat(), "global"),
            "daily_message_limit": settings.daily_message_limit,
        }

    @protected.get("/request-info")
    def request_info(request: Request) -> dict[str, Any]:
        """What this request looks like when it reaches the app, to pick
        CLIENT_IP_HEADER on a new host: open it in the browser while logged in
        and see which header holds your own IP."""
        settings = _state(request).settings
        return {
            "socket_address": request.client.host if request.client else None,
            "headers": {name: request.headers.get(name) for name in FORWARDING_HEADERS},
            "client_ip_header": settings.client_ip_header or None,
            "visitor_key_used_for_limits": client_key(request, settings.client_ip_header),
        }

    @protected.get("/conversations")
    def conversations(request: Request, status: Literal["bot", "human"] | None = None) -> list[dict[str, Any]]:
        return _state(request).db.list_conversations(status=status, limit=200)

    def _get_conversation_or_404(request: Request, conv_id: str) -> dict[str, Any]:
        conv = _state(request).db.get_conversation(conv_id)
        if conv is None:
            raise HTTPException(404, "Conversa não encontrada.")
        return conv

    @protected.get("/conversations/{conv_id}")
    def conversation(conv_id: str, request: Request) -> dict[str, Any]:
        db = _state(request).db
        conv = _get_conversation_or_404(request, conv_id)
        return {
            "id": conv["id"],
            "channel": conv["channel"],
            "contact": contact_label(conv),
            "status": conv["status"],
            "created_at": conv["created_at"],
            "user_message_count": conv["user_message_count"],
            "messages": db.list_messages(conv_id),
            "bookings": db.bookings_for_conversation(conv_id),
            "handoffs": db.list_handoffs_for(conv_id),
        }

    @protected.post("/conversations/{conv_id}/reply")
    def reply(conv_id: str, body: ReplyBody, request: Request) -> dict[str, Any]:
        """Send a message as a person. This also takes the chat over from the AI.

        In a WhatsApp chat the message goes out first. Only if WhatsApp accepts
        it is the chat taken over and the message stored, so a failed send
        changes nothing (the AI keeps answering, a request for a person stays
        open). The chat lock is held during the send so an AI turn can't slip
        in between."""
        state = _state(request)
        text = body.text.strip()
        if not text:
            raise HTTPException(400, "A mensagem está vazia.")
        with state.assistant.lock_for(conv_id):
            conv = _get_conversation_or_404(request, conv_id)
            if conv["channel"] == WHATSAPP:
                try:
                    state.whatsapp.send_agent_reply(conv, text)
                except WhatsAppError as exc:
                    raise HTTPException(502, str(exc)) from exc
            _take_over(state, conv_id, conv)
            message_id = state.db.add_message(conv_id, "agent", text)
        return {"ok": True, "message_id": message_id, "status": "human"}

    @protected.post("/conversations/{conv_id}/take-over")
    def take_over(conv_id: str, request: Request) -> dict[str, Any]:
        state = _state(request)
        with state.assistant.lock_for(conv_id):
            _take_over(state, conv_id, _get_conversation_or_404(request, conv_id))
        return {"ok": True, "status": "human"}

    @protected.post("/conversations/{conv_id}/return-to-bot")
    def return_to_bot(conv_id: str, request: Request) -> dict[str, Any]:
        """Hand the chat back to the AI. On its next turn the AI is told what was
        said while the person was handling it."""
        state = _state(request)
        with state.assistant.lock_for(conv_id):
            conv = _get_conversation_or_404(request, conv_id)
            state.db.resolve_handoffs(conv_id)
            if conv["status"] != "bot":
                state.db.set_status(conv_id, "bot")
                state.db.add_message(conv_id, "note", "Conversa devolvida para a assistente virtual.")
        return {"ok": True, "status": "bot"}

    @protected.get("/bookings")
    def bookings(request: Request, scope: Literal["upcoming", "all"] = "upcoming") -> list[dict[str, Any]]:
        state = _state(request)
        if scope == "all":
            return state.db.list_bookings()
        today = state.settings.now().strftime("%Y-%m-%dT00:00")
        return state.db.list_bookings(from_start=today)

    @protected.post("/bookings/{booking_id}/cancel")
    def cancel_booking(booking_id: int, request: Request) -> dict[str, Any]:
        state = _state(request)
        booking = state.db.get_booking(booking_id)
        if booking is None:
            raise HTTPException(404, "Agendamento não encontrado.")
        if not state.db.cancel_booking(booking_id):
            raise HTTPException(409, "Este agendamento não está confirmado.")
        conv_id = booking["conversation_id"]
        if conv_id:
            day, start = booking["start_at"].split("T")
            when = datetime.strptime(day, "%Y-%m-%d").strftime("%d/%m/%Y")
            # Under the chat's lock, so a running AI turn can't mark it seen unread.
            with state.assistant.lock_for(conv_id):
                state.db.add_message(
                    conv_id, "note",
                    f"Agendamento nº {booking_id} ({booking['service_name']}, {when} às {start}) "
                    "cancelado pela clínica no painel.",
                )
        return {"ok": True}

    @protected.get("/knowledge")
    def get_knowledge(request: Request) -> dict[str, Any]:
        return _state(request).kb.data

    @protected.put("/knowledge")
    def put_knowledge(body: dict[str, Any], request: Request) -> dict[str, bool]:
        try:
            _state(request).kb.save(body)
        except KnowledgeError as exc:
            raise HTTPException(400, f"Não foi possível salvar: {exc}") from exc
        return {"ok": True}

    router.include_router(protected)
    return router
