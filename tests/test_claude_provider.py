"""The Claude provider's tool loop, with a stand-in for the Anthropic client."""

import copy

import pytest
from anthropic.types.beta import BetaMessage

from app.llm.base import LLMError
from app.llm.claude import ClaudeProvider
from app.tools import TOOL_SPECS, ToolOutcome


def message(stop_reason, content, stop_details=None):
    return BetaMessage.model_validate({
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "stop_details": stop_details,
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "content": content,
    })


class FakeClient:
    """Records each request and answers with the next prepared message."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.beta = self
        self.messages = self

    def create(self, **params):
        self.requests.append(copy.deepcopy(params))
        return self.responses.pop(0)


THINKING = {"type": "thinking", "thinking": "", "signature": "sig-abc"}
TOOL_USE = {
    "type": "tool_use",
    "id": "toolu_1",
    "name": "check_available_slots",
    "input": {"date": "2026-12-07", "service_id": "limpeza"},
}


def run(provider, history=None, executed=None):
    def execute(name, tool_input):
        if executed is not None:
            executed.append((name, tool_input))
        return ToolOutcome('{"free_times": ["14:00"]}')

    return provider.run_turn(
        system="SYSTEM",
        history=history or [],
        context="[Contexto: agora é sexta-feira]",
        user_text="Tem horário segunda?",
        tools=TOOL_SPECS,
        execute=execute,
    )


def test_tool_loop_replays_blocks_unchanged_and_returns_text():
    client = FakeClient([
        message("tool_use", [THINKING, {"type": "text", "text": "Vou ver."}, TOOL_USE]),
        message("end_turn", [{"type": "text", "text": "Tenho 14:00 livre."}]),
    ])
    executed = []
    result = run(ClaudeProvider("claude-opus-5-5", "low", client=client), executed=executed)

    assert result.reply == "Tenho 14:00 livre."
    assert executed == [("check_available_slots", {"date": "2026-12-07", "service_id": "limpeza"})]

    second = client.requests[1]["messages"]
    assert second[0]["content"][0]["text"].startswith("[Contexto")
    assert second[1] == {"role": "assistant", "content": [THINKING, {"type": "text", "text": "Vou ver."}, TOOL_USE]}
    assert second[2] == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": '{"free_times": ["14:00"]}'},
    ]}
    # Final history = request history + the final assistant message.
    assert result.history[:3] == second
    assert result.history[3]["role"] == "assistant"


def test_request_shape_for_opus():
    client = FakeClient([message("end_turn", [{"type": "text", "text": "Oi"}])])
    run(ClaudeProvider("claude-opus-5-5", "low", client=client))
    params = client.requests[0]
    assert params["model"] == "claude-opus-5-5"
    assert params["output_config"] == {"effort": "low"}
    assert params["cache_control"] == {"type": "ephemeral"}
    assert params["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
    assert params["fallbacks"] == "default"
    assert set(params["betas"]) == {"thinking-binding-controls-2026-08-01", "server-side-fallback-2026-07-01"}
    assert all(t["strict"] for t in params["tools"])
    assert all(t["input_schema"]["additionalProperties"] is False for t in params["tools"])
    assert "tool_choice" not in params


def test_haiku_5_5_drops_stale_thinking_but_has_no_fallback():
    client = FakeClient([message("end_turn", [{"type": "text", "text": "Oi"}])])
    run(ClaudeProvider("claude-haiku-5-5", "low", client=client))
    params = client.requests[0]
    assert params["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assert params["betas"] == ["thinking-binding-controls-2026-08-01"]
    assert "fallbacks" not in params


def test_older_models_get_no_beta_features():
    client = FakeClient([message("end_turn", [{"type": "text", "text": "Oi"}])])
    run(ClaudeProvider("claude-haiku-4-5", "low", client=client))
    params = client.requests[0]
    assert "betas" not in params
    assert "fallbacks" not in params
    assert "thinking" not in params


def test_refusal_raises_without_history():
    client = FakeClient([message("refusal", [], stop_details={"type": "refusal", "category": None, "explanation": None})])
    with pytest.raises(LLMError) as info:
        run(ClaudeProvider("claude-opus-5-5", client=client))
    assert info.value.history is None


def test_refusal_after_a_tool_keeps_history_up_to_the_results():
    client = FakeClient([
        message("tool_use", [TOOL_USE]),
        message("refusal", []),
    ])
    with pytest.raises(LLMError) as info:
        run(ClaudeProvider("claude-opus-5-5", client=client))
    history = info.value.history
    assert history[-1]["role"] == "user"
    assert history[-1]["content"][0]["type"] == "tool_result"


def test_tool_errors_are_flagged():
    client = FakeClient([
        message("tool_use", [TOOL_USE]),
        message("end_turn", [{"type": "text", "text": "Esse serviço não existe."}]),
    ])
    provider = ClaudeProvider("claude-opus-5-5", client=client)
    provider.run_turn(
        system="S", history=[], context="c", user_text="u", tools=TOOL_SPECS,
        execute=lambda name, args: ToolOutcome("Serviço inválido", is_error=True),
    )
    result_block = client.requests[1]["messages"][-1]["content"][0]
    assert result_block["is_error"] is True


def test_endless_tool_calls_stop():
    client = FakeClient([message("tool_use", [TOOL_USE]) for _ in range(10)])
    with pytest.raises(LLMError, match="too many tool rounds"):
        run(ClaudeProvider("claude-opus-5-5", client=client))
