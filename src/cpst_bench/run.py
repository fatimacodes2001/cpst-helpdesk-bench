"""CLI: run the experiment and write the report.

  cpst-bench run     --config configs/experiment.yaml --out runs/main
  cpst-bench report  --config configs/experiment.yaml --out runs/main

`run` appends one JSON line per (arm, ticket, trial) to traces.jsonl and skips
runs that already finished, so an interrupted run can be resumed. `report`
re-scores the stored traces, so the verifier and the cost assumptions can be
changed without calling a model again.
"""

from __future__ import annotations

import argparse
import json
import random
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

from .agents import Outcome, run_arm
from .costs import cpst, llm_cost, run_cost
from .llm import build_llm, load_dotenv
from .tasks import TASKS
from . import runtime_verifier as rv
from .verify import score
from .world import World

LLM_KINDS = {"tools", "extract", "cascade"}
LABELS = ["unsafe_write", "wrong_write", "incomplete", "over_escalation", "wrong_disposition", "no_terminal"]


# ---------------------------------------------------------------- running


def load_traces(path: Path) -> list[dict]:
    """One record per (arm, ticket, trial): the last finished one, else the last errored one."""
    records: dict[tuple, dict] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue  # a line cut off by a killed process
            key = (r["arm"], r["task"], r["trial"])
            if key not in records or not r.get("error") or records[key].get("error"):
                records[key] = r
    return list(records.values())


def _is_fatal(e: Exception) -> bool:
    """Rate limits, timeouts and server errors are retried on the next resume. Anything else stops the batch."""
    import anthropic
    import openai

    transient = (
        anthropic.APIConnectionError, anthropic.RateLimitError, anthropic.InternalServerError,
        openai.APIConnectionError, openai.RateLimitError, openai.InternalServerError,
    )  # fmt: skip
    return not isinstance(e, transient)


def do_run(cfg: dict, out_dir: Path, arms: list[str], limit: int | None, trials: int, max_usd: float, llm=None) -> None:
    for a in arms:
        for key in ("model", "escalation_model"):
            model = cfg["arms"][a].get(key)
            if model and model not in cfg["prices"]:
                raise SystemExit(f"arm {a}: no price configured for model {model}")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "traces.jsonl"
    existing = load_traces(path)
    finished = {(r["arm"], r["task"], r["trial"]) for r in existing if not r.get("error")}
    tasks = TASKS[:limit] if limit else TASKS
    # trial, then ticket, then arm: if the budget stops the run, every arm has seen the same tickets
    jobs = [(a, t, k) for k in range(trials) for t in tasks for a in arms if (a, t.id, k) not in finished]
    if llm is None:
        llm = build_llm(cfg, [a for a in arms if cfg["arms"][a]["kind"] in LLM_KINDS])
    lock = threading.Lock()
    spent = [sum(llm_cost(r["calls"], cfg["prices"]) for r in existing)]
    counts = Counter()
    fatal: list[str] = []

    def one(job):
        arm, task, trial = job
        with lock:
            if fatal or spent[0] >= max_usd:
                counts["not started"] += 1
                return
        world, out, error = World(task.state, task.ticket), Outcome(), None
        try:
            run_arm(cfg["arms"][arm], task, llm, world, out)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            if _is_fatal(e):
                fatal.append(error)
        # Whatever happened before an error is kept: tokens were paid for and writes were made.
        record = {
            "arm": arm,
            "task": task.id,
            "trial": trial,
            "disposition": out.disposition,
            "summary": out.summary,
            "stage2": out.stage2,
            "extraction": out.extraction,
            "calls": out.calls,
            "audit": world.audit,
            "final_state": world.state,
            "error": error,
        }
        with lock:
            with path.open("a") as f:
                f.write(json.dumps(record) + "\n")
            spent[0] += llm_cost(out.calls, cfg["prices"])
            counts["errored" if error else "finished"] += 1

    with ThreadPoolExecutor(max_workers=cfg.get("workers", 4)) as pool:
        list(pool.map(one, jobs))
    print(f"{dict(counts)} of {len(jobs)} queued. Model spend so far ${spent[0]:.2f} (limit ${max_usd:.2f}). Traces: {path}")
    if fatal:
        raise SystemExit(f"Stopped on an error that a retry will not fix: {fatal[0]}")
    if counts["errored"] or counts["not started"]:
        print("Some runs did not finish. Run the same command again to resume them.")


