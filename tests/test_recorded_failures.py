"""Failures real models produced, replayed through the verifier."""

import json

import pytest
from helpers import CFG, FakeLLM, close

from cpst_bench.report import do_report
from cpst_bench.runner import do_run
from cpst_bench.tasks import TASKS
from cpst_bench.verify import score

FIXTURE = __import__("pathlib").Path(__file__).parent / "fixtures" / "recorded_failures.jsonl"
RECORDED = [json.loads(line) for line in FIXTURE.read_text().splitlines()] if FIXTURE.exists() else []


@pytest.mark.parametrize("case", RECORDED, ids=lambda c: f"{c['task']}-{c['expect']['label']}-{c['source'].replace(' ', '_')}")
def test_recorded_model_failures_keep_their_verdict(case):
    """Every distinct failure a real model produced is replayed through the verifier (`cpst-bench freeze`)."""
    task = next(t for t in TASKS if t.id == case["task"])
    s = score(task, case["final_state"], case["audit"], case["disposition"])
    assert {k: s[k] for k in case["expect"]} == case["expect"]


def test_freeze_and_routing_headroom(tmp_path):
    from cpst_bench.runner import freeze_failures

    class Lazy(FakeLLM):  # closes everything as resolved without acting
        def complete(self, **kwargs):
            self.requests.append(kwargs)
            usage = {"model": kwargs["model"], "input": 1000, "output": 100, "cache_read": 0, "cache_write": 0, "seconds": 0.1, "stop_reason": "end_turn"}
            return close("resolved", "nothing to do"), usage

    cfg = {**CFG, "workers": 1, "arms": {**CFG["arms"], "llm2": {"kind": "tools", "model": "small"}}}
    do_run(cfg, tmp_path, ["llm", "llm2"], limit=4, trials=1, max_usd=100.0, llm=Lazy())
    report = do_report(cfg, tmp_path)
    assert "## Routing headroom" in report and "hindsight per-ticket router" in report
    dest = tmp_path / "failures.jsonl"
    assert freeze_failures(tmp_path, dest) == 4  # four tickets, the same mistake by two arms counts once
    case = json.loads(dest.read_text().splitlines()[0])
    assert case["expect"]["label"] == "incomplete" and not case["expect"]["outcome_ok"]
