"""Claude (Anthropic API) provider with a manual tool-use loop.

Notes on the request shape:
- History is append-only: every assistant message is stored exactly as the API
  returned it (thinking blocks included) and replayed unchanged.
- The current date/time goes in the user message, not the system prompt, so the
  system prompt and tools stay byte-identical and prompt caching keeps working.
- If the clinic edits its knowledge base mid-conversation the system prompt
  changes; `drop_block` makes the API drop old thinking blocks instead of
  rejecting the request.
"""

from __future__ import annotations

import logging
from typing import Any

import anthropic

from ..tools import ToolOutcome, ToolSpec
from .base import ExecuteTool, LLMError, TurnResult

log = logging.getLogger(__name__)

# Models with "preserved thinking" (thinking blocks bound to the conversation).
PRESERVED_THINKING_MODELS = {
    "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-1", "claude-fable-5-2",
}
# Models that accept the server-side refusal fallback (`fallbacks: "default"`).
# Claude Haiku 5.5 has none: a decline there ends as a plain refusal.
SERVER_FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2"}

MAX_TOOL_ROUNDS = 6
MAX_TOKENS = 16000
REQUEST_TIMEOUT_SECONDS = 60.0


class ClaudeProvider:
    name = "claude"

    def __init__(self, model: str, effort: str = "low", client: Any | None = None):
        self.model = model
        self.effort = effort
        self._client = client

    @property
    def client(self) -> Any:
        # Created on first use, so the app still starts (and can say so in the
        # chat) when credentials are missing.
        if self._client is None:
            try:
                # A short timeout and one retry keep a slow API from tying up the server.
                self._client = anthropic.Anthropic(timeout=REQUEST_TIMEOUT_SECONDS, max_retries=1)
            except anthropic.AnthropicError as exc:
                raise LLMError("Claude client could not be created (missing credentials?)") from exc
        return self._client

    def _request(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]]) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": MAX_TOKENS,
            "system": [{"type": "text", "text": system}],
            "tools": tools,
            "messages": messages,
            "cache_control": {"type": "ephemeral"},
            "output_config": {"effort": self.effort},
        }
        betas = []
        if self.model in PRESERVED_THINKING_MODELS:
            params["thinking"] = {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            }
            betas.append("thinking-binding-controls-2026-08-01")
        if self.model in SERVER_FALLBACK_MODELS:
            # On a safety-classifier decline, the API re-runs the request on a
            # fallback model inside the same call.
            params["fallbacks"] = "default"
            betas.append("server-side-fallback-2026-07-01")
        if betas:
            params["betas"] = betas
        return params

    def _create(self, params: dict[str, Any]):
        try:
            return self.client.beta.messages.create(**params)
        except anthropic.AuthenticationError as exc:
            raise LLMError("Claude credentials are missing or invalid") from exc
        except anthropic.RateLimitError as exc:
            raise LLMError("Claude rate limit reached") from exc
        except anthropic.BadRequestError as exc:
            log.error("Claude rejected the request: %s", exc.message)
            raise LLMError("Claude rejected the request") from exc
        except anthropic.APIStatusError as exc:
            raise LLMError(f"Claude API error {exc.status_code}") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMError("Could not reach the Claude API") from exc
        except anthropic.AnthropicError as exc:
            # e.g. no credentials found when the request is built
            raise LLMError(f"Claude client error: {exc}") from exc

    def run_turn(
        self,
        *,
        system: str,
        history: list[dict[str, Any]],
        context: str,
        user_text: str,
        tools: list[ToolSpec],
        execute: ExecuteTool,
    ) -> TurnResult:
        tool_defs = [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.input_schema,
                "strict": True,
            }
            for t in tools
        ]
        messages = list(history)
        messages.append({
            "role": "user",
            "content": [
                {"type": "text", "text": context},
                {"type": "text", "text": user_text},
            ],
        })
        tool_calls: list[dict[str, Any]] = []

        def fail(message: str, cause: Exception | None = None) -> LLMError:
            # Keep the history only if tools ran; it then ends with tool results, which is valid.
            err = LLMError(message, history=messages if tool_calls else None)
            err.__cause__ = cause
            return err

        for _ in range(MAX_TOOL_ROUNDS):
            try:
                response = self._create(self._request(system, tool_defs, messages))
            except LLMError as exc:
                raise fail(str(exc), exc.__cause__) from exc

            if response.stop_reason == "refusal":
                category = getattr(response.stop_details, "category", None) if response.stop_details else None
                log.warning("Claude declined the request (category=%s)", category)
                raise fail("refusal")
            if response.stop_reason == "max_tokens":
                raise fail("reply cut off at max_tokens")

            content = [block.to_dict(exclude_none=True) for block in response.content]
            messages.append({"role": "assistant", "content": content})

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason == "tool_use" and tool_uses:
                results = []
                for block in tool_uses:
                    try:
                        outcome = execute(block.name, dict(block.input))
                    except Exception:  # every tool_use must get a result
                        log.exception("Tool %s raised", block.name)
                        outcome = ToolOutcome("Erro interno ao executar a ação.", is_error=True)
                    tool_calls.append({"name": block.name, "input": dict(block.input), "is_error": outcome.is_error})
                    result: dict[str, Any] = {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": outcome.content,
                    }
                    if outcome.is_error:
                        result["is_error"] = True
                    results.append(result)
                # All results go back in one user message.
                messages.append({"role": "user", "content": results})
                continue

            if response.stop_reason == "pause_turn":
                continue

            reply = "\n".join(b.text for b in response.content if b.type == "text").strip()
            return TurnResult(reply=reply, history=messages, tool_calls=tool_calls)

        raise fail("too many tool rounds in one turn")
