"""A provider that plays back scripted turns. Used by the tests and for trying
the page without an API key (LLM_PROVIDER=fake)."""

from __future__ import annotations

from typing import Any

from ..tools import ToolSpec
from .base import ExecuteTool, LLMError, TurnResult

DEMO_REPLY = (
    "Olá! Esta demonstração está funcionando sem IA no momento, então eu só consigo dar esta resposta. "
    "Para ver a Aurora conversando de verdade, marcando consultas e chamando a equipe, "
    "assista ao vídeo do projeto em github.com/VictorCerezini/assistente-clinica."
)


class ScriptedProvider:
    """Each turn is a list of steps:

    ("tool", name, input)  - call a tool
    ("text", "...")        - part of the final reply
    ("error",)             - fail with LLMError (after any earlier tool steps)
    """

    name = "fake"

    def __init__(self, turns: list[list[tuple]] | None = None, default_reply: str = DEMO_REPLY):
        self.turns = list(turns or [])
        self.default_reply = default_reply
        self.calls: list[dict[str, Any]] = []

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
        self.calls.append({"system": system, "history": history, "context": context, "user_text": user_text})
        steps = self.turns.pop(0) if self.turns else [("text", self.default_reply)]
        messages = list(history) + [{"role": "user", "content": f"{context}\n{user_text}"}]
        tool_calls: list[dict[str, Any]] = []
        texts: list[str] = []
        for step in steps:
            kind = step[0]
            if kind == "tool":
                _, name, tool_input = step
                outcome = execute(name, tool_input)
                tool_calls.append({"name": name, "input": tool_input, "is_error": outcome.is_error, "result": outcome.content})
                messages.append({"role": "assistant", "content": f"[tool {name}]"})
                messages.append({"role": "user", "content": f"[result] {outcome.content}"})
            elif kind == "text":
                texts.append(step[1])
            elif kind == "error":
                raise LLMError("scripted failure", history=messages if tool_calls else None)
        reply = " ".join(texts)
        messages.append({"role": "assistant", "content": reply})
        return TurnResult(reply=reply, history=messages, tool_calls=tool_calls)
