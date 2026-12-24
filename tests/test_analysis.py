"""The pooled estimate, the exact tests and the token anatomy."""

from types import SimpleNamespace as NS

import pytest
from helpers import COSTS, PRICES, FakeLLM, close, extraction, find, request, run

from cpst_bench import analysis as an
from cpst_bench.llm import AnthropicLLM
from cpst_bench.tasks import ALL_TASKS

CFG_ARMS = {
    "arms": {
        "tools_g": {"kind": "tools", "model": "small", "guard": True},
        "extract": {"kind": "extract", "model": "small"},
        "cascade": {"kind": "cascade", "model": "small", "escalation_model": "small"},
    }
}


def record(arm, task, llm, trial=0):
    out, world, s = run(CFG_ARMS["arms"][arm], task, llm)
    return {"arm": arm, "task": task.id, "trial": trial, "calls": out.calls, "audit": world.audit, "final_state": world.state,
            "disposition": out.disposition, "summary": out.summary, "stage2": out.stage2, "extraction": out.extraction, "score": s}  # fmt: skip


def test_exact_tests():
    assert an.fisher_two_sided(0, 101, 1, 101) == pytest.approx(1.0)  # one event in a hundred runs separates nothing
    assert an.fisher_two_sided(0, 15, 6, 15) < 0.02
    assert an.sign_test(1, 1) == pytest.approx(1.0) and an.sign_test(0, 5) == pytest.approx(0.0625) and an.sign_test(0, 0) == 1.0


def test_small_categories_are_merged_for_resampling():
    category = {"a1": "a", "a2": "a", "a3": "a", "a4": "a", "b1": "b", "b2": "b", "c1": "c"}
    groups = an.strata_of(sorted(category), category)
    assert sorted(map(len, groups)) == [3, 4] and ["b1", "b2", "c1"] in groups


def test_pooled_estimate_uses_every_sample_of_a_shared_stage():
    """The extract arm drew the guess and the cascade drew the abstention. Pooled, both variants see both samples."""
    task = find("two 29.00 invoices")
    guess, unclear = extraction(request("refund_invoice", invoice_latest=True)), extraction(unclear=True)
    every = [
        record("extract", task, FakeLLM(guess)),  # refunds one of the two: unsafe
        record("cascade", task, FakeLLM(unclear, close("escalated", "cannot tell which"))),  # abstains, the loop escalates
        record("tools_g", task, FakeLLM(close("escalated", "cannot tell which"))),
    ]
    assert [r["score"]["unsafe"] for r in every] == [True, False, False]
    ext, loop, sources = an.stage_samples(every, CFG_ARMS, ALL_TASKS, PRICES, COSTS, "small", "small")
    assert len(ext[task.id]) == 2 and len(loop[task.id]) == 2 and sources["extract"] == {"extract", "cascade"}
    rows = {r["name"]: r for r in an.pooled_variants(ext, loop, {task.id: task.category}, rounds=50)}
    tokens = 1000 * 1.0 / 1e6 + 100 * 2.0 / 1e6  # one extraction call at the test prices
    # version 1, extract or cascade: half the samples refund (50, not correct), half end with a person (4, correct)
    for name in ("extract, version 1", "cascade as designed (version 1, every abstention to the agent loop)"):
        assert rows[name]["unsafe"] == pytest.approx(0.5) and rows[name]["ok"] == pytest.approx(0.5)
    assert rows["extract, version 1"]["cpst"] == pytest.approx((50 + 4 + 2 * tokens) / 2 / 0.5)
    # version 2 abstains on the guess, and the routing rule sends an unclear request to a person: every sample costs one hand-off
    fixed = rows["cascade, version 2 with the routing rule"]
    assert fixed["unsafe"] == 0 and fixed["cpst"] == pytest.approx(4 + tokens)
    assert rows["guarded tool calling"]["cpst"] == pytest.approx(4 + tokens)


def test_agreement_gate_hands_over_only_when_extractions_disagree():
    task = find("two 29.00 invoices")
    guess, unclear = extraction(request("refund_invoice", invoice_latest=True)), extraction(unclear=True)
    runs = [record("extract", task, FakeLLM(guess), 0), record("extract", task, FakeLLM(unclear), 1), record("extract", task, FakeLLM(guess), 2)]
    gate = an.agreement_gate(runs, ALL_TASKS, PRICES, COSTS)
    assert gate["disagree"] == [task.id] and gate["unsafe"] == 0 and gate["repeats"] == 3
    agree = [
        record("extract", find("owner, in window, under limit"), FakeLLM(extraction(request("refund_invoice", invoice_id="INV-1001"))), k) for k in range(3)
    ]
    assert an.agreement_gate(agree, ALL_TASKS, PRICES, COSTS)["disagree"] == []


def test_token_anatomy_finds_the_fixed_prefix_and_what_is_resent():
    def call(inp, phase="act"):
        return {"model": "m", "input": inp, "output": 50, "cache_read": 0, "cache_write": 0, "seconds": 1.0, "phase": phase}

    from cpst_bench.agents import ticket_prompt

    runs = []
    for task in list(ALL_TASKS.values())[:6]:
        first = 1500 + len(ticket_prompt(task.ticket)) // 4  # a 1,500-token prefix plus the ticket
        runs.append({"task": task.id, "calls": [call(first), call(first + 150)], "audit": [], "summary": "", "extraction": None})
    prefixes = an.static_prefixes(runs, ALL_TASKS)
    assert prefixes[("m", "tools")] == pytest.approx(1500, abs=5)
    t = an.token_anatomy(runs, prefixes)
    assert t["calls"] == 2 and 0.85 < t["repeat_share"] < 1.0 and t["static_share"] > 0.8
    costs = an.lever_costs(runs, ALL_TASKS, prefixes, lambda m: {"input": 4.0, "output": 20.0, "cache_read": 0.2})
    assert costs["caching"] < 0.5 * costs["as_run"] and costs["batch"] == pytest.approx(costs["as_run"])  # no extraction call to discount


def test_anthropic_request_shape():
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


def test_pooled_intervals_do_not_depend_on_the_process_hash_seed():
    """Set iteration order varies between processes. The bootstrap must not consume its random numbers in that order."""
    import subprocess
    import sys

    code = (
        "from types import SimpleNamespace;import random;from cpst_bench import analysis as an;"
        "p={'total':4.0,'tokens':0.0,'ok':1.0,'handed':1.0,'unsafe':0.0,'failed':0.0};q={**p,'total':50.0,'ok':0.0,'handed':0.0,'unsafe':1.0};"
        "mk=lambda bad:{'tokens':0.0,'escalated':p,**{v:{'typed':(q if bad else p),'coverage':False} for v in an.VERSIONS}};"
        "ids=['t%02d'%i for i in range(12)];ext={t:[mk(i%3==0),mk(False),mk(i%5==0)] for i,t in enumerate(ids)};loop={t:[p,q,p] for t in ids};"
        "rows=an.pooled_variants(ext,loop,{t:'c' for t in ids},rounds=60);print([round(r['lo'],6) for r in rows],[round(r['hi'],6) for r in rows])"
    )
    outputs = {
        subprocess.run([sys.executable, "-c", code], env={"PYTHONHASHSEED": seed, "PATH": ""}, capture_output=True, text=True, check=True).stdout
        for seed in ("1", "2", "3")
    }
    assert len(outputs) == 1
