"""What every LLM provider must offer to the assistant."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from ..tools import ToolOutcome, ToolSpec

ExecuteTool = Callable[[str, dict[str, Any]], ToolOutcome]


class LLMError(Exception):
    """The AI could not produce a reply (network, quota, refusal...).

    If tools already ran in this turn (a booking may exist now), `history`
    holds the valid history up to the last tool results, so the caller can
    save it and the AI remembers what happened. Otherwise it is None and the
    caller keeps the old history.
    """

    def __init__(self, message: str, history: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.history = history


@dataclass
class TurnResult:
    reply: str
    # Full provider-native history after this turn. Saved as-is and sent back
    # unchanged next turn (append-only), so the provider can keep its own block
    # formats (thinking blocks, tool calls...).
    history: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


class LLMProvider(Protocol):
    name: str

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
        """Answer one user message, calling tools as needed.

        `context` is a short note added to the user message (current date and
        time, notes from a human agent). Raise LLMError when no reply can be
        produced; in that case the caller keeps the old history.
        """
        ...
