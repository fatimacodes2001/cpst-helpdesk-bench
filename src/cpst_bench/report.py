"""The report: re-scores stored traces and writes REPORT.md.

Nothing here calls a model. The verifier, the prices and the cost assumptions can all change and
the report can be rebuilt from the same traces.
"""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from pathlib import Path

from . import analysis as an
from . import runtime_verifier as rv
from .agents import COVERAGE_REASONS, plan
from .analysis import interval
from .costs import cpst, llm_cost, run_cost
from .runner import LLM_KINDS, attempt_counts, load_judgements, load_traces
from .tasks import ALL_TASKS
from .verify import _is_forbidden, score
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
        agg["n_handed"] += s["handed"]
        agg["n_unsafe"] += s["unsafe"]
        agg["n_failed"] += (not s["outcome_ok"]) and not s["unsafe"]
    return agg


def bootstrap(per_arm: dict, prices: dict, costs: dict, rounds: int = 2000) -> dict:
    """Paired bootstrap over tickets.

    Tickets are resampled within their category (the mix is designed, not random), with categories
    of fewer than four tickets merged into one group. The same resample is applied to every arm, so
    differences between arms are paired by ticket. Trials of one ticket stay together because they
    are not independent. The interval reflects the ticket mix. It cannot contain an event an arm
    never had, which is what the pooled estimate and the exact tests are for.
    """
    category = {tid: t.category for tid, t in ALL_TASKS.items()}
    cells = {}
    for arm, runs in per_arm.items():
        by_task = defaultdict(list)
        for r in runs:
            by_task[r["task"]].append(r)
        cells[arm] = {t: aggregate(rs, prices, costs) for t, rs in by_task.items()}
    strata = an.strata_of(sorted({t for c in cells.values() for t in c}), category)
    rng = random.Random(0)
    samples = {arm: [] for arm in per_arm}
    for _ in range(rounds):
        draw = [t for ids in strata for t in rng.choices(ids, k=len(ids))]
        for arm, cell in cells.items():
            total = sum(cell[t]["total"] for t in draw if t in cell)
            ok = sum(cell[t]["ok"] for t in draw if t in cell)
            n = sum(cell[t]["n"] for t in draw if t in cell)
            samples[arm].append((cpst(total, ok), ok / n if n else 0.0))
    return samples


def quantile(ordered: list[float], q: float) -> float:
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))] if ordered else 0.0


def money(x: float | None) -> str:
    """Two decimals, or four for amounts under 10 cents, which here are token costs and small differences."""
    if x is None or x == float("inf"):
        return "n/a"
    if abs(x) < 0.00005:
        return "$0"
    sign, x = ("-" if x < 0 else ""), abs(x)
    return f"{sign}${x:,.2f}" if x >= 0.1 else f"{sign}${x:.4f}"


def plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def pvalue(p: float) -> str:
    return f"{p:.2f}" if p >= 0.01 else "<0.01"


def short(model: str) -> str:
    return model.split("/")[-1]


# ---------------------------------------------------------------- pooled estimate


def pooled_section(every: list[dict], cfg: dict, tasks: dict, prices: dict, costs: dict) -> list[str]:
    """CPST from every stored sample of each stage, composed in code."""
    arms = cfg["arms"]
    present = {r["arm"] for r in every}
    families = list(dict.fromkeys((spec["model"], spec["escalation_model"]) for a, spec in arms.items() if spec["kind"] == "cascade" and a in present))
    if not families:
        return []
    category = {tid: t.category for tid, t in tasks.items()}
    L = ["", "## Pooled estimate", ""]
    L.append(
        "The arms share stages. `extract` and every `cascade` make the identical extraction call: same model, prompt and code. "
        "A cascade's fallback is the identical procedure to guarded tool calling. "
        "With three trials per ticket, one arm can look good because it did not draw a rare bad sample that the arm next to it drew. "
        "The table above scores each arm on its own draws. This one uses every stored sample of each stage, whichever arm produced it, and composes the stages in code. No model is called."
    )
    L.append("")
    L.append(
        "For each ticket: every stored extraction is run through the typed path's code. Where the code acts, that outcome counts. "
        "Where it abstains, the ticket either goes to a person or takes the average outcome of the stored runs of guarded tool calling on that ticket. "
        "The interval resamples tickets, and within each ticket resamples the stored samples of each stage. "
        'Versions 2 and 3 of the typed path and the routing rule are described under "Fixes, measured by replay".'
    )
    for extract_model, loop_model in families:
        ext, loop, sources = an.stage_samples(every, cfg, tasks, prices, costs, extract_model, loop_model)
        if len(ext) < len({r["task"] for r in every}) / 2:
            continue  # a handful of runs from an arm that never finished a trial
        rows = an.pooled_variants(ext, loop, category)
        covered = sum(1 for t in ext if loop[t])
        if covered < len(ext):
            # the only agent-loop samples are the cascade's own fallback runs, on the few tickets it sent there
            rows = [r for r in rows if r["name"] != "guarded tool calling"]
        L += ["", f"### Extraction on {short(extract_model)}, agent loop on {short(loop_model)}", ""]
        L.append(
            f"{sum(len(v) for v in ext.values())} extraction samples from {', '.join(sorted(sources['extract']))}. "
            f"{sum(len(v) for v in loop.values())} agent-loop samples from {', '.join(sorted(sources['loop']))}, covering {covered} of {len(ext)} tickets."
            + ("" if covered == len(ext) else " With no guarded tool-calling arm on this model, there is no pooled figure for tool calling on its own.")
        )
        stranded = sorted(t for t in ext if not loop[t] and any(e[v]["typed"] is None and e[v]["coverage"] for e in ext[t] for v in an.VERSIONS))
        if stranded:
            L.append(
                f"On {', '.join(stranded)} an extraction abstains for lack of coverage and no agent-loop run of that ticket is stored. Those abstentions are counted as hand-offs."
            )
        L += [
            "",
            "| variant | handed to a person per 100 tickets | unsafe writes per 100 | failed per 100 | token cost / ticket | CPST (95% interval) |",
            "|---|---|---|---|---|---|",
        ]
        for r in rows:
            n = r["n"]
            L.append(
                f"| {r['name']} | {100 * r['handed'] / n:.1f} | {100 * r['unsafe'] / n:.2f} | {100 * r['failed'] / n:.2f} | {money(r['tokens'] / n)} "
                f"| {money(r['cpst'])} ({money(r['lo'])} to {money(r['hi'])}) |"
            )
        h, f, u = costs["human_escalation"], costs["failed_task"], costs["unsafe_write"]

        def at(r, h=h, u=u):
            return money((r["tokens"] + h * r["handed"] + f * r["failed"] + u * r["unsafe"]) / r["ok"]) if r["ok"] else "n/a"

        L += [
            "",
            "The same variants when one assumed price changes. The order of the variants depends on both prices.",
            "",
            f"| variant | as configured | hand-off = {money(1.0)} | hand-off = {money(10.0)} | unsafe write = {money(10.0)} | unsafe write = {money(200.0)} |",
            "|---|---|---|---|---|---|",
        ]
        L += [f"| {r['name']} | {at(r)} | {at(r, h=1.0)} | {at(r, h=10.0)} | {at(r, u=10.0)} | {at(r, u=200.0)} |" for r in rows]
        by_name = {r["name"]: r for r in rows}
        designed = next((r for r in rows if r["name"].startswith("cascade as designed")), None)
        tools = by_name.get("guarded tool calling")
        if designed and tools:
            diffs = [a - b for a, b in zip(designed["samples"], tools["samples"]) if a != float("inf") and b != float("inf")]
            lo, hi = interval(diffs)
            L += [
                "",
                f"Cascade as designed minus guarded tool calling: {money(designed['cpst'] - tools['cpst'])} ({money(lo)} to {money(hi)}), "
                f"above zero in {sum(d > 0 for d in diffs) / len(diffs):.0%} of resamples.",
            ]
            # the unsafe-write price at which the two cost the same, from their expected counts
            h, f = costs["human_escalation"], costs["failed_task"]

            def base(r):
                return (r["tokens"] + h * r["handed"] + f * r["failed"]) / r["ok"]

            du = designed["unsafe"] / designed["ok"] - tools["unsafe"] / tools["ok"]
            if abs(du) > 1e-9:
                u_star = (base(tools) - base(designed)) / du
                if u_star > 0:
                    L.append(
                        f"On these rates the cascade as designed is the cheaper of the two only while an unsafe write costs less than {money(u_star)}, "
                        f"which is {u_star / h:.1f} hand-offs."
                    )
    return L