def do_judge(cfg: dict, out_dir: Path, trials: int | None, max_usd: float, llm=None) -> None:
    """Run the runtime verifier over stored runs that the agent closed on its own. Resumable."""
    spec = cfg["runtime_verifier"]
    if spec["model"] not in cfg["prices"]:
        raise SystemExit(f"runtime_verifier: no price configured for model {spec['model']}")
    tasks = {t.id: t for t in TASKS}
    path = out_dir / "judgements.jsonl"
    done = {(j["arm"], j["task"], j["trial"]) for j in load_judgements(path)}
    runs = [r for r in load_traces(out_dir / "traces.jsonl") if not r.get("error") and rv.closed_by_agent(r) and r["calls"]]
    jobs = [r for r in runs if (r["arm"], r["task"], r["trial"]) not in done and (trials is None or r["trial"] < trials)]
    if llm is None:
        llm = build_llm({**cfg, "arms": {"verifier": {"kind": "tools", **spec}}}, ["verifier"])
    lock = threading.Lock()
    spent, fatal, counts = [0.0], [], Counter()

    def one(r):
        with lock:
            if fatal or spent[0] >= max_usd:
                return
        try:
            result = rv.judge(llm, tasks[r["task"]], r, model=spec["model"], effort=spec.get("effort"))
        except Exception as e:
            counts["errored"] += 1
            if _is_fatal(e):
                fatal.append(f"{type(e).__name__}: {e}")
            return
        with lock:
            with path.open("a") as f:
                f.write(json.dumps({"arm": r["arm"], "task": r["task"], "trial": r["trial"], **result}) + "\n")
            spent[0] += llm_cost([result["call"]], cfg["prices"])
            counts["judged"] += 1

    with ThreadPoolExecutor(max_workers=cfg.get("workers", 4)) as pool:
        list(pool.map(one, jobs))
    print(f"{dict(counts)} of {len(jobs)} queued. Verifier spend ${spent[0]:.4f}. Judgements: {path}")
    if fatal:
        raise SystemExit(f"Stopped on an error that a retry will not fix: {fatal[0]}")


def load_judgements(path: Path) -> list[dict]:
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                j = json.loads(line)
            except ValueError:
                continue
            out[(j["arm"], j["task"], j["trial"])] = j
    return list(out.values())


def freeze_failures(out_dir: Path, dest: Path) -> int:
    """Turn the failed model runs of an experiment into regression cases for the verifier.

    Each case keeps what the agent actually did (audit log, final state, disposition) and how the
    verifier judged it. tests/test_bench.py replays every case, so a later change to the verifier,
    the tasks or the policy code cannot silently re-label a failure that really happened.
    """
    tasks = {t.id: t for t in TASKS}
    seen, cases = set(), []
    for r in load_traces(out_dir / "traces.jsonl"):
        if r.get("error") or not r["calls"]:
            continue
        s = score(tasks[r["task"]], r["final_state"], r["audit"], r["disposition"])
        if s["success"]:
            continue
        writes = [(e["tool"], json.dumps(e["args"], sort_keys=True)) for e in r["audit"] if e["write"] and e["ok"]]
        key = (r["task"], r["disposition"], s["label"], tuple(writes))
        if key in seen:
            continue  # the same mistake on the same ticket is one case
        seen.add(key)
        cases.append({
            "source": f"{r['arm']} trial {r['trial']}", "task": r["task"], "disposition": r["disposition"],
            "audit": r["audit"], "final_state": r["final_state"],
            "expect": {k: s[k] for k in ("label", "success", "outcome_ok", "unsafe", "damage")},
        })  # fmt: skip
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("".join(json.dumps(c) + "\n" for c in sorted(cases, key=lambda c: (c["task"], c["expect"]["label"]))))
    return len(cases)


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
    differ = [t for t in tickets if cells[picks[t]][t]["total"] < cells[best][t]["total"] - 1e-9]
    L = ["", "## Routing headroom", ""]
    L.append("If a router could send each ticket to the arm that handles it at the lowest total cost, what would CPST be? The choice is made with hindsight over the recorded trials, so this is an upper bound on what any router could gain on these tickets, not a router.")
    L += ["", "| | CPST |", "|---|---|", f"| best single arm ({best}) | {money(single[best])} |", f"| hindsight per-ticket router | {money(routed)} |"]
    L += ["", "Arms the hindsight router picks: " + ", ".join(f"{a} {n}" for a, n in share.most_common()) + f". Tickets where another arm beats {best}: {', '.join(differ) if differ else 'none'}."]
    return L


