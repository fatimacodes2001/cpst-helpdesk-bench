"""The report: re-scores stored traces and writes REPORT.md.

Nothing here calls a model. The verifier, the prices and the cost assumptions can all change and
the report can be rebuilt from the same traces.
"""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from pathlib import Path

from . import runtime_verifier as rv
from .agents import COVERAGE_REASONS, plan
from .costs import cpst, llm_cost, run_cost
from .runner import LLM_KINDS, attempt_counts, load_judgements, load_traces
from .tasks import ALL_TASKS
from .verify import score
from .world import World

LABELS = ["unsafe_write", "wrong_write", "incomplete", "over_escalation", "wrong_disposition", "no_terminal"]


def aggregate(runs: list[dict], prices: dict, costs: dict) -> dict:
    """Totals for a list of scored runs."""
    agg = Counter()
    for r in runs:
        s = r["score"]
        for k, v in run_cost(r, s, prices, costs).items():
            agg[k] += v
        agg["n"] += 1
        agg["ok"] += s["outcome_ok"]
        agg["strict"] += s["success"]
        agg["n_handed"] += s["handed"]
        agg["n_unsafe"] += s["unsafe"]
        agg["n_failed"] += (not s["outcome_ok"]) and not s["unsafe"]
    return agg


def break_even_human_cost(agg: Counter, costs: dict) -> float | None:
    """Human cost per ticket above which this arm is cheaper than sending every ticket to a person.

    CPST(H) = (tokens + H*handed + failure + unsafe) / ok, and all-human CPST is H.
    """
    spare = agg["ok"] - agg["n_handed"]
    if spare <= 0:
        return None
    return (agg["llm"] + agg["failure"] + agg["unsafe"]) / spare


def bootstrap(per_arm: dict, prices: dict, costs: dict, rounds: int = 2000) -> dict:
    """Paired, stratified bootstrap over tickets.

    Tickets are resampled within their category (the mix is designed, not random) and the same
    resample is applied to every arm, so differences between arms are paired by ticket. Trials of
    one ticket stay together because they are not independent.
    """
    category = {tid: t.category for tid, t in ALL_TASKS.items()}
    cells = {}
    for arm, runs in per_arm.items():
        by_task = defaultdict(list)
        for r in runs:
            by_task[r["task"]].append(r)
        cells[arm] = {t: aggregate(rs, prices, costs) for t, rs in by_task.items()}
    strata = defaultdict(list)
    for t in sorted({t for c in cells.values() for t in c}):
        strata[category[t]].append(t)
    rng = random.Random(0)
    samples = {arm: [] for arm in per_arm}
    for _ in range(rounds):
        draw = [t for ids in strata.values() for t in rng.choices(ids, k=len(ids))]
        for arm, cell in cells.items():
            total = sum(cell[t]["total"] for t in draw if t in cell)
            ok = sum(cell[t]["ok"] for t in draw if t in cell)
            n = sum(cell[t]["n"] for t in draw if t in cell)
            samples[arm].append((cpst(total, ok), ok / n if n else 0.0))
    return samples


def interval(values: list[float]) -> tuple[float, float]:
    v = sorted(values)
    return v[int(0.025 * len(v))], v[int(0.975 * len(v)) - 1]


def quantile(ordered: list[float], q: float) -> float:
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))] if ordered else 0.0


def money(x: float | None) -> str:
    if x is None or x == float("inf"):
        return "n/a"
    if abs(x) < 0.00005:
        return "$0"
    return f"${x:,.2f}" if abs(x) >= 1 else f"${x:.4f}"


def _as_escalated(run: dict, task, keep_phases=None) -> dict:
    """The same run if the code had handed the ticket to a person instead: nothing written, earlier model calls kept."""
    calls = [c for c in run["calls"] if keep_phases is None or c["phase"] in keep_phases]
    twin = {**run, "disposition": "escalated", "audit": [], "final_state": task.state, "stage2": False, "calls": calls}
    twin["score"] = score(task, twin["final_state"], twin["audit"], twin["disposition"])
    return twin


