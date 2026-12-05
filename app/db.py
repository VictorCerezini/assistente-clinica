"""SQLite storage: conversations, messages, bookings, handoffs and usage counters.

Times of bookings are stored as clinic-local "YYYY-MM-DDTHH:MM" strings, so
they sort and compare correctly as text.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    channel TEXT NOT NULL DEFAULT 'web',
    external_id TEXT,
    status TEXT NOT NULL DEFAULT 'bot',          -- bot | human
    llm_history TEXT NOT NULL DEFAULT '[]',      -- provider-native message list (JSON)
    user_message_count INTEGER NOT NULL DEFAULT 0,
    ai_seen_message_id INTEGER NOT NULL DEFAULT 0, -- last message the AI history covers
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_external ON conversations(channel, external_id);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    role TEXT NOT NULL,                          -- user | assistant | agent | note
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, id);

-- WhatsApp message ids already handled: Meta can deliver the same webhook twice.
CREATE TABLE IF NOT EXISTS inbound_messages (
    id TEXT PRIMARY KEY,
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT REFERENCES conversations(id),
    patient_name TEXT NOT NULL,
    phone TEXT NOT NULL,
    service_id TEXT NOT NULL,
    service_name TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'confirmed',    -- confirmed | cancelled | expired
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bookings_start ON bookings(start_at);

CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',         -- open | resolved
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS usage (
    day TEXT NOT NULL,
    key TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, key)
);
"""


