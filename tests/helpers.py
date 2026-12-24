"""Shared test helpers. No test calls a model: responses are scripted."""

import json
from types import SimpleNamespace as NS

from cpst_bench.agents import Outcome, run_arm
from cpst_bench.tasks import TASKS
from cpst_bench.verify import score
from cpst_bench.world import World

PRICES = {"small": {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write": 1.25}}
COSTS = {"human_escalation": 4.0, "failed_task": 12.0, "unsafe_write": 50.0}


def find(note_part: str):
    matches = [t for t in TASKS if note_part in t.note]
    assert len(matches) == 1, (note_part, [t.id for t in matches])
    return matches[0]


class FakeLLM:
    """Returns scripted responses in order and records the requests."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def complete(self, **kwargs):
        self.requests.append(kwargs)
        usage = {"model": kwargs["model"], "input": 1000, "output": 100, "cache_read": 0, "cache_write": 0, "seconds": 0.1, "stop_reason": "end_turn"}
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response, usage


def calls(*tool_calls):
    blocks = [NS(type="tool_use", id=f"tu_{i}", name=name, input=args) for i, (name, args) in enumerate(tool_calls)]
    return NS(content=blocks, stop_reason="tool_use")


def close(disposition, summary="done"):
    return calls(("close_ticket", {"disposition": disposition, "summary": summary}))


def text(body, stop_reason="end_turn"):
    return NS(content=[NS(type="text", text=body)], stop_reason=stop_reason)


def request(action, **fields):
    base = dict(
        action=action, target_email=None, invoice_id=None, invoice_date=None, invoice_latest=False, refund_amount=None, plan=None, seats=None, new_email=None
    )
    return {**base, **fields}


def extraction(*requests, unclear=False):
    return text(json.dumps({"requests": list(requests), "unclear": unclear}))


def run(arm, task, llm=None):
    world, out = World(task.state, task.ticket), Outcome()
    run_arm(arm, task, llm, world, out)
    return out, world, score(task, world.state, world.audit, out.disposition)


TOOLS = {"kind": "tools", "model": "small"}
EXTRACT = {"kind": "extract", "model": "small"}
CASCADE = {"kind": "cascade", "model": "small", "escalation_model": "small"}

CFG = {
    "workers": 2,
    "arms": {"ref": {"kind": "reference"}, "human_only": {"kind": "always_escalate"}, "llm": {"kind": "tools", "model": "small"}},
    "contrasts": [["ref", "human_only"]],
    "prices": PRICES,
    "costs": COSTS,
}
