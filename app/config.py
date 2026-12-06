"""Settings read from environment variables (and an optional .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _path(name: str, default: str) -> Path:
    raw = os.getenv(name) or default
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


@dataclass
class Settings:
    llm_provider: str = "claude"
    claude_model: str = "claude-opus-5-5"
    claude_effort: str = "low"
    daily_message_limit: int = 300
    daily_messages_per_ip: int = 40
    max_messages_per_conversation: int = 30
    max_message_chars: int = 800
    max_bookings_per_conversation: int = 2
    max_bookings_per_phone: int = 2
    # Demo mode: bookings older than this many hours are expired (0 = never).
    demo_booking_ttl_hours: int = 0
    # Header that carries the visitor's IP behind a hosting proxy
    # ("" = use the socket address; "x-forwarded-for" = last entry of that header).
    client_ip_header: str = ""
    # Admin panel. Empty password = admin panel turned off.
    admin_password: str = field(default="", repr=False)
    # Signs the admin session cookie. If empty, a random one is made at start-up
    # (admins then have to log in again after each restart).
    secret_key: str = field(default="", repr=False)
    admin_session_hours: int = 12
    # Send the admin cookie only over HTTPS. Turn on when hosted.
    admin_cookie_secure: bool = False
    # WhatsApp Cloud API (Meta). The webhook is on when the verify token and the
    # app secret are set. Without an access token, replies are only logged.
    whatsapp_verify_token: str = field(default="", repr=False)
    whatsapp_app_secret: str = field(default="", repr=False)
    whatsapp_access_token: str = field(default="", repr=False)
    whatsapp_phone_number_id: str = ""
    whatsapp_api_version: str = "v25.0"
    # A WhatsApp chat with the AI starts fresh after this many quiet hours.
    whatsapp_new_chat_hours: int = 12
    # Public demo page that shows the WhatsApp flow without sending anything.
    whatsapp_simulator: bool = False
    database_path: Path = ROOT / "data" / "clinica.db"
    knowledge_path: Path = ROOT / "data" / "knowledge.json"
    timezone: str = "America/Sao_Paulo"
    # Injected clock so tests can freeze time. Returns an aware datetime in the clinic's zone.
    clock: Callable[[], datetime] | None = field(default=None, repr=False)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def now(self) -> datetime:
        if self.clock is not None:
            return self.clock()
        return datetime.now(self.tz)

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(ROOT / ".env")
        return cls(
            llm_provider=(os.getenv("LLM_PROVIDER") or "claude").strip().lower(),
            claude_model=os.getenv("CLAUDE_MODEL", "claude-opus-5-5").strip(),
            claude_effort=os.getenv("CLAUDE_EFFORT", "low").strip().lower(),
            daily_message_limit=_int("DAILY_MESSAGE_LIMIT", 300),
            daily_messages_per_ip=_int("DAILY_MESSAGES_PER_IP", 40),
            max_messages_per_conversation=_int("MAX_MESSAGES_PER_CONVERSATION", 30),
            max_message_chars=_int("MAX_MESSAGE_CHARS", 800),
            max_bookings_per_conversation=_int("MAX_BOOKINGS_PER_CONVERSATION", 2),
            max_bookings_per_phone=_int("MAX_BOOKINGS_PER_PHONE", 2),
            demo_booking_ttl_hours=_int("DEMO_BOOKING_TTL_HOURS", 0),
            client_ip_header=os.getenv("CLIENT_IP_HEADER", "").strip().lower(),
            admin_password=os.getenv("ADMIN_PASSWORD", ""),
            secret_key=os.getenv("SECRET_KEY", ""),
            admin_session_hours=_int("ADMIN_SESSION_HOURS", 12),
            admin_cookie_secure=_bool("ADMIN_COOKIE_SECURE"),
            whatsapp_verify_token=os.getenv("WHATSAPP_VERIFY_TOKEN", "").strip(),
            whatsapp_app_secret=os.getenv("WHATSAPP_APP_SECRET", "").strip(),
            whatsapp_access_token=os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip(),
            whatsapp_phone_number_id=os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip(),
            whatsapp_api_version=os.getenv("WHATSAPP_API_VERSION", "v25.0").strip(),
            whatsapp_new_chat_hours=_int("WHATSAPP_NEW_CHAT_HOURS", 12),
            whatsapp_simulator=_bool("WHATSAPP_SIMULATOR"),
            database_path=_path("DATABASE_PATH", "data/clinica.db"),
            knowledge_path=_path("KNOWLEDGE_PATH", "data/knowledge.json"),
            timezone=os.getenv("CLINIC_TIMEZONE", "America/Sao_Paulo").strip(),
        )
