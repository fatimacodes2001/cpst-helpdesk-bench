"""Running the experiment: one JSON line per (arm, ticket, trial) in traces.jsonl.

Runs that already finished are skipped, so an interrupted run can be resumed. A run that hits an
API error is kept on record with what happened up to the error, left out of the scores and
retried on the next invocation.
"""

from __future__ import annotations

import json
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import runtime_verifier as rv
from .agents import Outcome, run_arm
from .costs import llm_cost
from .llm import build_llm
from .tasks import ALL_TASKS, ticket_set
from .verify import score
from .world import World

LLM_KINDS = {"tools", "extract", "cascade"}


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


def attempt_counts(path: Path) -> dict:
    """Per arm: attempts in the file, how many died on an API error, and the model calls those had already made."""
    counts: dict = {}
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            c = counts.setdefault(r["arm"], {"all": 0, "errored": 0, "lost_calls": []})
            c["all"] += 1
            if r.get("error"):
                c["errored"] += 1
                c["lost_calls"] += r["calls"]  # model calls that were paid for before the attempt died
    return counts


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
    pool = ticket_set(cfg.get("tickets", "main"))
    tasks = pool[:limit] if limit else pool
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


def do_judge(
    cfg: dict,
    out_dir: Path,
    trials: int | None,
    max_usd: float,
    llm=None,
    arms: list[str] | None = None,
    tickets: list[str] | None = None,
    name: str = "judgements.jsonl",
    inputs: int = 2,
) -> None:
    """Run the runtime verifier over stored runs that the agent closed on its own. Resumable.

    `tickets`, `name` and `inputs` let a subset be judged again into a second file, to test a
    change to what the verifier is shown without overwriting the first judgements. Each judgement
    records the version of the inputs it was made with.
    """
    spec = cfg["runtime_verifier"]
    if spec["model"] not in cfg["prices"]:
        raise SystemExit(f"runtime_verifier: no price configured for model {spec['model']}")
    tasks = ALL_TASKS
    path = out_dir / name
    done = {(j["arm"], j["task"], j["trial"]) for j in load_judgements(path)}
    runs = [r for r in load_traces(out_dir / "traces.jsonl") if not r.get("error") and rv.closed_by_agent(r) and r["calls"]]
    jobs = [
        r
        for r in runs
        if (r["arm"], r["task"], r["trial"]) not in done
        and (trials is None or r["trial"] < trials)
        and (arms is None or r["arm"] in arms)
        and (tickets is None or r["task"] in tickets)
    ]
    if llm is None:
        llm = build_llm({**cfg, "arms": {"verifier": {"kind": "tools", **spec}}}, ["verifier"])
    lock = threading.Lock()
    spent, fatal, counts = [0.0], [], Counter()

    def one(r):
        with lock:
            if fatal or spent[0] >= max_usd:
                return
        try:
            result = rv.judge(llm, tasks[r["task"]], r, model=spec["model"], effort=spec.get("effort"), inputs=inputs)
        except Exception as e:
            counts["errored"] += 1
            if _is_fatal(e):
                fatal.append(f"{type(e).__name__}: {e}")
            return
        with lock:
            with path.open("a") as f:
                f.write(json.dumps({"arm": r["arm"], "task": r["task"], "trial": r["trial"], "inputs": inputs, **result}) + "\n")
            spent[0] += llm_cost([result["call"]], cfg["prices"])
            counts["judged"] += 1

    with ThreadPoolExecutor(max_workers=cfg.get("workers", 4)) as pool:
        list(pool.map(one, jobs))
    print(f"{dict(counts)} of {len(jobs)} queued. Verifier spend ${spent[0]:.4f}. Judgements: {path}")
    if fatal:
        raise SystemExit(f"Stopped on an error that a retry will not fix: {fatal[0]}")


def freeze_failures(out_dir: Path, dest: Path) -> int:
    """Turn the failed model runs of an experiment into regression cases for the verifier.

    Each case keeps what the agent actually did (audit log, final state, disposition) and how the
    verifier judged it. tests/test_recorded_failures.py replays every case, so a later change to the verifier,
    the tasks or the policy code cannot silently re-label a failure that really happened.
    """
    tasks = ALL_TASKS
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
