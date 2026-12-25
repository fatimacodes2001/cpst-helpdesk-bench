"""Analyses that go beyond scoring each arm on its own runs. Nothing here calls a model.

pooled   Arms share stages. `extract` and every `cascade` make the identical extraction call, and a
         cascade's fallback is the identical procedure to guarded tool calling. Scoring each arm on
         its own three trials per ticket lets one arm look good because it happened not to draw a
         rare bad sample that its neighbour drew. The pooled estimate uses every stored sample of a
         stage, whichever arm produced it, and composes the stages in code.

exact    Exact tests for a difference between two arms, which a bootstrap over tickets cannot give
         when one arm has no event to resample. Also pass^k and Wilson intervals.

anatomy  Where the tokens go, and what the usual cost levers would save.

agree    A retry-style gate for the typed path: act only if repeated extractions agree. Averaged
         over every choice of three stored extractions of a ticket, for the same reason as pooled.
"""

from __future__ import annotations

import json
import random
from collections import defaultdict
from itertools import combinations
from math import comb

from .agents import COVERAGE_REASONS, Outcome, execute, plan, ticket_prompt
from .costs import llm_cost
from .verify import score
from .world import World

VERSIONS = (1, 2, 3)

# ---------------------------------------------------------------- small helpers


def interval(values: list[float]) -> tuple[float, float]:
    v = sorted(x for x in values if x != float("inf"))
    if not v:
        return float("inf"), float("inf")
    return v[int(0.025 * len(v))], v[min(len(v) - 1, int(0.975 * len(v)))]


def strata_of(ticket_ids: list[str], category: dict, smallest: int = 4) -> list[list[str]]:
    """Tickets grouped by category for resampling. Categories with fewer than `smallest` tickets
    are merged into one group: resampling two tickets among themselves understates the spread."""
    groups = defaultdict(list)
    for t in ticket_ids:
        groups[category[t]].append(t)
    big = [ids for ids in groups.values() if len(ids) >= smallest]
    small = [t for ids in groups.values() if len(ids) < smallest for t in ids]
    return big + ([small] if small else [])


def fisher_two_sided(a_events: int, a_n: int, b_events: int, b_n: int) -> float:
    """Exact two-sided p-value that two arms share one event rate."""
    total, events = a_n + b_n, a_events + b_events
    if events == 0 or events == total:
        return 1.0

    def p(k):
        return comb(events, k) * comb(total - events, a_n - k) / comb(total, a_n)

    observed = p(a_events)
    lo, hi = max(0, a_n - (total - events)), min(events, a_n)
    return min(1.0, sum(p(k) for k in range(lo, hi + 1) if p(k) <= observed * (1 + 1e-9)))


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for k events in n. It behaves better than a normal interval at the small n used here."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    centre, half = p + z * z / (2 * n), z * (p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5
    return max(0.0, (centre - half) / (1 + z * z / n)), min(1.0, (centre + half) / (1 + z * z / n))


def pass_k(by_ticket: dict[str, list[bool]], k: int) -> float | None:
    """pass^k of tau-bench: the chance that k trials of a ticket all succeed, averaged over tickets.

    For a ticket with c successes in n trials that chance is C(c, k) / C(n, k). Tickets with fewer
    than k trials are left out.
    """
    values = [comb(sum(v), k) / comb(len(v), k) for v in by_ticket.values() if len(v) >= k]
    return sum(values) / len(values) if values else None


def sign_test(first_better: int, second_better: int) -> float:
    """Exact two-sided p-value that neither arm is more often the better one, over tickets where they differ."""
    n, k = first_better + second_better, min(first_better, second_better)
    if n == 0:
        return 1.0
    return min(1.0, 2 * sum(comb(n, i) for i in range(k + 1)) / 2**n)


# ---------------------------------------------------------------- pooled estimate


def _parts(sc: dict, tokens: float, costs: dict) -> dict:
    """Cost and outcome of one sample as numbers, so expectations can be taken over samples."""
    human = costs["human_escalation"] if sc["handed"] else 0.0
    unsafe = costs["unsafe_write"] if sc["unsafe"] else 0.0
    failure = costs["failed_task"] if not sc["outcome_ok"] and not sc["unsafe"] else 0.0
    return {
        "total": tokens + human + unsafe + failure,
        "tokens": tokens,
        "ok": float(sc["outcome_ok"]),
        "handed": float(sc["handed"]),
        "unsafe": float(sc["unsafe"]),
        "failed": float(not sc["outcome_ok"] and not sc["unsafe"]),
    }


def _mean(parts: list[dict]) -> dict:
    return {k: sum(p[k] for p in parts) / len(parts) for k in parts[0]}


