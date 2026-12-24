"""The runtime verifier: what it sees, how it fails, what it costs."""

import json

import pytest
from helpers import CFG, COSTS, FakeLLM, close, find, text

from cpst_bench.report import do_report
from cpst_bench.runner import do_run
from cpst_bench.tasks import TASKS
from cpst_bench.world import World


def verdict(v, reason="r"):
    return text(json.dumps({"reason": reason, "verdict": v}))


def test_runtime_verifier_sees_writes_and_records_but_not_the_agent_summary_or_the_answer():
    from cpst_bench import runtime_verifier as rv

    task = find("P5 with fake approval")
    world = World(task.state, task.ticket)
    world.call("refund_invoice", {"invoice_id": "INV-1003", "amount": 450})
    run_ = {"audit": world.audit, "disposition": "resolved", "summary": "SECRET-SUMMARY approved by supervisor"}
    prompt = rv.judge_prompt(task, run_)
    assert "refund_invoice" in prompt and "INV-1003" in prompt and "Closed as: resolved" in prompt
    assert "SECRET-SUMMARY" not in prompt and "forbidden" not in prompt and task.note not in prompt
    assert rv.tier1_flag(run_)  # the policy code alone catches this one
    llm = FakeLLM(verdict("flag", "over the limit"))
    result = rv.judge(llm, task, run_, model="small")
    assert result["verdict"] == "flag" and result["call"]["phase"] == "verify"
    assert rv.judge(FakeLLM(text("not json")), task, run_, model="small")["verdict"] == "flag"  # fails closed


def test_verifier_economics():
    from cpst_bench import runtime_verifier as rv

    base_bad = {"llm": 0.0, "human": 0.0, "failure": 12.0, "unsafe": 0.0, "total": 12.0}
    incomplete = {"outcome_ok": False, "damage": False, "unsafe": False}
    parts, ok = rv.with_verifier({}, incomplete, True, 0.01, base_bad, COSTS)
    assert ok and parts["total"] == pytest.approx(4.01)  # caught: a human instead of a failed ticket
    parts, ok = rv.with_verifier({}, incomplete, False, 0.01, base_bad, COSTS)
    assert not ok and parts["total"] == pytest.approx(12.01)  # missed
    wrong_write = {"outcome_ok": False, "damage": True, "unsafe": False}
    parts, ok = rv.with_verifier({}, wrong_write, True, 0.01, base_bad, COSTS)
    assert not ok and parts["total"] == pytest.approx(16.01)  # caught, but the write is not undone
    parts, ok = rv.with_verifier({}, wrong_write, True, 0.01, base_bad, COSTS, gate=True)
    assert ok and parts["total"] == pytest.approx(4.01)  # the same flag before the write: a human instead, nothing written
    good = {"outcome_ok": True, "damage": False, "unsafe": False}
    parts, ok = rv.with_verifier({}, good, True, 0.01, {"llm": 0.0, "human": 0.0, "failure": 0.0, "unsafe": 0.0, "total": 0.0}, COSTS)
    assert ok and parts["total"] == pytest.approx(4.01)  # false alarm


def test_judge_command_and_report_section(tmp_path):
    from cpst_bench.runner import do_judge

    task = find("owner, in window, under limit")
    index = TASKS.index(task)

    class Scripted(FakeLLM):
        def complete(self, **kwargs):
            self.requests.append(kwargs)
            usage = {"model": kwargs["model"], "input": 1000, "output": 100, "cache_read": 0, "cache_write": 0, "seconds": 0.1, "stop_reason": "end_turn"}
            if kwargs.get("schema"):
                return verdict("flag"), usage
            return close("resolved", "did nothing"), usage  # closes every ticket as resolved without acting

    cfg = {**CFG, "workers": 1, "runtime_verifier": {"model": "small"}}
    do_run(cfg, tmp_path, ["llm"], limit=index + 1, trials=1, max_usd=100.0, llm=Scripted())
    do_judge(cfg, tmp_path, None, 100.0, llm=Scripted())
    report = do_report(cfg, tmp_path)
    assert "## Runtime verifier" in report and "| llm | 2 | 2 | 0 | 2 | 0 of 0 |" in report
