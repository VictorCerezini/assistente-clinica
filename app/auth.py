"""Admin login: one password from the settings, a signed session cookie,
and a limit on wrong guesses."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time

from fastapi import HTTPException, Request

from .config import Settings

COOKIE_NAME = "admin_session"
MAX_FAILURES = 8
FAILURE_WINDOW_SECONDS = 15 * 60
# The panel's own fetch calls send this header. A form or link on another site
# can't add it, so changes can only come from the panel itself.
REQUEST_HEADER = "x-requested-with"
REQUEST_HEADER_VALUE = "admin-panel"
_PRUNE_ABOVE = 500


class AdminAuth:
    def __init__(self, settings: Settings):
        self.settings = settings
        secret = (settings.secret_key or secrets.token_urlsafe(32)).encode("utf-8")
        # The password is part of the signing key, so changing it ends old sessions.
        self._key = hmac.new(
            secret, b"admin-session\0" + settings.admin_password.encode("utf-8"), hashlib.sha256
        ).digest()
        self._attempts: dict[str, list[float]] = {}
        self._guard = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.settings.admin_password)

    # ---- session tokens -----------------------------------------------------

    def _sign(self, payload: str) -> str:
        return hmac.new(self._key, payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def make_token(self, now: float | None = None) -> str:
        expires = int((now or time.time()) + self.settings.admin_session_hours * 3600)
        payload = f"{expires}.{secrets.token_hex(8)}"
        return f"{payload}.{self._sign(payload)}"

    def token_is_valid(self, token: str | None, now: float | None = None) -> bool:
        if not token or not self.enabled:
            return False
        try:
            expires_text, nonce, signature = token.split(".")
            expires = int(expires_text)
        except ValueError:
            return False
        expected = self._sign(f"{expires_text}.{nonce}")
        # Compare bytes: comparing str raises on non-ASCII text.
        if not hmac.compare_digest(signature.encode("utf-8"), expected.encode("utf-8")):
            return False
        return expires > (now or time.time())

    # ---- password check with a limit on wrong guesses ------------------------

    def _recent(self, client: str, now: float) -> list[float]:
        recent = [t for t in self._attempts.get(client, []) if now - t < FAILURE_WINDOW_SECONDS]
        if recent:
            self._attempts[client] = recent
        else:
            self._attempts.pop(client, None)
        return recent

    def _prune(self, now: float) -> None:
        if len(self._attempts) > _PRUNE_ABOVE:
            for client in list(self._attempts):
                self._recent(client, now)

    def check_password(self, password: str, client: str) -> bool:
        """True if the password is right. Raises 429 after too many wrong tries.

        The try is counted before the password is checked, so many requests sent
        at once can't all slip past the limit. A right password clears the count.
        """
        now = time.time()
        with self._guard:
            self._prune(now)
            if len(self._recent(client, now)) >= MAX_FAILURES:
                raise HTTPException(429, "Muitas tentativas. Espere alguns minutos e tente de novo.")
            self._attempts.setdefault(client, []).append(now)
        ok = self.enabled and hmac.compare_digest(
            password.encode("utf-8"), self.settings.admin_password.encode("utf-8")
        )
        if ok:
            with self._guard:
                self._attempts.pop(client, None)
        return ok

    # ---- FastAPI dependencies ------------------------------------------------

    def require(self, request: Request) -> None:
        if not self.enabled:
            raise HTTPException(503, "Painel desativado: defina ADMIN_PASSWORD no arquivo .env.")
        if not self.token_is_valid(request.cookies.get(COOKIE_NAME)):
            raise HTTPException(401, "Faça login para continuar.")

    @staticmethod
    def require_panel_request(request: Request) -> None:
        """Refuse changes that don't come from the panel's own scripts."""
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return
        if request.headers.get(REQUEST_HEADER) != REQUEST_HEADER_VALUE:
            raise HTTPException(403, "Pedido recusado.")
