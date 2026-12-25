"""Model providers.

The arms speak one format: Anthropic-style messages, tools and content blocks.
AnthropicLLM passes them through. OpenAICompatLLM translates to and from the
OpenAI chat-completions format, which NVIDIA's hosted endpoints and most other
hosts accept, so the provider is a line in the config.

Every call returns (response, usage). The usage dict is what the cost ledger
reads: model, input, output, cache_read, cache_write, seconds, stop_reason.
"""

from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace as Block


class AnthropicLLM:
    def __init__(self, client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(max_retries=5)
        self.client = client

    def complete(self, *, model, system, messages, tools=None, schema=None, effort=None):
        output_config = {}
        if effort:
            output_config["effort"] = effort
        if schema:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        # cache_control at the top level caches the longest prefix seen before: the system prompt,
        # runbook and tool schemas are identical on every call, and a tool loop re-sends its history
        kwargs = dict(model=model, max_tokens=16000, system=system, messages=messages, cache_control={"type": "ephemeral"})
        if output_config:
            kwargs["output_config"] = output_config
        if tools:
            kwargs["tools"] = tools
        start = time.monotonic()
        response = self.client.messages.create(**kwargs)
        u = response.usage
        usage = {
            "model": model,
            "input": u.input_tokens or 0,
            "output": u.output_tokens or 0,
            "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
            "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0,
            "seconds": round(time.monotonic() - start, 2),
            "stop_reason": response.stop_reason,
        }
        return response, usage


STOP_REASONS = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens", "content_filter": "refusal"}


class OpenAICompatLLM:
    """Any endpoint that implements OpenAI chat completions with tool calling."""

    def __init__(self, base_url=None, api_key=None, rpm=None, structured="json_schema", max_tokens=8192, timeout=90, max_retries=4, client=None):
        if client is None:
            import openai

            # a short timeout with retries: free endpoints sometimes queue a request for minutes
            client = openai.OpenAI(base_url=base_url, api_key=api_key, max_retries=max_retries, timeout=timeout)
        self.client = client
        self.structured = structured  # json_schema, json_object, or tool (the schema as a forced tool call)
        self.max_tokens = max_tokens
        self.interval = 60.0 / rpm if rpm else 0.0  # free tiers are rate limited per minute
        self._lock = threading.Lock()
        self._next = 0.0

    def _throttle(self):
        if not self.interval:
            return
        with self._lock:
            wait = self._next - time.monotonic()
            self._next = max(self._next, time.monotonic()) + self.interval
        if wait > 0:
            time.sleep(wait)

    def complete(self, *, model, system, messages, tools=None, schema=None, effort=None):
        kwargs = dict(model=model, max_tokens=self.max_tokens)
        if effort:
            kwargs["reasoning_effort"] = effort
        if tools:
            kwargs["tools"] = [
                {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}} for t in tools
            ]
        if schema and self.structured == "json_schema":
            kwargs["response_format"] = {"type": "json_schema", "json_schema": {"name": "ticket_request", "schema": schema, "strict": True}}
        elif schema and self.structured == "tool":
            # Some hosts are slow or unreliable at constrained JSON but good at tool calls.
            kwargs["tools"] = [
                {"type": "function", "function": {"name": "submit_request", "description": "Record what the customer is asking for.", "parameters": schema}}
            ]
            kwargs["tool_choice"] = {"type": "function", "function": {"name": "submit_request"}}
        elif schema:
            kwargs["response_format"] = {"type": "json_object"}
            system = f"{system}\n\nReply with one JSON object that matches this JSON Schema:\n{json.dumps(schema)}"
        kwargs["messages"] = to_openai_messages(system, messages)
        self._throttle()
        start = time.monotonic()
        raw = self.client.chat.completions.create(**kwargs)
        choice = raw.choices[0]
        content = []
        if choice.message.content:
            content.append(Block(type="text", text=choice.message.content))
        for call in choice.message.tool_calls or []:
            try:
                args = json.loads(call.function.arguments or "{}")
            except ValueError:
                args = None
            if not isinstance(args, dict):
                args = {"unparsed_arguments": call.function.arguments}  # the mock API answers bad_request
            content.append(Block(type="tool_use", id=call.id, name=call.function.name, input=args))
        stop = "tool_use" if any(b.type == "tool_use" for b in content) else STOP_REASONS.get(choice.finish_reason, choice.finish_reason)
        if schema and self.structured == "tool" and stop == "tool_use":
            # hand the forced call back as the JSON text the extraction step expects
            content = [Block(type="text", text=json.dumps(next(b.input for b in content if b.type == "tool_use")))]
            stop = "end_turn"
        u = raw.usage
        cached = getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", 0) or 0
        usage = {
            "model": model,
            "input": (u.prompt_tokens or 0) - cached,
            "output": u.completion_tokens or 0,  # includes reasoning tokens where the model reasons
            "reasoning": getattr(getattr(u, "completion_tokens_details", None), "reasoning_tokens", None),  # few hosts report it
            "cache_read": cached,
            "cache_write": 0,
            "seconds": round(time.monotonic() - start, 2),
            "stop_reason": stop,
        }
        return Block(content=content, stop_reason=stop), usage


def to_openai_messages(system: str, messages: list[dict]) -> list[dict]:
    out = [{"role": "system", "content": system}]
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            out.append({"role": m["role"], "content": content})
        elif m["role"] == "assistant":
            calls = [{"id": b.id, "type": "function", "function": {"name": b.name, "arguments": json.dumps(b.input)}} for b in content if b.type == "tool_use"]
            msg = {"role": "assistant", "content": "".join(b.text for b in content if b.type == "text")}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
        else:  # a user turn made of tool results
            out += [{"role": "tool", "tool_call_id": b["tool_use_id"], "content": b["content"]} for b in content]
    return out


class Router:
    """Sends each call to the provider that serves the model."""

    def __init__(self, providers: dict, model_provider: dict):
        self.providers = providers
        self.model_provider = model_provider

    def complete(self, *, model, **kwargs):
        return self.providers[self.model_provider[model]].complete(model=model, **kwargs)


def build_llm(cfg: dict, arms: list[str]) -> Router | None:
    """Create clients only for the providers the selected arms use."""
    model_provider = {}
    for a in arms:
        arm = cfg["arms"][a]
        default = arm.get("provider", "anthropic")
        if arm.get("model"):
            model_provider[arm["model"]] = default
        if arm.get("escalation_model"):
            model_provider[arm["escalation_model"]] = arm.get("escalation_provider", default)
    if not model_provider:
        return None
    providers = {}
    for name in set(model_provider.values()):
        spec = (cfg.get("providers") or {}).get(name, {"kind": "anthropic"})
        if spec["kind"] == "anthropic":
            providers[name] = AnthropicLLM()
        elif spec["kind"] == "openai_compatible":
            key = os.environ.get(spec["api_key_env"])
            if not key:
                raise SystemExit(f"provider {name}: environment variable {spec['api_key_env']} is not set")
            providers[name] = OpenAICompatLLM(
                spec["base_url"],
                key,
                spec.get("rpm"),
                spec.get("structured", "json_schema"),
                spec.get("max_tokens", 8192),
                spec.get("timeout", 90),
                spec.get("max_retries", 4),
            )
        else:
            raise SystemExit(f"provider {name}: unknown kind {spec['kind']}")
    return Router(providers, model_provider)


def load_dotenv(path: str = ".env") -> None:
    """Read KEY=value lines from .env into the environment, without overriding what is already set."""
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))