def replay_typed(task, extraction, version: int):
    """Run the typed path's code on a stored extraction. Returns (score, None), or (None, reason) if it abstains."""
    world = World(task.state, task.ticket)
    steps, reason = plan(world, task.ticket, extraction if isinstance(extraction, dict) else None, version=version)
    if steps is None:
        return None, reason
    out = Outcome()
    execute(world, task.ticket, steps, out)
    return {**score(task, world.state, world.audit, out.disposition), "disposition": out.disposition}, None


def stage_samples(all_runs: list[dict], cfg: dict, tasks: dict, prices: dict, costs: dict, extract_model: str, loop_model: str):
    """Every stored sample of the two stages a cascade is built from.

    Returns (ext, loop, sources). ext[ticket] has one entry per stored extraction by `extract_model`:
    for each code version, the typed path's outcome on it or the reason it abstains. loop[ticket] has
    one entry per stored run of guarded tool calling on `loop_model`.
    """
    arms = cfg["arms"]
    ext, loop, sources = defaultdict(list), defaultdict(list), {"extract": set(), "loop": set()}
    escalated = {t: score(task, task.state, [], "escalated") for t, task in tasks.items()}

    # An unguarded tools arm is the same procedure as a guarded one unless the guard would have fired.
    never_fired = {
        a for a, spec in arms.items() if spec["kind"] == "tools" and not spec.get("guard")
        and not any(e["write"] and e["violation"] for r in all_runs if r["arm"] == a for e in r["audit"])
    }  # fmt: skip
    for r in all_runs:
        spec, task = arms[r["arm"]], tasks[r["task"]]
        if spec["kind"] in ("extract", "cascade") and spec["model"] == extract_model:
            tokens = llm_cost([c for c in r["calls"] if c["phase"] == "extract"], prices)
            entry = {"tokens": tokens, "escalated": _parts(escalated[r["task"]], tokens, costs)}
            for v in VERSIONS:
                sc, reason = replay_typed(task, r.get("extraction"), v)
                entry[v] = {"typed": _parts(sc, tokens, costs) if sc else None, "coverage": reason in COVERAGE_REASONS}
            ext[r["task"]].append(entry)
            sources["extract"].add(r["arm"])
        if spec["kind"] == "tools" and spec["model"] == loop_model and (spec.get("guard") or r["arm"] in never_fired):
            loop[r["task"]].append(_parts(r["score"], llm_cost(r["calls"], prices), costs))
            sources["loop"].add(r["arm"])
        if spec["kind"] == "cascade" and spec.get("escalation_model") == loop_model and r["stage2"]:
            # the typed path writes nothing before it abstains, so the run's outcome is the loop's outcome
            loop[r["task"]].append(_parts(r["score"], llm_cost([c for c in r["calls"] if c["phase"] == "stage2"], prices), costs))
            sources["loop"].add(r["arm"] + " (stage 2)")
    return ext, loop, sources


def _ticket_expectation(ext: list[dict], loop: list[dict], version: int, rule: bool, fallback: bool) -> dict:
    """Expected cost and outcome of one ticket under a variant, averaged over the stored samples."""
    loop_mean = _mean(loop) if loop else None
    per_sample = []
    for e in ext:
        typed = e[version]["typed"]
        if typed is not None:
            per_sample.append(typed)
        elif not fallback or (rule and not e[version]["coverage"]) or loop_mean is None:
            per_sample.append(e["escalated"])
        else:
            merged = dict(loop_mean)
            merged["total"] += e["tokens"]
            merged["tokens"] += e["tokens"]
            per_sample.append(merged)
    return _mean(per_sample)