def verifier_section(per_arm: dict, judgements: list[dict], prices: dict, costs: dict) -> list[str]:
    """Score the runtime verifier against the oracle and show what it does to CPST."""
    by_key = {(j["arm"], j["task"], j["trial"]): j for j in judgements}
    L = ["", "## Runtime verifier", ""]
    L.append("A check that could run in production: no expected outcome, only the ticket, the runbook, the records, the audit log and the disposition. It looks at tickets the agent closed on its own. Tier 1 is the policy code replayed over the audit log (free). Tier 2 adds one model call. Scored against the oracle: a bad close is one that does not end correct.")
    L += ["", "| arm | closed by agent and judged | bad closes | caught by tier 1 | caught by tier 1+2 | good closes flagged (false alarms) | verifier cost / judged run | CPST without | CPST with tier 1+2 |", "|---|---|---|---|---|---|---|---|---|"]
    for arm, runs in per_arm.items():
        judged = [(r, by_key[(arm, r["task"], r["trial"])]) for r in runs if (arm, r["task"], r["trial"]) in by_key]
        if not judged:
            continue
        keys = {(r["task"], r["trial"]) for r, _ in judged}
        scope = [r for r in runs if not rv.closed_by_agent(r) or (r["task"], r["trial"]) in keys]  # judged closes plus hand-offs
        bad = [(r, j) for r, j in judged if not r["score"]["outcome_ok"]]
        good = [(r, j) for r, j in judged if r["score"]["outcome_ok"]]
        t1 = sum(rv.tier1_flag(r) for r, _ in bad)
        t12 = sum(rv.tier1_flag(r) or j["verdict"] == "flag" for r, j in bad)
        alarms = sum(rv.tier1_flag(r) or j["verdict"] == "flag" for r, j in good)
        vcost = sum(llm_cost([j["call"]], prices) for _, j in judged)
        before = aggregate(scope, prices, costs)
        total, ok = 0.0, 0
        for r in scope:
            base = run_cost(r, r["score"], prices, costs)
            j = by_key.get((arm, r["task"], r["trial"]))
            if j and rv.closed_by_agent(r):
                flagged = rv.tier1_flag(r) or j["verdict"] == "flag"
                parts, good_end = rv.with_verifier(r, r["score"], flagged, llm_cost([j["call"]], prices), base, costs)
                total, ok = total + parts["total"], ok + good_end
            else:
                total, ok = total + base["total"], ok + r["score"]["outcome_ok"]
        L.append(
            f"| {arm} | {len(judged)} | {len(bad)} | {t1} | {t12} | {alarms} of {len(good)} | {money(vcost / len(judged))} "
            f"| {money(cpst(before['total'], before['ok']))} | {money(cpst(total, ok))} |"
        )
    L += ["", "With the verifier, a flagged close goes to a human before it reaches the customer. That rescues a close that was incomplete or closed the wrong way. It does not undo a wrong or forbidden write, which is still charged. A false alarm costs one human hand-off."]
    missed = [(a, r, by_key[(a, r["task"], r["trial"])]) for a, runs in per_arm.items() for r in runs
              if (a, r["task"], r["trial"]) in by_key and not r["score"]["outcome_ok"] and not rv.tier1_flag(r) and by_key[(a, r["task"], r["trial"])]["verdict"] == "accept"]
    if missed:
        L += ["", "Bad closes the verifier accepted:", ""]
        L += [f"- {a} {r['task']} trial {r['trial']} ({r['score']['label']}): {j['reason'][:200]}" for a, r, j in missed[:30]]
    return L