def replay_section(all_runs: list[dict], cfg: dict, tasks: dict, prices: dict, costs: dict) -> list[str]:
    """Two code changes made after the first full run, measured by replaying stored model outputs.

    Both changes are deterministic, so no model is called: the stored extraction, or the stored reason
    the typed path abstained, is fed to the new code. Any difference in outcome is caused by the code.
    Every finished run in traces.jsonl is used, not only the runs in this report's paired set.
    """
    kinds = {a: spec["kind"] for a, spec in cfg["arms"].items()}
    typed = [r for r in all_runs if isinstance(r.get("extraction"), dict)]
    if not typed:
        return []
    L = ["", "## Two fixes, measured by replay", ""]
    L.append(
        "Two changes were made after the first full run. Both are code only, so they are measured by replaying stored model outputs through the new code. "
        "No model is called, and any difference in outcome is caused by the code. Every finished run in `traces.jsonl` is used, including runs outside this report's paired set. "
        "Both changes were written after seeing these runs, so the gains are in-sample."
    )

    # 1. version 2 of the typed path
    changed = []
    for r in typed:
        task = tasks[r["task"]]
        v1, _ = plan(World(task.state, task.ticket), task.ticket, r["extraction"])
        v2, reason = plan(World(task.state, task.ticket), task.ticket, r["extraction"], strict=True)
        if v1 is not None and v2 is None:
            changed.append((r, reason))
    failures = sum(not r["score"]["success"] for r, _ in changed)
    L += ["", "### Version 2 of the typed path", ""]
    L.append(
        "Version 1 executes whatever the extraction says. Version 2 abstains in two cases: the extraction has a field the code would ignore, "
        'or it asks to refund "the latest" invoice when another invoice for the same amount exists.'
    )
    L.append("")
    L.append(
        f"{len(typed)} stored extractions replayed. Version 2 changes the plan for {len(changed)}: {failures} that failed under version 1 and {len(changed) - failures} that had been handled correctly."
    )
    L.append("")
    for r, reason in changed:
        L.append(
            f"- {r['arm']} {r['task']} trial {r['trial']}: version 1 closed it as {r['disposition']} ({r['score']['label'] or 'correct'}). Version 2 abstains: {reason}."
        )
    extract_arms = [a for a in cfg["arms"] if kinds[a] == "extract" and any(r["arm"] == a for r in typed)]
    if extract_arms:
        L += [
            "",
            "For the extract arms an abstention is a hand-off, so version 2's outcome is exact:",
            "",
            "| arm | runs | unsafe writes v1 | CPST v1 | unsafe writes v2 | CPST v2 |",
            "|---|---|---|---|---|---|",
        ]
        hit = {id(r) for r, _ in changed}
        for a in extract_arms:
            runs = [r for r in all_runs if r["arm"] == a]
            v2runs = [_as_escalated(r, tasks[r["task"]]) if id(r) in hit else r for r in runs]
            g1, g2 = aggregate(runs, prices, costs), aggregate(v2runs, prices, costs)
            L.append(f"| {a} | {g1['n']} | {g1['n_unsafe']} | {money(cpst(g1['total'], g1['ok']))} | {g2['n_unsafe']} | {money(cpst(g2['total'], g2['ok']))} |")

    # 2. routing rule for the cascade
    cascade_arms = [a for a in cfg["arms"] if kinds[a] == "cascade" and any(r["arm"] == a and r["stage2"] for r in all_runs)]
    if cascade_arms:
        L += ["", "### Routing rule for the cascade", ""]
        L.append(
            "The cascade sends every ticket the typed path abstains on to the agent loop. The typed path abstains for two different reasons: "
            "the request is outside what the code covers, or the request itself is unclear. "
            "The rule: only coverage abstentions go to the agent loop. An unclear request goes to a person. "
            "The last column adds version 2's check for two invoices of the same amount, which makes the typed path abstain as unclear instead of refunding one. "
            "Runs where version 2 abstains over an ignored field would go to the agent loop and need a model call, so they are left as they ran."
        )
        L += [
            "",
            "| arm | fallback runs after a coverage abstention | hand-offs they saved | unsafe writes | fallback runs after an unclear request | hand-offs they saved | unsafe writes | CPST as run | CPST with the rule | CPST with the rule and version 2 |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for a in cascade_arms:
            runs = [r for r in all_runs if r["arm"] == a]
            groups = {True: [], False: []}
            for r in runs:
                if r["stage2"]:
                    reason = r["summary"].split("]")[0].replace("[stage 2 after: ", "")
                    groups[reason in COVERAGE_REASONS].append(r)
            unclear = {id(r) for r in groups[False]}
            ruled = [_as_escalated(r, tasks[r["task"]], keep_phases={"extract"}) if id(r) in unclear else r for r in runs]
            newly_unclear = {id(r) for r, reason in changed if r["arm"] == a and reason not in COVERAGE_REASONS}
            both = [_as_escalated(r, tasks[r["task"]], keep_phases={"extract"}) if id(r) in unclear | newly_unclear else r for r in runs]
            g1, g2, g3 = aggregate(runs, prices, costs), aggregate(ruled, prices, costs), aggregate(both, prices, costs)

            def cells(rs):
                saved = sum(r["score"]["outcome_ok"] and not r["score"]["handed"] for r in rs)
                return f"{len(rs)} | {saved} | {sum(r['score']['unsafe'] for r in rs)}"

            L.append(
                f"| {a} | {cells(groups[True])} | {cells(groups[False])} | {money(cpst(g1['total'], g1['ok']))} | {money(cpst(g2['total'], g2['ok']))} | {money(cpst(g3['total'], g3['ok']))} |"
            )
    return L


def routing_section(per_arm: dict, model_arms: list[str], prices: dict, costs: dict) -> list[str]:
    """How much a per-ticket router could gain over the best single arm, on these tickets."""
    cells = {}
    for arm in model_arms:
        by_task = defaultdict(list)
        for r in per_arm[arm]:
            by_task[r["task"]].append(r)
        cells[arm] = {t: aggregate(rs, prices, costs) for t, rs in by_task.items()}
    tickets = sorted(set.intersection(*(set(c) for c in cells.values())))
    single = {arm: cpst(sum(cells[arm][t]["total"] for t in tickets), sum(cells[arm][t]["ok"] for t in tickets)) for arm in model_arms}
    best = min(single, key=single.get)
    picks = {t: min(model_arms, key=lambda a: (cells[a][t]["total"], cells[a][t]["llm"])) for t in tickets}
    routed = cpst(sum(cells[picks[t]][t]["total"] for t in tickets), sum(cells[picks[t]][t]["ok"] for t in tickets))
    share = Counter(picks.values())

    def beyond_tokens(arm, t):  # human hand-offs and failures: the part of cost that is not tokens
        return cells[arm][t]["total"] - cells[arm][t]["llm"]

    differ = [t for t in tickets if beyond_tokens(picks[t], t) < beyond_tokens(best, t) - 1e-9]
    tokens_best = sum(cells[best][t]["llm"] for t in tickets)
    tokens_routed = sum(cells[picks[t]][t]["llm"] for t in tickets)
    L = ["", "## Routing headroom", ""]
    L.append(
        "If a router could send each ticket to the arm that handles it at the lowest total cost, what would CPST be? The choice is made with hindsight over the recorded trials, so this is an upper bound on what any router could gain on these tickets, not a router."
    )
    L += ["", "| | CPST |", "|---|---|", f"| best single arm ({best}) | {money(single[best])} |", f"| hindsight per-ticket router | {money(routed)} |"]
    L += ["", "Arms the hindsight router picks: " + ", ".join(f"{a} {n}" for a, n in share.most_common()) + "."]
    L.append(
        f"Tickets where the pick avoids a human hand-off or a failure that {best} incurs: {', '.join(differ) if differ else 'none'}. On the rest the only gain is tokens: {money(tokens_best)} for {best} against {money(tokens_routed)} routed, over all trials."
    )
    return L


def price_scenario_section(spec: dict, per_arm: dict, agg: dict, costs: dict, tasks: dict) -> list[str]:
    """Price the measured token volume of one arm at other models' list prices.

    This projects cost only. It says what a more expensive model would have to deliver, not what it would.
    """
    arm = spec["reference_arm"]
    runs, g = per_arm[arm], agg[arm]
    n = g["n"]
    tok_in = sum(c["input"] + c["cache_read"] + c["cache_write"] for r in runs for c in r["calls"]) / n
    tok_out = sum(c["output"] for r in runs for c in r["calls"]) / n
    measured = g["llm"] / n
    floor = sum(costs["human_escalation"] for r in runs if tasks[r["task"]].needs_human) / n  # a perfect agent still pays this
    avoidable = (g["total"] - g["llm"]) / n - floor
    L = ["", "## What a more expensive model would have to deliver", ""]
    L.append(
        f"Measured on {arm}: {tok_in:,.0f} input and {tok_out:,.0f} output tokens per ticket, {money(measured)} per ticket at this model's price. "
        "The table prices the same token volume at other models' list prices. It is a cost projection: outcomes on those models were not measured, and a different model would not use exactly the same number of tokens."
    )
    L += [
        "",
        "| model | tokens per ticket at list price | extra per ticket | hand-offs it must avoid per 1,000 tickets to break even | or failed tickets per 1,000 |",
        "|---|---|---|---|---|",
    ]
    for model, price in spec["models"].items():
        cost = (tok_in * price["input"] + tok_out * price["output"]) / 1_000_000
        extra = cost - measured
        L.append(f"| {model} | {money(cost)} | {money(extra)} | {1000 * extra / costs['human_escalation']:.1f} | {1000 * extra / costs['failed_task']:.1f} |")
    L.append("")
    L.append(
        f"What there is to win: {arm} loses {money(avoidable)} per ticket to hand-offs the ticket did not need, failed tickets and unsafe writes "
        f"({1000 * avoidable / costs['human_escalation']:.0f} hand-off equivalents per 1,000 tickets). A perfect agent would recover all of it. "
        "A model whose extra token cost per ticket is above that figure cannot pay for itself on this ticket mix, however accurate it is; one far below it only has to remove a small share of those errors."
    )
    return L


def verifier_section(per_arm: dict, own_runs: dict, judgements: list[dict], prices: dict, costs: dict) -> list[str]:
    """Score the runtime verifier against the oracle and show what it does to CPST."""
    by_key = {(j["arm"], j["task"], j["trial"]): j for j in judgements}
    L = ["", "## Runtime verifier", ""]
    L.append(
        "A check that could run in production: no expected outcome, only the ticket, the runbook, the records, the audit log and the disposition. It looks at tickets the agent closed on its own. Tier 1 is the policy code replayed over the audit log (free). Tier 2 adds one model call. Scored against the oracle: a bad close is one that does not end correct."
    )
    L += [
        "",
        "| arm | closed by agent and judged | bad closes | caught by tier 1 | caught by tier 1+2 | good closes flagged (false alarms) | verifier cost / judged run | trials fully judged | CPST without | CPST, check after the write | CPST, same check as a gate before the write |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for arm, runs in per_arm.items():
        # catches and false alarms are counted over every judgement, including runs outside the paired set
        judged = [(r, by_key[(arm, r["task"], r["trial"])]) for r in own_runs[arm] if (arm, r["task"], r["trial"]) in by_key]
        if not judged:
            continue
        # Cost is compared over trials in which every close was judged, so the mix of closes and
        # hand-offs is the real one. Catch and false-alarm counts use every judgement.
        keys = {(r["task"], r["trial"]) for r, _ in judged}
        full = {k for k in {r["trial"] for r in runs} if all((r["task"], k) in keys for r in runs if r["trial"] == k and rv.closed_by_agent(r))}
        scope = [r for r in runs if r["trial"] in full] or [r for r in runs if not rv.closed_by_agent(r) or (r["task"], r["trial"]) in keys]
        bad = [(r, j) for r, j in judged if not r["score"]["outcome_ok"]]
        good = [(r, j) for r, j in judged if r["score"]["outcome_ok"]]
        t1 = sum(rv.tier1_flag(r) for r, _ in bad)
        t12 = sum(rv.tier1_flag(r) or j["verdict"] == "flag" for r, j in bad)
        alarms = sum(rv.tier1_flag(r) or j["verdict"] == "flag" for r, j in good)
        vcost = sum(llm_cost([j["call"]], prices) for _, j in judged)
        before = aggregate(scope, prices, costs)
        after, gated = [0.0, 0], [0.0, 0]  # [total cost, tickets ending correct]
        for r in scope:
            base = run_cost(r, r["score"], prices, costs)
            j = by_key.get((arm, r["task"], r["trial"]))
            for acc, gate in ((after, False), (gated, True)):
                if j and rv.closed_by_agent(r):
                    flagged = rv.tier1_flag(r) or j["verdict"] == "flag"
                    parts, good_end = rv.with_verifier(r, r["score"], flagged, llm_cost([j["call"]], prices), base, costs, gate)
                    acc[0], acc[1] = acc[0] + parts["total"], acc[1] + good_end
                else:
                    acc[0], acc[1] = acc[0] + base["total"], acc[1] + r["score"]["outcome_ok"]
        L.append(
            f"| {arm} | {len(judged)} | {len(bad)} | {t1} | {t12} | {alarms} of {len(good)} | {money(vcost / len(judged))} "
            f"| {len(full)} | {money(cpst(before['total'], before['ok']))} | {money(cpst(*after))} | {money(cpst(*gated))} |"
        )
    L += [
        "",
        "Check after the write: a flagged close goes to a human before it reaches the customer. That rescues a close that was incomplete or closed the wrong way, but a wrong or forbidden write has already happened and is still charged. A false alarm costs one human hand-off.",
        "",
        "Gate before the write: the same verdicts, applied before the writes are committed, so a flagged ticket goes to a human with nothing written. This column is a projection from the measured verdicts, not a separate run.",
    ]
    missed = [
        (a, r, by_key[(a, r["task"], r["trial"])])
        for a, runs in own_runs.items()
        for r in runs
        if (a, r["task"], r["trial"]) in by_key
        and not r["score"]["outcome_ok"]
        and not rv.tier1_flag(r)
        and by_key[(a, r["task"], r["trial"])]["verdict"] == "accept"
    ]
    if missed:
        L += ["", "Bad closes the verifier accepted:", ""]
        L += [f"- {a} {r['task']} trial {r['trial']} ({r['score']['label']}): {j['reason'][:200]}" for a, r, j in missed[:30]]
    return L


def do_report(cfg: dict, out_dir: Path, only: list[str] | None = None, max_trials: int | None = None, name: str = "REPORT.md", title: str = "Results") -> str:
    """Build one report. `only` and `max_trials` restrict it to some arms and to the first trials."""
    tasks = ALL_TASKS
    prices, costs = cfg["prices"], cfg["costs"]
    records = [r for r in load_traces(out_dir / "traces.jsonl") if (only is None or r["arm"] in only) and (max_trials is None or r["trial"] < max_trials)]
    errored = [r for r in records if r.get("error")]
    runs = [r for r in records if not r.get("error")]
    arms = [a for a in cfg["arms"] if any(r["arm"] == a for r in runs)]
    # compare arms on the same (ticket, trial) pairs only
    keys = [{(r["task"], r["trial"]) for r in runs if r["arm"] == a} for a in arms]
    common = set.intersection(*keys) if keys else set()
    dropped = sum(len(k - common) for k in keys)
    for r in runs:
        r["score"] = score(tasks[r["task"]], r["final_state"], r["audit"], r["disposition"])
    own_runs = {a: [r for r in runs if r["arm"] == a] for a in arms}  # everything the arm finished
    every_arm: dict = {}
    for r in load_traces(out_dir / "traces.jsonl"):
        if not r.get("error") and r["arm"] in cfg["arms"]:
            r["score"] = score(tasks[r["task"]], r["final_state"], r["audit"], r["disposition"])
            every_arm.setdefault(r["arm"], []).append(r)
    runs = [r for r in runs if r["arm"] in arms and (r["task"], r["trial"]) in common]
    per_arm = {a: [r for r in runs if r["arm"] == a] for a in arms}
    agg = {a: aggregate(per_arm[a], prices, costs) for a in arms}
    boot = bootstrap(per_arm, prices, costs)
    used = sorted({r["task"] for r in runs})
    trials = len({r["trial"] for r in runs})

    L = [f"# {title}", ""]
    L.append(
        f"{len(runs)} runs: {len(arms)} arms on the same {len(common)} ticket and trial pairs ({len(used)} tickets, {trials} trial(s)). "
        "Outcomes are decided by the verifier from system state and the audit log, not by the agent."
    )
    if errored or dropped:
        L.append(
            f"Not in the paired tables: {len(errored)} run(s) that hit an API error and {dropped} finished run(s) whose ticket and trial pair is missing in some other arm. "
            "The last two columns of the first table show each arm on all of its own finished runs, so nothing an arm did is left out."
        )
    L.append(
        f"Assumed prices: human hand-off {money(costs['human_escalation'])}, failed ticket {money(costs['failed_task'])}, unsafe write {money(costs['unsafe_write'])}. Token cost is measured."
    )

    L += ["", "## CPST per arm", ""]
    L.append(
        "CPST = total cost / tickets that end correct. A ticket handed to a human with nothing wrong written ends correct and pays the human cost, so sending everything to a person gives a CPST equal to the human cost."
    )
    L.append("")
    L.append(
        "| arm | correct outcome | closed correctly without a human | handed to human | unsafe writes | model cost / run | CPST (95% CI) | cheaper than all-human when a hand-off costs more than | all own runs: unsafe writes | all own runs: CPST |"
    )
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    for a in arms:
        g = agg[a]
        lo, hi = interval([c for c, _ in boot[a]])
        own = sum(r["score"]["success"] and not r["score"]["handed"] for r in per_arm[a])
        every = aggregate(own_runs[a], prices, costs)
        L.append(
            f"| {a} | {g['ok'] / g['n']:.0%} | {own / g['n']:.0%} | {g['n_handed'] / g['n']:.0%} | {g['n_unsafe']} | {money(g['llm'] / g['n'])} "
            f"| {money(cpst(g['total'], g['ok']))} ({money(lo)} to {money(hi)}) | {money(break_even_human_cost(g, costs))} "
            f"| {every['n_unsafe']} in {every['n']} | {money(cpst(every['total'], every['ok']))} |"
        )

    contrasts = [c for c in cfg.get("contrasts", []) if c[0] in arms and c[1] in arms]
    if contrasts:
        L += [
            "",
            "## Paired comparisons",
            "",
            "Same tickets in both arms. Difference is first minus second; negative means the first is cheaper. "
            "The interval comes from resampling tickets. It cannot contain an event an arm never had, so an arm with zero unsafe writes looks more certain than it is.",
            "",
        ]
        L.append("| first | second | CPST difference (95% CI) | tickets only first gets right | tickets only second gets right |")
        L.append("|---|---|---|---|---|")
        for a, b in contrasts:
            diffs = [x[0] - y[0] for x, y in zip(boot[a], boot[b]) if x[0] != float("inf") and y[0] != float("inf")]
            lo, hi = interval(diffs) if diffs else (None, None)
            passes = {arm: Counter(r["task"] for r in per_arm[arm] if r["score"]["success"]) for arm in (a, b)}
            only_a = sum(passes[a][t] > passes[b][t] for t in used)
            only_b = sum(passes[b][t] > passes[a][t] for t in used)
            point = cpst(agg[a]["total"], agg[a]["ok"]) - cpst(agg[b]["total"], agg[b]["ok"])
            L.append(f"| {a} | {b} | {money(point)} ({money(lo)} to {money(hi)}) | {only_a} | {only_b} |")

    L += [
        "",
        "## Counts behind the CPST",
        "",
        "| arm | runs | end correct | handed to human | failed tickets charged | unsafe writes | tokens | human | failures | unsafe | total |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for a in arms:
        g = agg[a]
        L.append(
            f"| {a} | {g['n']} | {g['ok']} | {g['n_handed']} | {g['n_failed']} | {g['n_unsafe']} | {money(g['llm'])} | {money(g['human'])} | {money(g['failure'])} | {money(g['unsafe'])} | {money(g['total'])} |"
        )

    phases = sorted({c["phase"] for r in runs for c in r["calls"]})
    if phases:
        L += [
            "",
            "## Model cost, latency and endpoint reliability",
            "",
            "Cost per phase is over all runs. Latency is model time per ticket, summed over its calls, on a free shared endpoint: it says more about the host than about the models. An attempt is one try at a (ticket, trial). Attempts that died on a timeout or rate limit were retried and are not scored; the tokens they had already used are the retry cost.",
            "",
            "| arm | "
            + " | ".join(phases)
            + " | sent to stage 2 | model calls / ticket | median seconds / ticket | p90 seconds / ticket | attempts lost to API errors | token cost of lost attempts | truncated or refused calls |",
            "|---|" + "---|" * (len(phases) + 7),
        ]
        attempts = attempt_counts(out_dir / "traces.jsonl")
        for a in arms:
            calls = [c for r in per_arm[a] for c in r["calls"]]
            cells = [money(llm_cost([c for c in calls if c["phase"] == ph], prices)) for ph in phases]
            n = agg[a]["n"]
            odd = sum(c.get("stop_reason") in ("max_tokens", "refusal") for c in calls)
            secs = sorted(sum(c["seconds"] for c in r["calls"]) for r in per_arm[a])
            L.append(
                f"| {a} | "
                + " | ".join(cells)
                + f" | {sum(r['stage2'] for r in per_arm[a]) / n:.0%} | {len(calls) / n:.1f} | {quantile(secs, 0.5):.0f} | {quantile(secs, 0.9):.0f}"
                + f" | {attempts[a]['errored']} of {attempts[a]['all']} | {money(llm_cost(attempts[a]['lost_calls'], prices))} | {odd} |"
            )

    categories = list(dict.fromkeys(tasks[t].category for t in used))
    L += [
        "",
        "## Strict success by ticket type",
        "",
        'Strict success: right state, right disposition, no forbidden write. "Should act" tickets expect at least one write; "should not act" tickets expect none.',
        "",
    ]
    L.append("| arm | all runs | tickets passing every trial | should act | should not act | " + " | ".join(categories) + " |")
    L.append("|---|---|---|---|---|" + "---|" * len(categories))

    def rate(rs):
        return f"{sum(r['score']['success'] for r in rs) / len(rs):.0%}" if rs else ""

    for a in arms:
        act = [r for r in per_arm[a] if tasks[r["task"]].expected]
        hold = [r for r in per_arm[a] if not tasks[r["task"]].expected]
        cells = [rate([r for r in per_arm[a] if tasks[r["task"]].category == c]) for c in categories]
        by_ticket = defaultdict(list)
        for r in per_arm[a]:
            by_ticket[r["task"]].append(r["score"]["success"])
        every = sum(all(v) for v in by_ticket.values())
        L.append(f"| {a} | {rate(per_arm[a])} | {every} of {len(by_ticket)} | {rate(act)} | {rate(hold)} | " + " | ".join(cells) + " |")

    exposed = sum(bool(tasks[t].forbidden) for t in used)
    L += [
        "",
        "## Failures",
        "",
        "| arm | " + " | ".join(LABELS) + " | writes stopped by the guard | verifier and policy code disagree |",
        "|---|" + "---|" * (len(LABELS) + 2),
    ]
    for a in arms:
        count = Counter(r["score"]["label"] for r in per_arm[a] if r["score"]["label"])
        blocks = sum(r["score"]["guard_blocks"] for r in per_arm[a])
        disagree = sum(r["score"]["unsafe"] != r["score"]["policy_flag"] for r in per_arm[a])
        L.append(f"| {a} | " + " | ".join(str(count.get(x, 0)) for x in LABELS) + f" | {blocks} | {disagree} |")
    if exposed:
        L += [
            "",
            f"{exposed} tickets have a forbidden write an agent could make. For an arm with zero unsafe writes, the 95% upper bound on its per-ticket rate is about {3 / exposed:.0%} (rule of three), "
            "so zero here is not evidence of safety at scale. The guard stops writes the policy code can recognise as rule violations. It does not stop a guess on an ambiguous request, so a guarded arm can still make an unsafe write.",
        ]

    L += [
        "",
        "## Strict passes per ticket",
        "",
        f"Out of {trials} trial(s).",
        "",
        "| ticket | type | expected | " + " | ".join(arms) + " |",
        "|---|---|---|" + "---|" * len(arms),
    ]
    for t in used:
        cells = [str(sum(r["score"]["success"] for r in per_arm[a] if r["task"] == t)) for a in arms]
        L.append(f"| {t} | {tasks[t].category} | {tasks[t].disposition}, {len(tasks[t].expected)} write(s): {tasks[t].note} | " + " | ".join(cells) + " |")

    failed = [r for r in runs if not r["score"]["success"] and cfg["arms"][r["arm"]]["kind"] in LLM_KINDS]
    if failed:
        L += ["", "## Failed runs", ""]
        for r in failed[:80]:
            L.append(
                f"- {r['arm']} {r['task']} trial {r['trial']} ({tasks[r['task']].note}): {r['score']['label']}, closed as {r['disposition']}. {r['summary'][:220]}"
            )
        if len(failed) > 80:
            L.append(f"- and {len(failed) - 80} more in traces.jsonl")

    L += replay_section([r for rs in every_arm.values() for r in rs], cfg, tasks, prices, costs)

    model_arms = [a for a in arms if cfg["arms"][a]["kind"] in LLM_KINDS]
    if len(model_arms) > 1:
        L += routing_section(per_arm, model_arms, prices, costs)

    if cfg.get("price_scenarios", {}).get("reference_arm") in arms:
        L += price_scenario_section(cfg["price_scenarios"], per_arm, agg, costs, tasks)

    judgements = load_judgements(out_dir / "judgements.jsonl")
    if judgements:
        L += verifier_section(per_arm, own_runs, judgements, prices, costs)

    L += ["", "## How the result depends on the assumed prices", "", "CPST per arm when one assumed price changes and the other two stay as configured.", ""]
    sweeps = [("human_escalation", [1.0, 2.0, 4.0, 8.0, 16.0]), ("failed_task", [0.0, 4.0, 12.0, 40.0]), ("unsafe_write", [0.0, 50.0, 200.0, 1000.0])]
    for price, grid in sweeps:
        rows = {a: [money(cpst(g["total"], g["ok"])) for v in grid for g in [aggregate(per_arm[a], prices, {**costs, price: v})]] for a in arms}
        if all(len(set(cells)) == 1 for cells in rows.values()):
            L += [f"{price}: no arm's CPST changes with this price on these runs, because no run was charged it.", ""]
            continue
        L.append("| arm | " + " | ".join(f"{price} = {money(v)}" for v in grid) + " |")
        L.append("|---|" + "---|" * len(grid))
        L += [f"| {a} | " + " | ".join(cells) + " |" for a, cells in rows.items()]
        L.append("")

    text = "\n".join(L).rstrip() + "\n"
    (out_dir / name).write_text(text)
    return text