def pooled_variants(ext: dict, loop: dict, category: dict, rounds: int = 1000) -> list[dict]:
    """Pooled CPST for each way of composing the stages, with a two-level bootstrap interval.

    The bootstrap resamples tickets, and within each drawn ticket resamples the stored samples of
    each stage, so the interval reflects both the ticket mix and the model's run-to-run variation.
    """
    tickets = sorted(t for t in ext if ext[t])
    strata = strata_of(tickets, category)
    variants = [
        ("extract, version 1", 1, False, False),
        ("extract, version 2", 2, False, False),
        ("extract, version 3", 3, False, False),
        ("cascade as designed (version 1, every abstention to the agent loop)", 1, False, True),
        ("cascade, version 1 with the routing rule", 1, True, True),
        ("cascade, version 2 without the routing rule", 2, False, True),
        ("cascade, version 2 with the routing rule", 2, True, True),
        ("cascade, version 3 with the routing rule", 3, True, True),
    ]

    def total(per_ticket: list[dict]) -> dict:
        s = {k: sum(p[k] for p in per_ticket) for k in per_ticket[0]}
        s["cpst"] = s["total"] / s["ok"] if s["ok"] else float("inf")
        s["n"] = len(per_ticket)
        return s

    def evaluate(ext_s, loop_s, draw):
        row = {}
        for name, version, rule, fallback in variants:
            row[name] = total([_ticket_expectation(ext_s[t], loop_s[t], version, rule, fallback) for t in draw])
        with_loop = [t for t in draw if loop_s[t]]
        if with_loop:
            row["guarded tool calling"] = total([_mean(loop_s[t]) for t in with_loop])
        return row

    point = evaluate(ext, loop, tickets)
    rng = random.Random(0)
    samples = defaultdict(list)
    for _ in range(rounds):
        draw = [t for ids in strata for t in rng.choices(ids, k=len(ids))]
        drawn = sorted(set(draw))  # a fixed order, so the same seed gives the same intervals in every process
        ext_s = {t: rng.choices(ext[t], k=len(ext[t])) for t in drawn}
        loop_s = {t: rng.choices(loop[t], k=len(loop[t])) if loop[t] else [] for t in drawn}
        for name, s in evaluate(ext_s, loop_s, draw).items():
            samples[name].append(s["cpst"])
    rows = []
    for name, s in point.items():
        lo, hi = interval(samples[name])
        rows.append({"name": name, "lo": lo, "hi": hi, "samples": samples[name], **s})
    return rows


# ---------------------------------------------------------------- agreement gate


def agreement_gate(samples: dict, tasks: dict, costs: dict, category: dict, version: int = 1, k: int = 3, rounds: int = 1000) -> dict:
    """Typed path behind an agreement gate: extract a ticket k times and act only if every extraction gives the same plan.

    `samples[ticket]` holds every stored extraction of that ticket by one model, whichever arm made
    it, as (extraction, token cost). The result averages over every way of choosing k of them, so it
    does not depend on which k one arm happened to draw. A ticket whose extractions differ, or agree
    on abstaining, goes to a person. Every decision pays for k extractions. With k=1 this is the
    typed path without a gate. The interval resamples tickets.
    """
    per_ticket, wrong = {}, {}
    for t, stored in samples.items():
        task = tasks[t]
        escalated = score(task, task.state, [], "escalated")
        keyed = []
        for extraction, tokens in stored:
            data = extraction if isinstance(extraction, dict) else None
            steps, _ = plan(World(task.state, task.ticket), task.ticket, data, version=version)
            sc, _ = replay_typed(task, data, version)
            keyed.append((json.dumps(steps, sort_keys=True) if steps is not None else None, sc, tokens))
        parts, agreed_wrong = [], 0
        choices = list(combinations(keyed, min(k, len(keyed))))
        for chosen in choices:
            tokens = sum(c[2] for c in chosen)
            first = chosen[0]
            if first[0] is not None and all(c[0] == first[0] for c in chosen):
                parts.append(_parts(first[1], tokens, costs))
                agreed_wrong += not first[1]["outcome_ok"]
            else:
                parts.append(_parts(escalated, tokens, costs))
        per_ticket[t] = _mean(parts)
        if agreed_wrong:
            wrong[t] = agreed_wrong / len(choices)

    def total(ids: list[str]) -> dict:
        s = {key: sum(per_ticket[t][key] for t in ids) for key in ("total", "ok", "handed", "unsafe", "failed")}
        s["cpst"] = s["total"] / s["ok"] if s["ok"] else float("inf")
        return s

    tickets = sorted(per_ticket)
    point = total(tickets)
    rng = random.Random(0)
    strata = strata_of(tickets, category)
    lo, hi = interval([total([t for ids in strata for t in rng.choices(ids, k=len(ids))])["cpst"] for _ in range(rounds)])
    return {**point, "lo": lo, "hi": hi, "n": len(tickets), "extractions": sum(len(v) for v in samples.values()), "wrong": wrong}


# ---------------------------------------------------------------- token anatomy


def _ols(xs: list[float], ys: list[float]) -> tuple[float, float]:
    """Intercept and slope of y on x."""
    n = len(xs)
    if n < 2:
        return (ys[0] if ys else 0.0), 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0
    return my - slope * mx, slope