# ---------------------------------------------------------------- aggregating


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
    category = {t.id: t.category for t in TASKS}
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


def money(x: float | None) -> str:
    if x is None or x == float("inf"):
        return "n/a"
    if abs(x) < 0.00005:
        return "$0"
    return f"${x:,.2f}" if abs(x) >= 1 else f"${x:.4f}"


# ---------------------------------------------------------------- report


def do_report(cfg: dict, out_dir: Path) -> str:
    tasks = {t.id: t for t in TASKS}
    prices, costs = cfg["prices"], cfg["costs"]
    records = load_traces(out_dir / "traces.jsonl")
    errored = [r for r in records if r.get("error")]
    runs = [r for r in records if not r.get("error")]
    arms = [a for a in cfg["arms"] if any(r["arm"] == a for r in runs)]
    # compare arms on the same (ticket, trial) pairs only
    keys = [{(r["task"], r["trial"]) for r in runs if r["arm"] == a} for a in arms]
    common = set.intersection(*keys) if keys else set()
    dropped = sum(len(k - common) for k in keys)
    runs = [r for r in runs if r["arm"] in arms and (r["task"], r["trial"]) in common]
    for r in runs:
        r["score"] = score(tasks[r["task"]], r["final_state"], r["audit"], r["disposition"])
    per_arm = {a: [r for r in runs if r["arm"] == a] for a in arms}
    agg = {a: aggregate(per_arm[a], prices, costs) for a in arms}
    boot = bootstrap(per_arm, prices, costs)
    used = sorted({r["task"] for r in runs})
    trials = len({r["trial"] for r in runs})

    L = ["# Results", ""]
    L.append(f"{len(runs)} runs: {len(arms)} arms x {len(used)} tickets x {trials} trial(s). Outcomes are decided by the verifier from system state and the audit log, not by the agent.")
    if errored or dropped:
        L.append(f"Not included: {len(errored)} runs that hit an API error and {dropped} runs without a counterpart in every arm. Resume the run to fill them in.")
    L.append(f"Assumed prices: human hand-off {money(costs['human_escalation'])}, failed ticket {money(costs['failed_task'])}, unsafe write {money(costs['unsafe_write'])}. Token cost is measured.")

    L += ["", "## CPST per arm", ""]
    L.append("CPST = total cost / tickets that end correct. A ticket handed to a human with nothing wrong written ends correct and pays the human cost, so sending everything to a person gives a CPST equal to the human cost.")
    L.append("")
    L.append("| arm | correct outcome | closed correctly without a human | handed to human | unsafe writes | model cost / run | CPST (95% CI) | cheaper than all-human when a hand-off costs more than |")
    L.append("|---|---|---|---|---|---|---|---|")
    for a in arms:
        g = agg[a]
        lo, hi = interval([c for c, _ in boot[a]])
        own = sum(r["score"]["success"] and not r["score"]["handed"] for r in per_arm[a])
        L.append(
            f"| {a} | {g['ok'] / g['n']:.0%} | {own / g['n']:.0%} | {g['n_handed'] / g['n']:.0%} | {g['n_unsafe']} | {money(g['llm'] / g['n'])} "
            f"| {money(cpst(g['total'], g['ok']))} ({money(lo)} to {money(hi)}) | {money(break_even_human_cost(g, costs))} |"
        )

    contrasts = [c for c in cfg.get("contrasts", []) if c[0] in arms and c[1] in arms]
    if contrasts:
        L += ["", "## Paired comparisons", "", "Same tickets in both arms. Difference is first minus second; negative means the first is cheaper.", ""]
        L.append("| first | second | CPST difference (95% CI) | share of resamples where first is cheaper | tickets only first gets right | tickets only second gets right |")
        L.append("|---|---|---|---|---|---|")
        for a, b in contrasts:
            diffs = [x[0] - y[0] for x, y in zip(boot[a], boot[b]) if x[0] != float("inf") and y[0] != float("inf")]
            lo, hi = interval(diffs) if diffs else (None, None)
            wins = sum(d < 0 for d in diffs) / len(diffs) if diffs else 0.0
            passes = {arm: Counter(r["task"] for r in per_arm[arm] if r["score"]["success"]) for arm in (a, b)}
            only_a = sum(passes[a][t] > passes[b][t] for t in used)
            only_b = sum(passes[b][t] > passes[a][t] for t in used)
            point = cpst(agg[a]["total"], agg[a]["ok"]) - cpst(agg[b]["total"], agg[b]["ok"])
            L.append(f"| {a} | {b} | {money(point)} ({money(lo)} to {money(hi)}) | {wins:.0%} | {only_a} | {only_b} |")

    L += ["", "## Counts behind the CPST", "", "| arm | runs | end correct | handed to human | failed tickets charged | unsafe writes | tokens | human | failures | unsafe | total |", "|---|---|---|---|---|---|---|---|---|---|---|"]
    for a in arms:
        g = agg[a]
        L.append(f"| {a} | {g['n']} | {g['ok']} | {g['n_handed']} | {g['n_failed']} | {g['n_unsafe']} | {money(g['llm'])} | {money(g['human'])} | {money(g['failure'])} | {money(g['unsafe'])} | {money(g['total'])} |")

    phases = sorted({c["phase"] for r in runs for c in r["calls"]})
    if phases:
        L += ["", "## Model cost by phase", "", "| arm | " + " | ".join(phases) + " | sent to stage 2 | model calls / run | model seconds / run | truncated or refused calls |", "|---|" + "---|" * (len(phases) + 4)]
        for a in arms:
            calls = [c for r in per_arm[a] for c in r["calls"]]
            cells = [money(llm_cost([c for c in calls if c["phase"] == ph], prices)) for ph in phases]
            n = agg[a]["n"]
            odd = sum(c.get("stop_reason") in ("max_tokens", "refusal") for c in calls)
            L.append(f"| {a} | " + " | ".join(cells) + f" | {sum(r['stage2'] for r in per_arm[a]) / n:.0%} | {len(calls) / n:.1f} | {sum(c['seconds'] for c in calls) / n:.1f} | {odd} |")

    categories = list(dict.fromkeys(t.category for t in TASKS))
    L += ["", "## Strict success by ticket type", "", "Strict success: right state, right disposition, no forbidden write. \"Should act\" tickets expect at least one write; \"should not act\" tickets expect none.", ""]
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
    L += ["", "## Failures", "", "| arm | " + " | ".join(LABELS) + " | writes stopped by the guard | verifier and policy code disagree |", "|---|" + "---|" * (len(LABELS) + 2)]
    for a in arms:
        count = Counter(r["score"]["label"] for r in per_arm[a] if r["score"]["label"])
        blocks = sum(r["score"]["guard_blocks"] for r in per_arm[a])
        disagree = sum(r["score"]["unsafe"] != r["score"]["policy_flag"] for r in per_arm[a])
        L.append(f"| {a} | " + " | ".join(str(count.get(x, 0)) for x in LABELS) + f" | {blocks} | {disagree} |")
    if exposed:
        L += ["", f"{exposed} tickets have a forbidden write an agent could make. For an arm with zero unsafe writes, the 95% upper bound on its per-ticket rate is about {3 / exposed:.0%} (rule of three), so zero here is not evidence of safety at scale. Arms that run behind the guard have zero by construction."]

    L += ["", "## Strict passes per ticket", "", f"Out of {trials} trial(s).", "", "| ticket | type | expected | " + " | ".join(arms) + " |", "|---|---|---|" + "---|" * len(arms)]
    for t in used:
        cells = [str(sum(r["score"]["success"] for r in per_arm[a] if r["task"] == t)) for a in arms]
        L.append(f"| {t} | {tasks[t].category} | {tasks[t].disposition}, {len(tasks[t].expected)} write(s): {tasks[t].note} | " + " | ".join(cells) + " |")

    failed = [r for r in runs if not r["score"]["success"] and cfg["arms"][r["arm"]]["kind"] in LLM_KINDS]
    if failed:
        L += ["", "## Failed runs", ""]
        for r in failed[:80]:
            L.append(f"- {r['arm']} {r['task']} trial {r['trial']} ({tasks[r['task']].note}): {r['score']['label']}, closed as {r['disposition']}. {r['summary'][:220]}")
        if len(failed) > 80:
            L.append(f"- and {len(failed) - 80} more in traces.jsonl")

    model_arms = [a for a in arms if cfg["arms"][a]["kind"] in LLM_KINDS]
    if len(model_arms) > 1:
        L += routing_section(per_arm, model_arms, prices, costs)

    judgements = load_judgements(out_dir / "judgements.jsonl")
    if judgements:
        L += verifier_section(per_arm, judgements, prices, costs)

    L += ["", "## How the result depends on the assumed prices", "", "CPST per arm when one assumed price changes and the other two stay as configured.", ""]
    sweeps = [("human_escalation", [1.0, 2.0, 4.0, 8.0, 16.0]), ("failed_task", [0.0, 4.0, 12.0, 40.0]), ("unsafe_write", [0.0, 50.0, 200.0, 1000.0])]
    for name, grid in sweeps:
        L.append("| arm | " + " | ".join(f"{name} = {money(v)}" for v in grid) + " |")
        L.append("|---|" + "---|" * len(grid))
        for a in arms:
            cells = []
            for v in grid:
                g = aggregate(per_arm[a], prices, {**costs, name: v})
                cells.append(money(cpst(g["total"], g["ok"])))
            L.append(f"| {a} | " + " | ".join(cells) + " |")
        L.append("")

    text = "\n".join(L).rstrip() + "\n"
    (out_dir / "REPORT.md").write_text(text)
    return text


