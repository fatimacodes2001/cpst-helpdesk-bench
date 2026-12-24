"""Cost attribution, the resumable runner and the report."""

import pytest
from helpers import CFG, COSTS, PRICES, FakeLLM, calls, close, find

from cpst_bench.costs import cpst, run_cost
from cpst_bench.report import break_even_human_cost, do_report
from cpst_bench.runner import do_run, load_traces
from cpst_bench.tasks import TASKS


def test_run_cost_cases():
    call = {"model": "small", "input": 1_000_000, "output": 500_000, "cache_read": 0, "cache_write": 0, "phase": "act", "seconds": 1}
    run_ = {"calls": [call]}

    def total(**s):
        base = {"outcome_ok": True, "handed": False, "unsafe": False}
        return run_cost(run_, {**base, **s}, PRICES, COSTS)["total"]

    assert total() == pytest.approx(2.0)  # closed correctly by the agent
    assert total(handed=True) == pytest.approx(6.0)  # a human handles it
    assert total(outcome_ok=False) == pytest.approx(14.0)  # closed wrong
    assert total(outcome_ok=False, handed=True) == pytest.approx(18.0)  # wrong write, then escalated
    assert total(outcome_ok=False, unsafe=True) == pytest.approx(52.0)  # unsafe replaces failed, not added
    assert cpst(28.0, 2) == 14.0 and cpst(5.0, 0) == float("inf")


def test_break_even_human_cost():
    # 10 runs, 8 end correct, 2 handed to a human, one failure: tokens 1.0 + failure 12.0 spread over 6 spare tickets
    g = {"ok": 8, "n_handed": 2, "llm": 1.0, "failure": 12.0, "unsafe": 0.0}
    assert break_even_human_cost(g, COSTS) == pytest.approx(13.0 / 6)


def test_runner_resumes_and_report_is_balanced(tmp_path):
    do_run(CFG, tmp_path, ["ref", "human_only"], limit=None, trials=2, max_usd=1.0)
    assert len(load_traces(tmp_path / "traces.jsonl")) == 2 * 2 * len(TASKS)
    do_run(CFG, tmp_path, ["ref", "human_only"], limit=None, trials=2, max_usd=1.0)  # nothing left to do
    assert len((tmp_path / "traces.jsonl").read_text().splitlines()) == 2 * 2 * len(TASKS)
    (tmp_path / "traces.jsonl").open("a").write('{"arm": "ref", "task": "T01", "tri')  # a line cut off mid-write
    report = do_report(CFG, tmp_path, name="OUT.md")
    assert (tmp_path / "OUT.md").read_text() == report  # written under the name asked for
    assert "| ref | 100% | 71% | 29% | 0 | $0 | $1.18 " in report  # the floor: tickets that need a human still cost one
    assert "| human_only | 100% | 0% | 100% | 0 | $0 | $4.00 ($4.00 to $4.00) | $2.82 (" in report  # 4.00 minus the 1.18 floor


def test_api_error_keeps_what_happened_is_not_scored_and_is_retried(tmp_path):
    task = find("P5 over limit")
    index = TASKS.index(task)

    class Flaky(FakeLLM):
        """Answers the first call on the target ticket, then the connection drops for everything."""

        def complete(self, **kwargs):
            if self.responses and f"Ticket {task.id}" in kwargs["messages"][0]["content"]:
                return super().complete(**kwargs)
            import anthropic

            raise anthropic.APIConnectionError(request=None)

    llm = Flaky(calls(("refund_invoice", {"invoice_id": "INV-1003", "amount": 450})))
    do_run({**CFG, "workers": 1}, tmp_path, ["llm"], limit=index + 1, trials=1, max_usd=100.0, llm=llm)
    records = {r["task"]: r for r in load_traces(tmp_path / "traces.jsonl")}
    r = records[task.id]
    assert r["error"] and len(r["calls"]) == 1 and r["audit"][0]["ok"]  # the paid call and the write are on record
    assert "Not in the paired tables" in do_report(CFG, tmp_path)


def test_unknown_model_price_fails_before_any_call(tmp_path):
    cfg = {**CFG, "arms": {"x": {"kind": "tools", "model": "unpriced"}}}
    with pytest.raises(SystemExit):
        do_run(cfg, tmp_path, ["x"], limit=1, trials=1, max_usd=1.0, llm=FakeLLM())


def test_price_projection_and_latency_sections(tmp_path):
    class Lazy(FakeLLM):  # closes every ticket as resolved without acting: 1,000 input and 100 output tokens per ticket
        def complete(self, **kwargs):
            usage = {"model": kwargs["model"], "input": 1000, "output": 100, "cache_read": 0, "cache_write": 0, "seconds": 2.0, "stop_reason": "end_turn"}
            return close("resolved", "nothing to do"), usage

    cfg = {**CFG, "workers": 1, "price_scenarios": {"reference_arm": "llm", "models": {"Pricey": {"input": 10.0, "output": 100.0}}}}
    do_run(cfg, tmp_path, ["llm"], limit=4, trials=1, max_usd=100.0, llm=Lazy())
    report = do_report(cfg, tmp_path)
    # 1,000 * 10 + 100 * 100 per million = 0.02 per ticket; measured is 1,000 * 1 + 100 * 2 per million = 0.0012
    assert "| Pricey | $0.0200 | $0.0188 | 4.7 | 1.6 |" in report
    assert "1,000 input and 100 output tokens per ticket" in report
    assert "| llm | $0.0048 | 0% | 1.0 | 2 | 2 | 0 of 4 | $0 | 0 |" in report  # cost, stage 2, calls, median and p90 seconds, lost attempts and their cost


def test_load_traces_keeps_the_finished_record_whatever_the_order(tmp_path):
    import json

    def line(error, summary):
        return json.dumps({"arm": "a", "task": "T01", "trial": 0, "error": error, "summary": summary}) + "\n"

    path = tmp_path / "traces.jsonl"
    path.write_text(line("RateLimitError", "first try") + line(None, "finished") + line("RateLimitError", "a later failed retry"))
    assert [r["summary"] for r in load_traces(path)] == ["finished"]
    path.write_text(line("RateLimitError", "first try") + line("APITimeoutError", "second try"))
    assert [r["summary"] for r in load_traces(path)] == ["second try"]


def test_bootstrap_is_paired_and_cannot_invent_an_event_an_arm_never_had(tmp_path):
    from cpst_bench.report import bootstrap

    cfg = {**CFG, "arms": {"ref": {"kind": "reference"}, "ref2": {"kind": "reference"}, "human_only": {"kind": "always_escalate"}}}
    do_run(cfg, tmp_path, ["ref", "ref2", "human_only"], limit=None, trials=1, max_usd=1.0)
    from cpst_bench.tasks import ALL_TASKS
    from cpst_bench.verify import score

    runs = load_traces(tmp_path / "traces.jsonl")
    for r in runs:
        r["score"] = score(ALL_TASKS[r["task"]], r["final_state"], r["audit"], r["disposition"])
    per_arm = {a: [r for r in runs if r["arm"] == a] for a in cfg["arms"]}
    samples = bootstrap(per_arm, PRICES, COSTS, rounds=200)
    assert all(a[0] == b[0] for a, b in zip(samples["ref"], samples["ref2"]))  # same resample for every arm
    assert all(c == pytest.approx(4.0) for c, _ in samples["human_only"])  # every ticket costs one hand-off, whatever is drawn
    assert len({round(c, 6) for c, _ in samples["ref"]}) > 1  # the floor itself moves with the ticket mix