def _now_iso() -> str:
    """Record timestamps in UTC so they compare correctly as text."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SlotTaken(Exception):
    """Someone else booked the slot first."""


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Add columns that older database files don't have yet."""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)")}
        if "ai_seen_message_id" not in columns:
            conn.execute(
                "ALTER TABLE conversations ADD COLUMN ai_seen_message_id INTEGER NOT NULL DEFAULT 0"
            )
            # Old chats: the AI history already covers every message so far.
            conn.execute(
                "UPDATE conversations SET ai_seen_message_id = COALESCE("
                "(SELECT MAX(id) FROM messages m WHERE m.conversation_id = conversations.id), 0)"
            )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
        finally:
            conn.close()

    # ---- conversations -------------------------------------------------

    def create_conversation(self, channel: str = "web", external_id: str | None = None) -> str:
        conv_id = uuid.uuid4().hex
        now = _now_iso()
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO conversations (id, channel, external_id, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (conv_id, channel, external_id, now, now),
            )
        return conv_id

    def get_conversation(self, conv_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
        if row is None:
            return None
        conv = dict(row)
        conv["llm_history"] = json.loads(conv["llm_history"])
        return conv

    def latest_conversation(self, channel: str, external_id: str) -> dict[str, Any] | None:
        """The most recent chat with this outside contact (e.g. a WhatsApp number)."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id FROM conversations WHERE channel = ? AND external_id = ?"
                " ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (channel, external_id),
            ).fetchone()
        return self.get_conversation(row["id"]) if row else None

    def claim_inbound(self, message_id: str) -> bool:
        """True the first time a message id is seen, False for a repeat delivery.
        Ids older than 30 days are dropped (Meta doesn't redeliver that late)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
        with self.connect() as conn:
            conn.execute("DELETE FROM inbound_messages WHERE received_at < ?", (cutoff,))
            cur = conn.execute(
                "INSERT OR IGNORE INTO inbound_messages (id, received_at) VALUES (?, ?)",
                (message_id, _now_iso()),
            )
        return cur.rowcount == 1

    def release_inbound(self, message_id: str) -> None:
        """Forget a message id whose handling failed, so a redelivery is handled."""
        with self.connect() as conn:
            conn.execute("DELETE FROM inbound_messages WHERE id = ?", (message_id,))

    def save_llm_history(self, conv_id: str, history: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE conversations SET llm_history = ?, updated_at = ? WHERE id = ?",
                (json.dumps(history, ensure_ascii=False), _now_iso(), conv_id),
            )

    def increment_user_messages(self, conv_id: str) -> int:
        with self.connect() as conn:
            conn.execute(
                "UPDATE conversations SET user_message_count = user_message_count + 1,"
                " updated_at = ? WHERE id = ?",
                (_now_iso(), conv_id),
            )
            row = conn.execute(
                "SELECT user_message_count FROM conversations WHERE id = ?", (conv_id,)
            ).fetchone()
        return int(row[0])

    def set_ai_seen(self, conv_id: str, message_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE conversations SET ai_seen_message_id = ? WHERE id = ?",
                (message_id, conv_id),
            )

    def list_conversations(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Conversations with at least one message, newest activity first."""
        query = """
            SELECT c.id, c.channel, c.status, c.user_message_count, c.created_at, c.updated_at,
                (SELECT content FROM messages m WHERE m.conversation_id = c.id AND m.role != 'note'
                 ORDER BY m.id DESC LIMIT 1) AS last_message,
                (SELECT role FROM messages m WHERE m.conversation_id = c.id AND m.role != 'note'
                 ORDER BY m.id DESC LIMIT 1) AS last_role,
                (SELECT reason FROM handoffs h WHERE h.conversation_id = c.id AND h.status = 'open'
                 ORDER BY h.id DESC LIMIT 1) AS open_handoff
            FROM conversations c
            WHERE EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id)
        """
        params: list[Any] = []
        if status:
            query += " AND c.status = ?"
            params.append(status)
        query += " ORDER BY c.updated_at DESC, c.rowid DESC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def count_conversations_since(self, since_utc_iso: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM conversations c WHERE c.created_at >= ?"
                " AND EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id)",
                (since_utc_iso,),
            ).fetchone()
        return int(row[0])

    def set_status(self, conv_id: str, status: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE conversations SET status = ?, updated_at = ? WHERE id = ?",
                (status, _now_iso(), conv_id),
            )

    # ---- messages --------------------------------------------------------

    def add_message(self, conv_id: str, role: str, content: str) -> int:
        now = _now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO messages (conversation_id, role, content, created_at)"
                " VALUES (?, ?, ?, ?)",
                (conv_id, role, content, now),
            )
            conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conv_id))
        return int(cur.lastrowid)

    def list_messages(self, conv_id: str, after_id: int = 0) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, role, content, created_at FROM messages"
                " WHERE conversation_id = ? AND id > ? ORDER BY id",
                (conv_id, after_id),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- bookings --------------------------------------------------------

    def bookings_between(self, start: str, end: str) -> list[dict[str, Any]]:
        """Confirmed bookings that overlap [start, end)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bookings WHERE status = 'confirmed'"
                " AND start_at < ? AND end_at > ? ORDER BY start_at",
                (end, start),
            ).fetchall()
        return [dict(r) for r in rows]

    def create_booking(
        self,
        *,
        conversation_id: str | None,
        patient_name: str,
        phone: str,
        service_id: str,
        service_name: str,
        start_at: str,
        end_at: str,
    ) -> int:
        """Insert a booking, failing with SlotTaken if it overlaps another one.

        BEGIN IMMEDIATE takes the write lock before the overlap check, so two
        requests can't both book the same slot.
        """
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                clash = conn.execute(
                    "SELECT 1 FROM bookings WHERE status = 'confirmed'"
                    " AND start_at < ? AND end_at > ? LIMIT 1",
                    (end_at, start_at),
                ).fetchone()
                if clash:
                    raise SlotTaken(start_at)
                cur = conn.execute(
                    "INSERT INTO bookings (conversation_id, patient_name, phone, service_id,"
                    " service_name, start_at, end_at, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (conversation_id, patient_name, phone, service_id, service_name,
                     start_at, end_at, _now_iso()),
                )
                conn.execute("COMMIT")
                return int(cur.lastrowid)
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def count_upcoming_bookings(self, *, after: str, conversation_id: str | None = None,
                                phone: str | None = None) -> int:
        """Confirmed bookings starting after `after` for a conversation or a phone."""
        query = "SELECT COUNT(*) FROM bookings WHERE status = 'confirmed' AND start_at >= ?"
        params: list[Any] = [after]
        if conversation_id is not None:
            query += " AND conversation_id = ?"
            params.append(conversation_id)
        if phone is not None:
            query += " AND phone = ?"
            params.append(phone)
        with self.connect() as conn:
            return int(conn.execute(query, params).fetchone()[0])

    def expire_bookings_created_before(self, cutoff_utc_iso: str) -> int:
        """Demo mode: free the calendar from old test bookings."""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE bookings SET status = 'expired'"
                " WHERE status = 'confirmed' AND created_at < ?",
                (cutoff_utc_iso,),
            )
        return cur.rowcount

    def cancel_booking(self, booking_id: int) -> bool:
        """Cancel a confirmed booking. Returns False if it wasn't confirmed."""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE bookings SET status = 'cancelled' WHERE id = ? AND status = 'confirmed'",
                (booking_id,),
            )
        return cur.rowcount == 1

    def bookings_for_conversation(self, conv_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bookings WHERE conversation_id = ? ORDER BY start_at", (conv_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_booking(self, booking_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        return dict(row) if row else None

    def list_bookings(self, from_start: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM bookings"
        params: tuple[Any, ...] = ()
        if from_start:
            query += " WHERE start_at >= ?"
            params = (from_start,)
        with self.connect() as conn:
            rows = conn.execute(query + " ORDER BY start_at", params).fetchall()
        return [dict(r) for r in rows]

    # ---- handoffs ----------------------------------------------------------

    def create_handoff(self, conv_id: str, reason: str) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO handoffs (conversation_id, reason, created_at) VALUES (?, ?, ?)",
                (conv_id, reason, _now_iso()),
            )
        return int(cur.lastrowid)

    def resolve_handoffs(self, conv_id: str) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE handoffs SET status = 'resolved', resolved_at = ?"
                " WHERE conversation_id = ? AND status = 'open'",
                (_now_iso(), conv_id),
            )
        return cur.rowcount

    def list_handoffs_for(self, conv_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM handoffs WHERE conversation_id = ? ORDER BY id", (conv_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def list_handoffs(self, status: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM handoffs"
        params: tuple[Any, ...] = ()
        if status:
            query += " WHERE status = ?"
            params = (status,)
        with self.connect() as conn:
            rows = conn.execute(query + " ORDER BY id DESC", params).fetchall()
        return [dict(r) for r in rows]

    # ---- usage counters ----------------------------------------------------

    def usage_count(self, day: str, key: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT count FROM usage WHERE day = ? AND key = ?", (day, key)
            ).fetchone()
        return int(row[0]) if row else 0

    def try_consume(self, day: str, limits: dict[str, int]) -> str | None:
        """Add 1 to every counter in `limits` unless one is already at its limit.

        Returns the key that hit its limit, or None if the message may go through.
        The check and the increment happen in one transaction.
        """
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for key, limit in limits.items():
                    row = conn.execute(
                        "SELECT count FROM usage WHERE day = ? AND key = ?", (day, key)
                    ).fetchone()
                    if row and int(row[0]) >= limit:
                        conn.execute("ROLLBACK")
                        return key
                for key in limits:
                    conn.execute(
                        "INSERT INTO usage (day, key, count) VALUES (?, ?, 1)"
                        " ON CONFLICT(day, key) DO UPDATE SET count = count + 1",
                        (day, key),
                    )
                conn.execute("COMMIT")
                return None
            except BaseException:
                conn.execute("ROLLBACK")
                raise