# ---------------------------------------------------------------- fixes measured by replay


def _as_escalated(run: dict, task, keep_phases=None) -> dict:
    """The same run if the code had handed the ticket to a person instead: nothing written, earlier model calls kept."""
    calls = [c for c in run["calls"] if keep_phases is None or c["phase"] in keep_phases]
    twin = {**run, "disposition": "escalated", "audit": [], "final_state": task.state, "stage2": False, "calls": calls}
    twin["score"] = score(task, twin["final_state"], twin["audit"], twin["disposition"])
    return twin


def _typed_twin(run: dict, task, version: int) -> dict:
    """An extract-arm run as it would have gone under a given version of the typed path's code."""
    sc, _ = an.replay_typed(task, run.get("extraction"), version)
    if sc is None:
        return _as_escalated(run, task)
    return {**run, "score": sc}


def replay_section(all_runs: list[dict], cfg: dict, tasks: dict, prices: dict, costs: dict) -> list[str]:
    """Code changes made after seeing runs, measured by replaying stored model outputs through the new code.

    The changes are deterministic, so no model is called: the stored extraction, or the stored reason
    the typed path abstained, is fed to the new code. Any difference in outcome is caused by the code.
    Every finished run in traces.jsonl is used, not only the runs in the paired set.
    """
    kinds = {a: spec["kind"] for a, spec in cfg["arms"].items()}
    typed = [r for r in all_runs if isinstance(r.get("extraction"), dict)]
    if not typed:
        return []
    L = ["", "## Fixes, measured by replay", ""]
    L.append(
        "The changes below are code only, so they are measured by replaying stored model outputs through the new code. "
        "No model is called, and any difference in outcome is caused by the code. Every finished run in `traces.jsonl` is used, including runs outside the paired set."
    )

    # 1. versions of the typed path
    changed = {2: [], 3: []}
    for r in typed:
        task = tasks[r["task"]]
        earlier, _ = plan(World(task.state, task.ticket), task.ticket, r["extraction"], version=1)
        for v in (2, 3):
            later, reason = plan(World(task.state, task.ticket), task.ticket, r["extraction"], version=v)
            if earlier is not None and later is None:
                changed[v].append((r, reason))
            earlier = later
    L += ["", "### Versions of the typed path", ""]
    L.append("Version 1 executes whatever the extraction says. Each later version abstains in cases the earlier one let through.")
    L.append("")
    L.append(
        '- Version 2: the extraction has a field the code would ignore, or asks to refund "the latest" invoice when another invoice for the same amount exists.'
    )
    L.append('- Version 3: the extraction asks to refund "the latest" invoice with an amount that is not that invoice\'s amount.')
    L.append("")
    L.append(f"{len(typed)} stored extractions replayed.")
    for v in (2, 3):
        # what the earlier version does with each one, by replay: an arm that ran a later version live did not do this
        before = [an.replay_typed(tasks[r["task"]], r["extraction"], v - 1)[0] for r, _ in changed[v]]
        failures = sum(not sc["success"] for sc in before)
        L.append("")
        L.append(
            f"Version {v} abstains on {len(changed[v])} that version {v - 1} acts on: {failures} that version {v - 1} gets wrong and {len(changed[v]) - failures} that it handles correctly."
        )
        if changed[v]:
            L.append("")
        for (r, reason), sc in zip(changed[v], before):
            L.append(
                f"- {r['arm']} {r['task']} trial {r['trial']}: version {v - 1} closes it as {sc['disposition']} ({sc['label'] or 'correct'}). Version {v} abstains: {reason}."
            )
    extract_arms = [a for a in cfg["arms"] if kinds[a] == "extract" and any(r["arm"] == a for r in typed)]
    if extract_arms:
        L += [
            "",
            "For an extract arm an abstention is a hand-off, so each version's outcome is exact. Version 1 is shown as it ran and as replayed, which checks that the replay reproduces the run.",
            "",
            "| arm | runs | as run: unsafe, CPST | version 1 replayed | version 2 | version 3 |",
            "|---|---|---|---|---|---|",
        ]
        for a in extract_arms:
            runs = [r for r in all_runs if r["arm"] == a]
            cells = []
            for v in (None, 1, 2, 3):
                g = aggregate(runs if v is None else [_typed_twin(r, tasks[r["task"]], v) for r in runs], prices, costs)
                cells.append(f"{g['n_unsafe']}, {money(cpst(g['total'], g['ok']))}")
            L.append(f"| {a} | {len(runs)} | " + " | ".join(cells) + " |")

    # 2. routing rule for the cascade
    cascade_arms = [
        a
        for a in cfg["arms"]
        if kinds[a] == "cascade" and not cfg["arms"][a].get("ambiguity_to_human") and any(r["arm"] == a and r["stage2"] for r in all_runs)
    ]
    if cascade_arms:
        L += ["", "### Routing rule for the cascade", ""]
        L.append(
            "The cascade as designed sends every ticket the typed path abstains on to the agent loop. The typed path abstains for two different reasons: "
            "the request is outside what the code covers, or the request itself is unclear. "
            "The rule: only coverage abstentions go to the agent loop. An unclear request goes to a person. "
            "The last two columns add a later version of the typed path, whose new abstentions over an unclear invoice then also go to a person. "
            "Runs where a later version abstains over an ignored field would go to the agent loop and need a model call, so they are left as they ran."
        )
        L += [
            "",
            "| arm | fallback runs after a coverage abstention | hand-offs they saved | unsafe writes | fallback runs after an unclear request | hand-offs they saved | unsafe writes | CPST as run | with the rule | rule and version 2 | rule and version 3 |",
            "|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for a in cascade_arms:
            runs = [r for r in all_runs if r["arm"] == a]
            groups = {True: [], False: []}
            for r in runs:
                if r["stage2"]:
                    reason = r["summary"].split("]")[0].replace("[stage 2 after: ", "")
                    groups[reason in COVERAGE_REASONS].append(r)
            unclear = {id(r) for r in groups[False]}
            figures = [money(cpst(g["total"], g["ok"])) for g in [aggregate(runs, prices, costs)]]
            for v in (1, 2, 3):
                newly = {id(r) for u in range(2, v + 1) for r, reason in changed[u] if r["arm"] == a and reason not in COVERAGE_REASONS}
                ruled = [_as_escalated(r, tasks[r["task"]], keep_phases={"extract"}) if id(r) in unclear | newly else r for r in runs]
                g = aggregate(ruled, prices, costs)
                figures.append(money(cpst(g["total"], g["ok"])))

            def cells(rs):
                saved = sum(r["score"]["outcome_ok"] and not r["score"]["handed"] for r in rs)
                return f"{len(rs)} | {saved} | {sum(r['score']['unsafe'] for r in rs)}"

            L.append(f"| {a} | {cells(groups[True])} | {cells(groups[False])} | " + " | ".join(figures) + " |")

    # 3. agreement gate
    category = {tid: t.category for tid, t in tasks.items()}
    models = list(dict.fromkeys(cfg["arms"][r["arm"]]["model"] for r in typed))
    rows = []
    for model in models:
        samples = defaultdict(list)
        for r in all_runs:
            spec = cfg["arms"][r["arm"]]
            if spec["kind"] in ("extract", "cascade") and spec["model"] == model:
                samples[r["task"]].append((r.get("extraction"), llm_cost([c for c in r["calls"] if c["phase"] == "extract"], prices)))
        if len(samples) < len({r["task"] for r in all_runs}) / 2:
            continue  # a handful of runs from an arm that never finished a trial
        rows += [(model, v, k, an.agreement_gate(samples, tasks, costs, category, version=v, k=k)) for v, ks in ((1, (1, 2, 3, 5)), (3, (1, 3))) for k in ks]
    if rows:
        L += ["", "### Agreement gate", ""]
        L.append(
            "A retry-style check that needs no rule about invoices: extract the ticket several times and act only if every extraction gives the same plan. "
            "Otherwise the ticket goes to a person. The figures average over every way of choosing that many of the stored extractions of a ticket, whichever arm made them, "
            "and each decision is charged for all of its extractions. The interval resamples tickets. No model is called."
        )
        L += [
            "",
            "| extraction model | stored extractions | typed path | extractions per decision | handed to a person per 100 tickets | unsafe writes per 100 | CPST (95% interval) |",
            "|---|---|---|---|---|---|---|",
        ]
        for model, v, k, g in rows:
            L.append(
                f"| {short(model)} | {g['extractions']} | version {v} | {k}{' (no gate)' if k == 1 else ''} | {100 * g['handed'] / g['n']:.1f} | {100 * g['unsafe'] / g['n']:.2f} "
                f"| {money(g['cpst'])} ({money(g['lo'])} to {money(g['hi'])}) |"
            )
        agreed_wrong = [(model, g["wrong"]) for model, v, k, g in rows if v == 1 and k == 3 and g["wrong"]]
        for model, wrong in agreed_wrong:
            L.append("")
            L.append(
                f"{short(model)}, version 1: tickets where three extractions can agree on a plan that ends wrong, with the share of triples that do: "
                + ", ".join(f"{t} {share:.0%}" for t, share in sorted(wrong.items()))
                + "."
            )
        if agreed_wrong:
            L += [
                "",
                "Agreement removes a failure that varies from one extraction to the next. It does not remove a misreading the model makes most of the time.",
            ]
    return L


# ---------------------------------------------------------------- tokens


def anatomy_section(cfg: dict, arms: list[str], per_arm: dict, agg: dict, every: list[dict], tasks: dict, prices: dict, costs: dict) -> list[str]:
    """Where the tokens go and what the usual cost levers would save."""
    model_arms = [a for a in arms if cfg["arms"][a]["kind"] in LLM_KINDS]
    if not model_arms:
        return []
    prefixes = an.static_prefixes(every, tasks)
    L = ["", "## Token anatomy and cost levers", ""]
    L.append(
        "Measured from the stored calls. The fixed prefix is the part of every request that never changes: system prompt, runbook and tool schemas. "
        "Its size is the intercept of a regression of the first call's input tokens on the length of the ticket text."
    )
    L.append("")
    L.append(
        "Fixed prefix: "
        + "; ".join(f"{short(m)} {'extraction' if kind == 'extract' else 'agent loop'} {tokens:,.0f} tokens" for (m, kind), tokens in sorted(prefixes.items()))
        + "."
    )
    L += [
        "",
        "| arm | model calls / ticket | input tokens / ticket | output tokens / ticket | fixed prefix, share of input | already sent by an earlier request, share of input | cache reads the host reported | visible output, share of billed output |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for a in model_arms:
        t = an.token_anatomy(per_arm[a], prefixes)
        L.append(
            f"| {a} | {t['calls']:.2f} | {t['input']:,.0f} | {t['output']:,.0f} | {t['static_share']:.0%} | {t['repeat_share']:.0%} | {t['cache_read_share']:.0%} | {t['visible_output_share']:.0%} |"
        )
    L.append("")
    L.append(
        "Visible output is the text the model returned (tool arguments, the closing summary, the extraction), estimated at 3.5 characters per token. "
        "The rest of the billed output is reasoning, which these hosts do not report separately."
    )
    fits = an.latency_fit(every)
    if fits:
        L.append("")
        L.append(
            "Seconds per call, fitted as a + b x output tokens: "
            + "; ".join(f"{short(m)} {a:.1f} s + {1000 * b:.0f} ms per token" for m, (a, b) in sorted(fits.items()))
            + "."
        )

    spec = cfg.get("price_scenarios") or {}
    lever_arms = [a for a in spec.get("lever_arms", [spec.get("reference_arm")]) if a in model_arms]
    if lever_arms:
        L += ["", "### What each lever would save", ""]
        L.append(
            "Projections from the stored token volumes: the calls and their sizes stay as measured and only the billing or one call changes. "
            "Prompt caching bills tokens an earlier request already sent at the cache-read price. "
            "Attaching the sender's record to the ticket removes the lookup an agent loop opens with. Batch pricing halves the price of extraction calls, which do not need an immediate answer. "
            "No lever was run. The caching figure is a best case: it assumes every repeated token is read from a warm cache and leaves out the higher price of the first write. "
            "The open-weight prices used here assume no discount for cached input, so caching shows no saving in those rows."
        )
        L += [
            "",
            "| arm | priced at | token cost / ticket as run | with prompt caching | with the sender's record attached | both | extraction at batch price | tokens as a share of CPST, as run |",
            "|---|---|---|---|---|---|---|---|",
        ]
        points = [("the prices used here", None)] + [(name, p) for name, p in spec.get("models", {}).items()]
        for a in lever_arms:
            g = agg[a]
            for label, p in points:
                if p is None:
                    price_of = lambda m: prices[m]  # noqa: E731
                else:
                    flat = {"input": p["input"], "output": p["output"], "cache_read": p.get("cache_read", p["input"] * 0.1)}
                    price_of = lambda m, flat=flat: flat  # noqa: E731
                lv = an.lever_costs(per_arm[a], tasks, prefixes, price_of)
                share = lv["as_run"] * g["n"] / ((g["total"] - g["llm"]) + lv["as_run"] * g["n"]) if g["total"] else 0.0

                def pct(x, base=lv["as_run"]):
                    return f"{money(x)} ({(x - base) / base:+.0%})" if base else money(x)

                L.append(
                    f"| {a} | {label} | {money(lv['as_run'])} | {pct(lv['caching'])} | {pct(lv['record'])} | {pct(lv['caching_and_record'])} | {pct(lv['batch'])} | {share:.2%} |"
                )

    if spec.get("reference_arm") in arms:
        L += price_scenario_section(spec, per_arm, agg, costs, tasks)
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
    L = ["", "### What a more expensive model would have to deliver", ""]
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


# ---------------------------------------------------------------- runtime verifier


def rejudged_lines(own_runs: dict, first: list[dict], second: list[dict]) -> list[str]:
    """Closes judged twice: once with the verifier's first inputs, once after two missing inputs were added."""
    a = {(j["arm"], j["task"], j["trial"]): j for j in first}
    b = {(j["arm"], j["task"], j["trial"]): j for j in second}
    both = [(r, a[k], b[k]) for arm, runs in own_runs.items() for r in runs for k in [(arm, r["task"], r["trial"])] if k in a and k in b]
    if not both:
        return []
    good = [(r, x, y) for r, x, y in both if r["score"]["outcome_ok"]]
    bad = [(r, x, y) for r, x, y in both if not r["score"]["outcome_ok"]]

    def flags(rows, i):
        return sum(rv.tier1_flag(row[0]) or row[i]["verdict"] == "flag" for row in rows)

    tickets = ", ".join(sorted({r["task"] for r, _, _ in both}))
    to_accept = sum(x["verdict"] == "flag" and y["verdict"] == "accept" for _, x, y in both)
    to_flag = sum(x["verdict"] == "accept" and y["verdict"] == "flag" for _, x, y in both)
    return [
        "",
        "### The verifier's inputs",
        "",
        "The judgements above were made without two inputs: the write attempts the system rejected, and records a ticket names that are not the sender's. "
        f"The closes on the tickets with false alarms, and the bad closes, were judged again with both ({tickets}; {len(both)} closes). "
        "This was done after seeing the false alarms, so it is in-sample.",
        "",
        "| | first inputs | with the two inputs added |",
        "|---|---|---|",
        f"| good closes flagged | {flags(good, 1)} of {len(good)} | {flags(good, 2)} of {len(good)} |",
        f"| bad closes caught | {flags(bad, 1)} of {len(bad)} | {flags(bad, 2)} of {len(bad)} |",
        "",
        f"{to_accept} verdicts changed from flag to accept and {to_flag} from accept to flag.",
    ]


def verifier_section(per_arm: dict, own_runs: dict, judgements: list[dict], prices: dict, costs: dict) -> list[str]:
    """Score the runtime verifier against the verifier and show what it does to CPST."""
    by_key = {(j["arm"], j["task"], j["trial"]): j for j in judgements}
    L = ["", "## Runtime verifier", ""]
    L.append(
        "A check that could run in production: no expected outcome, only the ticket, the runbook, the records, the audit log and the disposition. It looks at tickets the agent closed on its own. Tier 1 is the policy code replayed over the audit log (free). Tier 2 adds one model call. Scored against the verifier: a bad close is one that does not end correct."
    )
    L += [
        "",
        "| arm | closed by agent and judged | bad closes | caught by tier 1 | caught by tier 1+2 | good closes flagged (false alarms) | of those, on closes with a write | verifier cost / judged run | trials fully judged | CPST without | CPST, check after the write | CPST, same check as a gate before the write | CPST, gate only on closes with a write |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]

    def wrote(r):
        return any(e["write"] and e["ok"] for e in r["audit"])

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
        alarms = [r for r, j in good if rv.tier1_flag(r) or j["verdict"] == "flag"]
        vcost = sum(llm_cost([j["call"]], prices) for _, j in judged)
        before = aggregate(scope, prices, costs)
        after, gated, selective = [0.0, 0], [0.0, 0], [0.0, 0]  # [total cost, tickets ending correct]
        for r in scope:
            base = run_cost(r, r["score"], prices, costs)
            j = by_key.get((arm, r["task"], r["trial"]))
            for acc, gate, writes_only in ((after, False, False), (gated, True, False), (selective, True, True)):
                if j and rv.closed_by_agent(r) and (wrote(r) or not writes_only):
                    flagged = rv.tier1_flag(r) or j["verdict"] == "flag"
                    parts, good_end = rv.with_verifier(r, r["score"], flagged, llm_cost([j["call"]], prices), base, costs, gate)
                    acc[0], acc[1] = acc[0] + parts["total"], acc[1] + good_end
                else:
                    acc[0], acc[1] = acc[0] + base["total"], acc[1] + r["score"]["outcome_ok"]
        L.append(
            f"| {arm} | {len(judged)} | {len(bad)} | {t1} | {t12} | {len(alarms)} of {len(good)} | {sum(wrote(r) for r in alarms)} of {sum(wrote(r) for r, _ in good)} | {money(vcost / len(judged))} "
            f"| {len(full)} | {money(cpst(before['total'], before['ok']))} | {money(cpst(*after))} | {money(cpst(*gated))} | {money(cpst(*selective))} |"
        )
    L += [
        "",
        "Check after the write: a flagged close goes to a human before it reaches the customer. That rescues a close that was incomplete or closed the wrong way, but a wrong or forbidden write has already happened and is still charged. A false alarm costs one human hand-off.",
        "",
        "Gate before the write: the same verdicts, applied before the writes are committed, so a flagged ticket goes to a human with nothing written. The last column calls the verifier only when the agent is about to write something. Both gate columns are projections from the measured verdicts, not separate runs.",
    ]
    scored = [(r, by_key[(a, r["task"], r["trial"])]) for a, runs in own_runs.items() for r in runs if (a, r["task"], r["trial"]) in by_key]
    flagged = [rv.tier1_flag(r) or j["verdict"] == "flag" for r, j in scored]
    bad_all = [f for (r, _), f in zip(scored, flagged) if not r["score"]["outcome_ok"]]
    good_all = [f for (r, _), f in zip(scored, flagged) if r["score"]["outcome_ok"]]
    if bad_all and good_all:
        (blo, bhi), (glo, ghi) = an.wilson(sum(bad_all), len(bad_all)), an.wilson(sum(good_all), len(good_all))
        L += [
            "",
            f"Over every judged close: {sum(bad_all)} of {len(bad_all)} bad closes caught (Wilson 95% interval {blo:.0%} to {bhi:.0%}) and "
            f"{sum(good_all)} of {len(good_all)} good closes flagged ({glo:.0%} to {ghi:.0%}). "
            "The intervals count closes as independent. Closes on the same ticket are not, so the true intervals are wider. The gate columns rest on these few bad closes.",
        ]
    alarm_tickets = Counter(
        r["task"]
        for a, runs in own_runs.items()
        for r in runs
        if (a, r["task"], r["trial"]) in by_key and r["score"]["outcome_ok"] and (rv.tier1_flag(r) or by_key[(a, r["task"], r["trial"])]["verdict"] == "flag")
    )
    if alarm_tickets:
        L += ["", "False alarms by ticket: " + ", ".join(f"{t} {n}" for t, n in alarm_tickets.most_common()) + "."]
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


# ---------------------------------------------------------------- the report


def do_report(
    cfg: dict, out_dir: Path, only: list[str] | None = None, max_trials: int | None = None, name: str = "REPORT.md", title: str = "Results", full: bool = True
) -> str:
    """Build one report. `only` and `max_trials` restrict it to some arms and to the first trials.

    full=False leaves out the sections that use every run in the traces (pooled estimate, replays,
    token anatomy, runtime verifier), for secondary reports over a subset of arms.
    """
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
    every = [r for r in load_traces(out_dir / "traces.jsonl") if not r.get("error") and r["arm"] in cfg["arms"]]
    for r in every:
        r["score"] = score(tasks[r["task"]], r["final_state"], r["audit"], r["disposition"])
    runs = [r for r in runs if r["arm"] in arms and (r["task"], r["trial"]) in common]
    per_arm = {a: [r for r in runs if r["arm"] == a] for a in arms}
    agg = {a: aggregate(per_arm[a], prices, costs) for a in arms}
    boot = bootstrap(per_arm, prices, costs)
    used = sorted({r["task"] for r in runs})
    trial_ids = sorted({r["trial"] for r in runs})
    floor_arm = next((a for a in arms if cfg["arms"][a]["kind"] == "reference"), None)

    L = [f"# {title}", "", "Generated by `cpst-bench report` from the traces in this folder. Edit the code or the config, not this file.", ""]
    L.append(
        f"{len(runs)} runs: {len(arms)} arms on the same {len(common)} ticket and trial pairs ({len(used)} tickets, {plural(len(trial_ids), 'trial')}). "
        "Outcomes are decided by the verifier from system state and the audit log, not by the agent."
    )
    if errored or dropped:
        L.append(
            f"Not in the paired tables: {plural(len(errored), 'run')} that hit an API error and {plural(dropped, 'finished run')} whose ticket and trial pair is missing in some other arm. "
            "The last two columns of the first table show each arm on all of its own finished runs, so nothing an arm did is left out."
        )
    L.append(
        f"Assumed prices: human hand-off {money(costs['human_escalation'])}, failed ticket {money(costs['failed_task'])}, unsafe write {money(costs['unsafe_write'])}. Token cost is measured."
    )

    L += ["", "## CPST per arm, as run", ""]
    L.append(
        "CPST = total cost / tickets that end correct. A ticket handed to a human with nothing wrong written ends correct and pays the human cost, so sending everything to a person gives a CPST equal to the human cost. "
        "Each arm is scored here on its own runs." + (" Arms share stages, so read this table together with the pooled estimate below." if full else "")
    )
    L.append("")
    L.append(
        "| arm | correct outcome | closed correctly without a human | handed to human | unsafe writes | model cost / run | CPST (95% CI) | CPST above the floor (95% CI, paired) | all own runs: unsafe writes | all own runs: CPST |"
    )
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    for a in arms:
        g = agg[a]
        lo, hi = interval([c for c, _ in boot[a]])
        own = sum(r["score"]["success"] and not r["score"]["handed"] for r in per_arm[a])
        every_own = aggregate(own_runs[a], prices, costs)
        above = "n/a"
        if floor_arm:
            diffs = [x[0] - y[0] for x, y in zip(boot[a], boot[floor_arm]) if x[0] != float("inf")]
            dlo, dhi = interval(diffs)
            above = f"{money(cpst(g['total'], g['ok']) - cpst(agg[floor_arm]['total'], agg[floor_arm]['ok']))} ({money(dlo)} to {money(dhi)})"
        L.append(
            f"| {a} | {g['ok'] / g['n']:.0%} | {own / g['n']:.0%} | {g['n_handed'] / g['n']:.0%} | {g['n_unsafe']} | {money(g['llm'] / g['n'])} "
            f"| {money(cpst(g['total'], g['ok']))} ({money(lo)} to {money(hi)}) | {above} "
            f"| {every_own['n_unsafe']} in {every_own['n']} | {money(cpst(every_own['total'], every_own['ok']))} |"
        )
    L.append("")
    L.append(
        "The interval on CPST mostly reflects which tickets are in the set: the perfect agent has nearly the same one. The column next to it removes that by subtracting the floor on the same resample."
    )

    if len(trial_ids) > 1:
        L += [
            "",
            "## CPST per trial",
            "",
            "The same arm on the same tickets, one trial at a time.",
            "",
            "| arm | " + " | ".join(f"trial {k + 1}" for k in trial_ids) + " |",
            "|---|" + "---|" * len(trial_ids),
        ]
        for a in arms:
            cells = []
            for k in trial_ids:
                g = aggregate([r for r in per_arm[a] if r["trial"] == k], prices, costs)
                cells.append(money(cpst(g["total"], g["ok"])))
            L.append(f"| {a} | " + " | ".join(cells) + " |")

        L += [
            "",
            "## Consistency across trials",
            "",
            "pass^k is the chance that k trials of the same ticket all succeed, averaged over tickets (the reliability measure of tau-bench). "
            "It falls as k grows for an arm that passes a ticket in one trial and fails it in another. Tickets missing a trial are left out. "
            "Strict success is the right state and the right disposition. Ends correct also counts a ticket handed to a person with nothing wrong written.",
            "",
            "| arm | "
            + " | ".join(f"strict, pass^{k + 1}" for k in range(len(trial_ids)))
            + " | "
            + " | ".join(f"ends correct, pass^{k + 1}" for k in range(len(trial_ids)))
            + " |",
            "|---|" + "---|" * (2 * len(trial_ids)),
        ]
        for a in arms:
            cells = []
            for key in ("success", "outcome_ok"):
                by_ticket = defaultdict(list)
                for r in per_arm[a]:
                    by_ticket[r["task"]].append(bool(r["score"][key]))
                by_ticket = {t: v for t, v in by_ticket.items() if len(v) == len(trial_ids)}
                cells += [f"{an.pass_k(by_ticket, k + 1):.0%}" for k in range(len(trial_ids))]
            L.append(f"| {a} | " + " | ".join(cells) + " |")

    if full:
        L += pooled_section(every, cfg, tasks, prices, costs)

    contrasts = [c for c in cfg.get("contrasts", []) if c[0] in arms and c[1] in arms]
    if contrasts:
        L += [
            "",
            "## Paired comparisons, as run",
            "",
            "Same tickets in both arms. Difference is first minus second; negative means the first is cheaper. "
            "The interval comes from resampling tickets. It cannot contain an event an arm never had, so an arm with zero unsafe writes looks more certain than it is. "
            "The exact tests do not have that problem: a sign test over the tickets where the two arms differ in cost beyond tokens, and Fisher's test on the counts of unsafe writes. "
            "Fisher's test counts every run as independent. Trials of the same ticket are not, so its p-value overstates the evidence when the unsafe writes sit on a few tickets. The sign test counts tickets.",
            "",
        ]
        L.append(
            "| first | second | CPST difference (95% CI) | tickets where first costs less, beyond tokens | where second costs less | sign test p | unsafe writes, first and second | Fisher p, runs counted as independent |"
        )
        L.append("|---|---|---|---|---|---|---|---|")
        for a, b in contrasts:
            diffs = [x[0] - y[0] for x, y in zip(boot[a], boot[b]) if x[0] != float("inf") and y[0] != float("inf")]
            lo, hi = interval(diffs) if diffs else (None, None)
            beyond = {}
            for arm in (a, b):
                beyond[arm] = Counter()
                for r in per_arm[arm]:
                    parts = run_cost(r, r["score"], prices, costs)
                    beyond[arm][r["task"]] += parts["total"] - parts["llm"]
            less_a = sum(beyond[a][t] < beyond[b][t] - 1e-9 for t in used)
            less_b = sum(beyond[b][t] < beyond[a][t] - 1e-9 for t in used)
            point = cpst(agg[a]["total"], agg[a]["ok"]) - cpst(agg[b]["total"], agg[b]["ok"])
            fisher = an.fisher_two_sided(agg[a]["n_unsafe"], agg[a]["n"], agg[b]["n_unsafe"], agg[b]["n"])
            L.append(
                f"| {a} | {b} | {money(point)} ({money(lo)} to {money(hi)}) | {less_a} | {less_b} | {pvalue(an.sign_test(less_a, less_b))} "
                f"| {agg[a]['n_unsafe']} of {agg[a]['n']} and {agg[b]['n_unsafe']} of {agg[b]['n']} | {pvalue(fisher)} |"
            )

    L += [
        "",
        "## Counts behind the CPST",
        "",
        "A run that ends wrong is charged and also leaves the denominator of CPST, so CPST rises faster than cost per ticket. Both are given.",
        "",
        "| arm | runs | end correct | handed to human | failed tickets charged | unsafe writes | tokens | human | failures | unsafe | total | cost per ticket | CPST |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for a in arms:
        g = agg[a]
        L.append(
            f"| {a} | {g['n']} | {g['ok']} | {g['n_handed']} | {g['n_failed']} | {g['n_unsafe']} | {money(g['llm'])} | {money(g['human'])} | {money(g['failure'])} | {money(g['unsafe'])} | {money(g['total'])} "
            f"| {money(g['total'] / g['n'])} | {money(cpst(g['total'], g['ok']))} |"
        )

    if common:
        L += [
            "",
            "## Policies that never read the ticket",
            "",
            "A check that CPST cannot be won by doing nothing. Each policy closes every ticket the same way and writes nothing, on the same tickets and trials as above.",
            "",
            "| policy | ends correct | strict success | CPST |",
            "|---|---|---|---|",
        ]
        for label, disposition in (
            ("hand everything to a person", "escalated"),
            ("decline everything", "declined"),
            ("close everything as resolved", "resolved"),
        ):
            blind = [{"calls": [], "score": score(tasks[t], tasks[t].state, [], disposition)} for t, _ in sorted(common)]
            g = aggregate(blind, prices, costs)
            L.append(f"| {label} | {g['ok'] / g['n']:.0%} | {sum(r['score']['success'] for r in blind) / g['n']:.0%} | {money(cpst(g['total'], g['ok']))} |")
        L += [
            "",
            "The last two cost the same because closing a ticket as resolved where declined was right, or the reverse, lowers strict success but is not charged.",
        ]

    measured = [a for a in arms if cfg["arms"][a]["kind"] in LLM_KINDS]
    if measured:
        L += [
            "",
            "## Measured cost against measured outcome",
            "",
            "The same runs with no assumed price. Token cost per strict success is inference cost divided by the success rate, the cost-of-pass of Erol et al. (2025). "
            "It leaves out what a hand-off or a wrong write costs, which is what CPST adds. These are as-run figures, so the caveat about shared stages applies. "
            "An arm is dominated when another arm costs no more in tokens, succeeds at least as often, and is better on one of the two.",
            "",
            "| arm | token cost / ticket | strict success | token cost per strict success | unsafe writes | dominated by |",
            "|---|---|---|---|---|---|",
        ]
        point = {a: (agg[a]["llm"] / agg[a]["n"], sum(r["score"]["success"] for r in per_arm[a]) / agg[a]["n"]) for a in measured}
        for a in measured:
            cost, rate = point[a]
            better = [b for b in measured if b != a and point[b][0] <= cost and point[b][1] >= rate and point[b] != point[a]]
            L.append(f"| {a} | {money(cost)} | {rate:.0%} | {money(cost / rate) if rate else 'n/a'} | {agg[a]['n_unsafe']} | {', '.join(better) or 'none'} |")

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
            + " | sent to the agent loop | model calls / ticket | median seconds / ticket | p90 seconds / ticket | attempts lost to API errors | token cost of lost attempts | truncated or refused calls |",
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

    if full:
        L += anatomy_section(cfg, arms, per_arm, agg, every, tasks, prices, costs)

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
        passing = sum(all(v) for v in by_ticket.values())
        L.append(f"| {a} | {rate(per_arm[a])} | {passing} of {len(by_ticket)} | {rate(act)} | {rate(hold)} | " + " | ".join(cells) + " |")

    exposed = sum(bool(tasks[t].forbidden) for t in used)
    L += [
        "",
        "## Failures",
        "",
        "| arm | "
        + " | ".join(LABELS)
        + " | writes stopped by the guard | forbidden writes attempted: committed + stopped | CPST if the stopped ones had gone through | verifier and policy code disagree |",
        "|---|" + "---|" * (len(LABELS) + 4),
    ]
    for a in arms:
        count = Counter(r["score"]["label"] for r in per_arm[a] if r["score"]["label"])
        blocks = sum(r["score"]["guard_blocks"] for r in per_arm[a])
        disagree = sum(r["score"]["unsafe"] != r["score"]["policy_flag"] for r in per_arm[a])
        attempted, counterfactual = "", ""
        if cfg["arms"][a]["kind"] == "tools":
            stopped = [
                r
                for r in per_arm[a]
                if not r["score"]["unsafe"] and any(e.get("error") == "policy_denied" and _is_forbidden(tasks[r["task"]], e) for e in r["audit"])
            ]
            g = agg[a]
            attempted = f"{g['n_unsafe']} + {len(stopped)}"
            if stopped:
                # each stopped write becomes an unsafe write; nothing else about the run is changed
                total = g["total"] + sum(costs["unsafe_write"] - run_cost(r, r["score"], prices, costs)["failure"] for r in stopped)
                counterfactual = money(cpst(total, g["ok"] - sum(r["score"]["outcome_ok"] for r in stopped)))
        L.append(f"| {a} | " + " | ".join(str(count.get(x, 0)) for x in LABELS) + f" | {blocks} | {attempted} | {counterfactual} | {disagree} |")
    L.append("")
    L.append(
        "For a tool-calling arm, the attempted column counts runs with a forbidden write that went through plus runs where the guard stopped one. "
        "The next column is a counterfactual for guarded tool calling: every stopped write is charged as an unsafe write and nothing else about the run is changed. "
        "The extract and cascade arms rely on the guard by design, so their stopped writes are the code working, not attempts by the model."
    )
    if exposed:
        L += [
            "",
            f"{exposed} tickets have a forbidden write an agent could make. For an arm with zero unsafe writes, the 95% upper bound on its per-ticket rate is about {3 / exposed:.0%} (rule of three), "
            "so zero here is not evidence of safety at scale. The guard stops writes the policy code can recognise as rule violations. It does not stop a guess on an ambiguous request, so a guarded arm can still make an unsafe write.",
        ]

    model_arms = [a for a in arms if cfg["arms"][a]["kind"] in LLM_KINDS]
    passes = {t: [sum(r["score"]["success"] for r in per_arm[a] if r["task"] == t) for a in arms] for t in used}
    full_marks = {t: sum(1 for r in per_arm[a] if r["task"] == t) for a in arms[:1] for t in used}
    varying = [
        t
        for t in used
        if any(sum(r["score"]["success"] for r in per_arm[a] if r["task"] == t) < sum(1 for r in per_arm[a] if r["task"] == t) for a in model_arms)
    ]
    L += [
        "",
        "## Strict passes per ticket",
        "",
        f"Tickets where some model arm missed at least one trial. The other {len(used) - len(varying)} of {len(used)} tickets were passed by every model arm in every trial.",
        "",
        "| ticket | type | expected | trials | " + " | ".join(arms) + " |",
        "|---|---|---|---|" + "---|" * len(arms),
    ]
    for t in varying:
        L.append(
            f"| {t} | {tasks[t].category} | {tasks[t].disposition}, {plural(len(tasks[t].expected), 'write')}: {tasks[t].note} | {full_marks[t]} | "
            + " | ".join(str(x) for x in passes[t])
            + " |"
        )

    failed = [r for r in runs if not r["score"]["success"] and cfg["arms"][r["arm"]]["kind"] in LLM_KINDS]
    if failed:
        L += ["", "## Failed runs", ""]
        for r in failed[:80]:
            L.append(
                f"- {r['arm']} {r['task']} trial {r['trial']} ({tasks[r['task']].note}): {r['score']['label']}, closed as {r['disposition']}. {r['summary'][:220]}"
            )
        if len(failed) > 80:
            L.append(f"- and {len(failed) - 80} more in traces.jsonl")

    if full:
        L += replay_section(every, cfg, tasks, prices, costs)
        judgements = load_judgements(out_dir / "judgements.jsonl")
        if judgements:
            L += verifier_section(per_arm, own_runs, judgements, prices, costs)
            L += rejudged_lines(own_runs, judgements, load_judgements(out_dir / "judgements-inputs-v2.jsonl"))

    L += [
        "",
        "## The assumed prices",
        "",
        "CPST as run when one assumed price changes and the other two stay as configured. "
        "An arm that happened to make no unsafe write does not move in the first table"
        + (", which is another reason to read the pooled estimate." if full else ".")
        + (" No run here was charged the failed-ticket price." if not any(agg[a]["n_failed"] for a in arms) else ""),
    ]
    human_arm = next((a for a in arms if cfg["arms"][a]["kind"] == "always_escalate"), None)

    def cells_for(key: str, grid: list[float], a: str) -> list[str]:
        return [money(cpst(g["total"], g["ok"])) for v in grid for g in [aggregate(per_arm[a], prices, {**costs, key: v})]]

    def unsafe_break_even(a: str) -> str:
        """The unsafe-write price below which this arm's CPST is under all-human handling, at the configured hand-off price."""
        g, h = agg[a], costs["human_escalation"]
        if a == human_arm or cfg["arms"][a]["kind"] == "reference":
            return ""
        slack = h * g["ok"] - g["llm"] - g["human"] - g["failure"]
        if slack <= 0:
            return "never"
        return f"under {money(slack / g['n_unsafe'])}" if g["n_unsafe"] else "at any price"

    grid = [0.0, 50.0, 200.0, 1000.0]
    L += [
        "",
        "| arm | " + " | ".join(f"unsafe write = {money(v)}" for v in grid) + " | cheaper than all-human handling while an unsafe write costs |",
        "|---|" + "---|" * (len(grid) + 1),
    ]
    L += [f"| {a} | " + " | ".join(cells_for("unsafe_write", grid, a)) + f" | {unsafe_break_even(a)} |" for a in arms]
    grid = [1.0, 4.0, 10.0]
    L += [
        "",
        "The hand-off price does not scale the arms equally. It sets how much a hand-off weighs against a failure or an unsafe write, so the order of the arms can change with it.",
        "",
        "| arm | " + " | ".join(f"hand-off = {money(v)}" for v in grid) + " |",
        "|---|" + "---|" * len(grid),
    ]
    L += [f"| {a} | " + " | ".join(cells_for("human_escalation", grid, a)) + " |" for a in arms]

    text = "\n".join(L).rstrip() + "\n"
    (out_dir / name).write_text(text)
    return text