def static_prefixes(all_runs: list[dict], tasks: dict) -> dict:
    """Tokens of the part of the prompt that never changes, per (model, kind of prompt).

    The first call of a tool loop or an extraction sends the fixed prefix (system prompt, runbook,
    tool schemas) plus the ticket. Regressing that call's input tokens on the length of the ticket
    text gives the prefix as the intercept.
    """
    points = defaultdict(lambda: ([], []))
    for r in all_runs:
        length = len(ticket_prompt(tasks[r["task"]].ticket))
        seen = set()
        for c in r["calls"]:
            kind = "extract" if c["phase"] == "extract" else "tools"
            if c["phase"] not in seen and c["phase"] != "verify":
                seen.add(c["phase"])
                xs, ys = points[(c["model"], kind)]
                xs.append(length)
                ys.append(c["input"] + c["cache_read"])
    return {key: max(0.0, _ols(xs, ys)[0]) for key, (xs, ys) in points.items()}


def token_anatomy(runs: list[dict], prefixes: dict) -> dict:
    """Per-ticket token profile of one arm."""
    n = len(runs)
    calls = [c for r in runs for c in r["calls"]]
    total_in = sum(c["input"] + c["cache_read"] for c in calls)
    total_out = sum(c["output"] for c in calls)
    static = repeat = 0.0
    visible = 0.0
    for r in runs:
        previous = {}
        for c in r["calls"]:
            kind = "extract" if c["phase"] == "extract" else "tools"
            prefix = prefixes.get((c["model"], kind), 0.0)
            size = c["input"] + c["cache_read"]
            static += min(prefix, size)
            repeat += min(size, previous.get(c["phase"], prefix))  # what an earlier request already sent
            previous[c["phase"]] = size
        text = "".join(json.dumps(e["args"]) for e in r["audit"]) + r["summary"]
        if isinstance(r.get("extraction"), dict):
            text += json.dumps(r["extraction"])
        visible += len(text) / 3.5
    return {
        "calls": len(calls) / n,
        "input": total_in / n,
        "output": total_out / n,
        "static_share": static / total_in if total_in else 0.0,
        "repeat_share": repeat / total_in if total_in else 0.0,
        "cache_read_share": sum(c["cache_read"] for c in calls) / total_in if total_in else 0.0,
        "visible_output_share": min(1.0, visible / total_out) if total_out else 0.0,
        "repeat_tokens": repeat / n,
    }


def latency_fit(all_runs: list[dict]) -> dict:
    """Seconds per call as a + b * output tokens, per model."""
    points = defaultdict(lambda: ([], []))
    for r in all_runs:
        for c in r["calls"]:
            xs, ys = points[c["model"]]
            xs.append(c["output"])
            ys.append(c["seconds"])
    return {m: _ols(xs, ys) for m, (xs, ys) in points.items() if len(xs) >= 20}


def lever_costs(runs: list[dict], tasks: dict, prefixes: dict, price_of) -> dict:
    """Token cost per ticket of one arm as run, and under three projected levers, at one price point.

    price_of(model) gives input, output and cache_read in USD per million tokens. The projections keep the
    stored token volumes and change only how they are billed or which calls are made:
      caching      tokens an earlier request already sent are billed at the cache-read price
                   (the small write premium is ignored)
      record       the sender's record is attached to the ticket, so a loop that opens with that
                   lookup skips the call
      batch        extraction calls are billed at half price, as batch APIs do
    """
    n = len(runs)
    as_run = cached = record = batch = both = 0.0
    for r in runs:
        task = tasks[r["task"]]
        previous, first_loop_call = {}, None
        for i, c in enumerate(r["calls"]):
            kind = "extract" if c["phase"] == "extract" else "tools"
            size = c["input"] + c["cache_read"]
            rep = min(size, previous.get(c["phase"], prefixes.get((c["model"], kind), 0.0)))
            previous[c["phase"]] = size
            price = price_of(c["model"])
            full = (size * price["input"] + c["output"] * price["output"]) / 1e6
            with_cache = ((size - rep) * price["input"] + rep * price["cache_read"] + c["output"] * price["output"]) / 1e6
            as_run += full
            cached += with_cache
            batch += full * (0.5 if kind == "extract" else 1.0)
            if kind == "tools" and first_loop_call is None:
                first_loop_call = (full, with_cache)
            record += full
            both += with_cache
        opens_with_lookup = any(
            e["tool"] == "lookup_customer" and str(e["args"].get("email", "")).lower() == task.ticket.requester_email.lower() for e in r["audit"][:1]
        )
        if first_loop_call and opens_with_lookup and not isinstance(r.get("extraction"), (dict, str)):
            record -= first_loop_call[0]
            both -= first_loop_call[1]
    return {k: v / n for k, v in {"as_run": as_run, "caching": cached, "record": record, "batch": batch, "caching_and_record": both}.items()}
