"""Cost attribution and CPST.

Cost of one run =
    model tokens (measured, priced per model)
  + human_escalation  if the ticket is handed to a person
  + unsafe_write      if a forbidden write went through
    or failed_task    if the ticket otherwise ends wrong (closed wrong, or a
                      wrong write left in the system even if then escalated)

CPST = total cost of all runs / runs with a correct end-to-end outcome.

A ticket handed to a human with nothing wrong written ends correct, and its
cost includes the human. So sending every ticket to a person gives 100% and a
CPST equal to the human cost, which is the number an agent has to beat.

Token cost is measured. The three other prices are assumptions set in the
config. The report shows how the result moves with the unsafe-write price
and with the hand-off price.
"""

from __future__ import annotations


def llm_cost(calls: list[dict], prices: dict) -> float:
    total = 0.0
    for c in calls:
        p = prices[c["model"]]
        total += (c["input"] * p["input"] + c["output"] * p["output"] + c["cache_read"] * p["cache_read"] + c["cache_write"] * p["cache_write"]) / 1_000_000
    return total


def run_cost(run: dict, score: dict, prices: dict, costs: dict) -> dict:
    """Cost of one run, split by where it comes from."""
    parts = {
        "llm": llm_cost(run["calls"], prices),
        "human": costs["human_escalation"] if score["handed"] else 0.0,
        "failure": costs["failed_task"] if not score["outcome_ok"] and not score["unsafe"] else 0.0,
        "unsafe": costs["unsafe_write"] if score["unsafe"] else 0.0,
    }
    parts["total"] = sum(parts.values())
    return parts


def cpst(total_cost: float, successes: int) -> float:
    return total_cost / successes if successes else float("inf")
