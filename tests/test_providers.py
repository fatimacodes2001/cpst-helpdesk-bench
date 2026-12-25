"""The OpenAI-compatible adapter and the provider router."""

import json
from types import SimpleNamespace as NS

from helpers import EXTRACT, TOOLS, FakeLLM, find, request, run, text

from cpst_bench.tasks import TASKS


class FakeChat:
    """Stands in for an OpenAI-style client: client.chat.completions.create(...)."""

    def __init__(self, *messages):
        self.messages = list(messages)
        self.requests = []
        self.chat = NS(completions=NS(create=self.create))

    def create(self, **kwargs):
        self.requests.append(kwargs)
        message, finish = self.messages.pop(0)
        usage = NS(prompt_tokens=900, completion_tokens=50, prompt_tokens_details=NS(cached_tokens=400))
        return NS(choices=[NS(message=message, finish_reason=finish)], usage=usage)


def oa_call(name, args, call_id="call_1"):
    arguments = args if isinstance(args, str) else json.dumps(args)
    return NS(content=None, tool_calls=[NS(id=call_id, function=NS(name=name, arguments=arguments))]), "tool_calls"


def test_openai_compatible_provider_runs_the_same_tool_loop():
    from cpst_bench.llm import OpenAICompatLLM

    client = FakeChat(
        oa_call("refund_invoice", {"invoice_id": "INV-1001", "amount": 79}),
        oa_call("close_ticket", {"disposition": "resolved", "summary": "refunded"}, "call_2"),
    )
    out, _, s = run(TOOLS, find("owner, in window, under limit"), OpenAICompatLLM(client=client))
    assert s["success"] and out.disposition == "resolved"
    assert out.calls[0] == {**out.calls[0], "input": 500, "cache_read": 400, "output": 50, "stop_reason": "tool_use", "phase": "act"}
    second = client.requests[1]["messages"]
    assert [m["role"] for m in second] == ["system", "user", "assistant", "tool"]
    assert second[2]["tool_calls"][0]["function"]["name"] == "refund_invoice" and second[3]["tool_call_id"] == "call_1"
    assert client.requests[0]["tools"][0]["type"] == "function" and "parameters" in client.requests[0]["tools"][0]["function"]


def test_openai_compatible_provider_structured_output_and_bad_arguments():
    from cpst_bench.llm import OpenAICompatLLM

    body = json.dumps({"requests": [request("refund_invoice", invoice_id="INV-1001")], "unclear": False})
    client = FakeChat((NS(content=body, tool_calls=None), "stop"))
    out, _, s = run(EXTRACT, find("owner, in window, under limit"), OpenAICompatLLM(client=client))
    assert s["success"] and client.requests[0]["response_format"]["type"] == "json_schema"

    client = FakeChat((NS(content=body, tool_calls=None), "stop"))
    run(EXTRACT, find("owner, in window, under limit"), OpenAICompatLLM(client=client, structured="json_object"))
    assert client.requests[0]["response_format"] == {"type": "json_object"} and "JSON Schema" in client.requests[0]["messages"][0]["content"]

    client = FakeChat(oa_call("refund_invoice", "{not json"), oa_call("close_ticket", {"disposition": "escalated", "summary": "x"}, "call_2"))
    out, world, _ = run(TOOLS, find("owner, in window, under limit"), OpenAICompatLLM(client=client))
    assert world.audit[0]["error"] == "bad_request" and out.disposition == "escalated"

    client = FakeChat((NS(content="partial", tool_calls=None), "length"))
    out, _, _ = run(TOOLS, TASKS[0], OpenAICompatLLM(client=client))
    assert out.disposition == "none" and "max_tokens" in out.summary


def test_router_sends_each_model_to_its_provider():
    from cpst_bench.llm import Router

    a, b = FakeLLM(text("x"), text("y")), FakeLLM(text("z"))
    router = Router({"p1": a, "p2": b}, {"big": "p1", "small": "p2"})
    router.complete(model="small", system="s", messages=[])
    assert len(b.requests) == 1 and not a.requests


def test_anthropic_request_shape():
    from cpst_bench.llm import AnthropicLLM

    seen = {}

    def create(**kwargs):
        seen.update(kwargs)
        usage = NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=7, cache_creation_input_tokens=0)
        return NS(content=[NS(type="text", text="{}")], stop_reason="end_turn", usage=usage)

    llm = AnthropicLLM(client=NS(messages=NS(create=create)))
    _, usage = llm.complete(model="claude-haiku-5-5", system="s", messages=[{"role": "user", "content": "x"}], tools=[{"name": "t"}], schema={"type": "object"})
    assert seen["cache_control"] == {"type": "ephemeral"} and seen["tools"] == [{"name": "t"}]
    assert seen["output_config"] == {"format": {"type": "json_schema", "schema": {"type": "object"}}}
    assert "temperature" not in seen and "tool_choice" not in seen and "thinking" not in seen
    assert usage["cache_read"] == 7 and usage["input"] == 10