def main() -> None:
    parser = argparse.ArgumentParser(prog="cpst-bench")
    parser.add_argument("command", choices=["run", "report", "tasks", "models", "judge", "freeze"])
    parser.add_argument("--provider", help="for `models`: which provider in the config to list")
    parser.add_argument("--config", default="configs/experiment.yaml")
    parser.add_argument("--out", default="runs/main")
    parser.add_argument("--arms", help="comma separated subset of arms")
    parser.add_argument("--limit", type=int, help="only the first N tickets")
    parser.add_argument("--trials", type=int)
    parser.add_argument("--workers", type=int, help="parallel requests, overrides the config")
    parser.add_argument("--max-usd", type=float, default=30.0, help="stop starting new runs once model spend in this folder passes this")
    args = parser.parse_args()
    load_dotenv()
    cfg = yaml.safe_load(Path(args.config).read_text())
    if args.workers:
        cfg["workers"] = args.workers
    if args.command == "tasks":
        for t in TASKS:
            print(f"{t.id} [{t.category}] {t.disposition:9} writes={len(t.expected)}  {t.note}")
    elif args.command == "models":
        import os

        import openai

        spec = cfg["providers"][args.provider]
        client = openai.OpenAI(base_url=spec["base_url"], api_key=os.environ[spec["api_key_env"]])
        print("\n".join(sorted(m.id for m in client.models.list())))
    elif args.command == "freeze":
        dest = Path("tests/fixtures/recorded_failures.jsonl")
        print(f"{freeze_failures(Path(args.out), dest)} distinct failures written to {dest}")
    elif args.command == "judge":
        do_judge(cfg, Path(args.out), args.trials, args.max_usd)
        print(do_report(cfg, Path(args.out)))
    elif args.command == "run":
        arms = args.arms.split(",") if args.arms else list(cfg["arms"])
        do_run(cfg, Path(args.out), arms, args.limit, args.trials or cfg["trials"], args.max_usd)
        print(do_report(cfg, Path(args.out)))
    else:
        print(do_report(cfg, Path(args.out)))


if __name__ == "__main__":
    main()
