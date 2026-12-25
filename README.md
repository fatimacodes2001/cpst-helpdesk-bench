# cpst-helpdesk-bench

A small benchmark of helpdesk agent architectures, scored on cost per successful task (CPST).

An agent reads a helpdesk ticket and acts through a mock back-office API. A verifier then decides, from the state of that system and its audit log, whether the customer's request was met. It never reads what the agent says it did. Three ways of running the agent are compared on outcome, cost and type of failure.

What it shows:

- The cost of a helpdesk agent is in hand-offs and wrong writes. Tokens are under 0.1% of it.
- The cheapest safe design here is code first, an agent loop only for requests the code doesn't cover, and a person for anything unclear. Run live, it made no unsafe write on either ticket set and cost $1.18 and $2.47 per successful task, against $4.00 for all-human handling.
- Every number rebuilds from stored traces with no model call.

## Table of contents

- [Background](#background)
- [Install](#install)
- [Usage](#usage)
- [Results](#results)
- [Which architecture to use](#which-architecture-to-use)
- [Findings](#findings)
- [Limitations](#limitations)
- [Documentation](#documentation)
- [License](#license)

## Background

### The metric

```
CPST = total cost of all runs / runs that end correct
```

Cost is the measured tokens plus three assumed prices: $4 when a ticket is handed to a person, $12 when it ends wrong, and $50 for an unsafe write (a write the runbook forbids on that ticket, or a refund nobody asked for). A ticket handed to a person with nothing wrong written counts as ending correct, so sending every ticket to a person costs exactly $4.00. That is the number an agent has to beat.

### The three architectures

```mermaid
flowchart TD
    T(["Ticket"]) --> X["Extraction: one model call<br/>turns the ticket into a typed request"]
    X --> P{"Code plans the request<br/>against the records"}
    P -->|"plan found"| E["Code runs each step through the guarded API<br/>and re-reads the system to confirm it"]
    P -->|"abstains: no handler<br/>for this request"| L["Agent loop: the model calls<br/>the guarded API as tools"]
    P -->|"abstains: request<br/>is unclear"| H(["Handed to a person"])
    P -.->|"unclear, as<br/>first designed"| L
    E --> R(["Closed by the agent:<br/>resolved or declined"])
    E -->|"a step needs a person"| H
    L --> R
    L -->|"escalates"| H
```

| architecture | path through the diagram | model calls per ticket |
|---|---|---|
| `tools` | The agent loop only. The model gets the runbook and the API as tools and works the ticket itself. | about 3 |
| `extract` | Extraction and code only. The model never touches the API, and anything the code will not act on goes to a person. | 1 |
| `cascade` | The whole diagram: code first, the agent loop as the fallback. | about 1.6 |

Three terms the results depend on:

- "Guarded" means the API refuses a write that its policy code recognises as breaking the runbook. `tools` was run with the guard off and with it on. The other two always run with it on.
- The code "abstains" when it will not act. Either it has no handler for the request, or the request is unclear: it cannot tell what is wanted or which record is meant.
- "As designed" is the first version of the code, where the cascade sent both kinds of abstention to the agent loop (the dotted edge). "With the fixes" has the three changes listed under [Which architecture to use](#which-architecture-to-use).

### Models

All runs use open-weight models on NVIDIA's free hosted endpoints: `nvidia/nemotron-3.5-lightning-30b-a3b` (small), `nvidia/nemotron-3.5-super-vl-120b-a12b` (large) and `z-ai/glm-5.3-flash` (a second small model). No frontier model was run. [configs/anthropic.yaml](configs/anthropic.yaml) holds the same arms for Claude Opus 5.5 and Haiku 5.5 and would cost about $1.60 per trial at the token volumes measured here.

## Install

Requires Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

## Usage

Reproduce the results. No API key is needed, and no model is called:

```bash
uv run pytest             # the test suite
uv run cpst-bench tasks   # list the tickets
uv run cpst-bench report  # rebuild the main reports from the committed traces
uv run cpst-bench report --config configs/heldout.yaml --out runs/heldout
```

The `report` commands reproduce the committed reports exactly, so `git diff` stays empty.

Run against models:

```bash
cp .env.example .env      # add a free key from build.nvidia.com
uv run cpst-bench run --limit 4 --trials 1 --out runs/smoke   # four tickets, checks the live path
uv run cpst-bench run --out runs/local     # a fresh full run, resumable
uv run cpst-bench judge --out runs/local   # runtime verifier over the stored runs
```

Without `--out`, commands use `runs/nvidia`, so `run` would resume the committed run and append to its traces. The config defaults to [configs/nvidia.yaml](configs/nvidia.yaml). Any OpenAI-compatible endpoint works by adding a provider entry there.

## Results

### Main set

| | handed to a person | unsafe writes per 100 tickets | CPST (95% interval) |
|---|---|---|---|
| all human | 100% | 0 | $4.00 |
| `extract`, as designed (version 1) | 38% | 1.1 | $2.13 (1.11 to 3.99) |
| `cascade`, as designed | 28% | 1.4 | $1.90 (0.75 to 4.14) |
| `tools`, guarded | 30% | 0.5 | $1.45 (0.71 to 2.49) |
| `extract`, with the fixes (version 3) | 39% | 0 | $1.57 (1.06 to 2.12) |
| `cascade`, with the fixes (version 3 with the routing rule) | 29% | 0 | $1.18 (0.71 to 1.65) |
| perfect agent | 29% | 0 | $1.18 |

The perfect agent replays the expected outcome, so its CPST is the floor for this ticket mix. It still hands ten of the 34 tickets to a person, because the runbook requires it.

The CPST column is a pooled estimate. `extract` and `cascade` make the same extraction call, and the cascade's fallback is the same procedure as guarded `tools`. With three trials per ticket, an arm's own score depends on which rare bad samples it happened to draw. Scored on their own runs, the cascade came out at $1.19, `tools` at $1.70 and `extract` at $2.46, and the cascade led only because it didn't draw the one bad extraction that the `extract` arm drew twice. The pooled figures use every stored sample of each stage: 275 extractions and 118 agent-loop runs.

The intervals are wide and they overlap. The fixed cascade is at the floor on this set, but the data cannot show that it beats guarded `tools`.

Full tables: [runs/nvidia/REPORT.md](runs/nvidia/REPORT.md). This table is its [pooled estimate](runs/nvidia/REPORT.md#pooled-estimate). The same architectures on a second small model are in [REPORT-second-model.md](runs/nvidia/REPORT-second-model.md), and the cascade with the large model as its fallback in [REPORT-large-fallback.md](runs/nvidia/REPORT-large-fallback.md).

### Held-out set

Sixteen new tickets were written to target the failures above, committed before any model saw them, and run on the large model with the first two fixes frozen. This table is as run.

| | unsafe writes | CPST |
|---|---|---|
| all human | 0 of 48 | $4.00 |
| `cascade`, as designed | 10 of 48 | $17.26 |
| `extract`, as designed | 3 of 48 | $7.17 |
| `cascade`, with the first two fixes | 4 of 48 | $6.91 |
| `tools`, guarded | 4 of 48 | $6.09 |
| perfect agent | 0 of 48 | $1.75 |

On the five ambiguous tickets the cascade as designed made an unsafe write in 8 of 15 runs, and with the two fixes in 1 of 15. Unsafe writes fell on three of those tickets and rose on none, and the two fixes lowered CPST by $10.35 (95% interval $1.35 to $23.64). The fixes moved things in the direction they were written for, out of sample. Five tickets are too few to claim more.

In this run every agent arm still cost more than sending everything to a person. A third of this set is refund requests where two invoices could be meant, and each guess costs $50. That conclusion depends on the price: the fixed cascade beats all-human handling while an unsafe write costs under $18, and guarded `tools` while it costs under $27.

The run also exposed a third defect ("the latest 79 charge" took $79 from a $450 invoice), which version 3 fixes. With it the pooled estimate for the cascade is $2.25 against a floor of $1.75, but version 3 was written after seeing this set.

Full tables: [runs/heldout/REPORT.md](runs/heldout/REPORT.md).

### Confirmation run

The figures for the fixed arms above are estimates: stored model outputs replayed through the final code. To check them, the final configuration was run live on both sets, three trials each, after the estimates were committed.

| set | arm | estimated from stored outputs | run live |
|---|---|---|---|
| main, small model | `extract`, with the fixes | $1.57 (1.06 to 2.12), no unsafe write | $1.61, 0 unsafe writes in 102 runs |
| main, small model | `cascade`, with the fixes | $1.18 (0.71 to 1.65), no unsafe write | $1.18, 0 unsafe writes in 102 runs |
| held-out, large model | `extract`, with the fixes | $2.56 (1.81 to 3.28), no unsafe write | $2.50, 0 unsafe writes in 48 runs |
| held-out, large model | `cascade`, with the fixes | $2.25 (1.75 to 2.75), no unsafe write | $2.47, 0 unsafe writes in 48 runs |

All four live results fall inside the estimated intervals. On the main set the live cascade got every ticket strictly right in all three trials. On the held-out set both fixed arms now beat all-human handling ($4.00), with the perfect agent at $1.75.

The live run also found one failure the estimate did not predict. A ticket with no clear request was extracted as a request the code doesn't cover, so the routing rule sent it to the agent loop, which closed it as resolved. That is 1 run in 48, charged as a failed ticket. The routing rule is only as good as the extraction's choice between "unclear" and "not covered".

This run uses fresh model samples on the same tickets. It confirms the replay. It is not a test of version 3 on new tickets.

Full tables: [runs/confirm/REPORT.md](runs/confirm/REPORT.md) and [runs/confirm-heldout/REPORT.md](runs/confirm-heldout/REPORT.md).

## Which architecture to use

Keep the cascade with the fixes: the typed path first, an agent loop only for requests the code doesn't cover, and a person for anything unclear. Run live it made no unsafe write on either set. On the main set it hands over as few tickets as a perfect agent, and most tickets go through code that can be read and tested.

The first design got one thing wrong: where unclear requests go. Everything the typed path abstained on went to the agent loop. On the held-out set the extraction step abstained correctly on 42 of 45 ambiguous samples, and the agent loop it handed them to then guessed in half of its runs. The two kinds of abstention now go to different places: uncovered requests to the agent loop, unclear ones to a person.

The three fixes, each measured by replaying stored model outputs through the new code ([replay section of the report](runs/nvidia/REPORT.md#fixes-measured-by-replay)):

1. Version 2 of the typed path abstains when the extraction has a field the code would ignore, or asks for "the latest" invoice when another has the same amount. Written after the main run, frozen, and tested on the held-out set.
2. The routing rule for the cascade sends an unclear request to a person. Written and tested at the same time as version 2.
3. Version 3 abstains when "the latest" invoice is requested with an amount that is not that invoice's amount. Written after the held-out run, so it is in-sample on both sets.

The choice depends on the conditions:

| if | use | because |
|---|---|---|
| there is no time to write code per intent, and a wrong write is cheap to reverse | `tools`, guarded | no per-intent code, and the guard does stop rule violations. It costs about 0.5 unsafe writes per 100 tickets more than the fixed cascade. |
| a wrong write is expensive and most volume falls on a few stable intents | `cascade` with the fixes | at the floor on the main set, live, and the arm whose agent loop sees the fewest unclear requests |
| every action has to be explained by code a reviewer can read | `extract` with the fixes | the model never touches the API. The price is the highest hand-off rate. |
| ambiguous requests are common and a wrong write is expensive | `cascade` with the fixes, with a person checking each new kind of request first | $2.47 against $4.00 on the held-out set, live. But each rule was written after a failure, and with only the first two fixes no agent arm beat all-human handling. |

These choices move with the assumed prices. Pooled on the main set, at a $1 hand-off `extract` with the fixes ($0.39) beats guarded `tools` ($0.55), and at a $10 hand-off the cascade as designed ($3.61) beats `extract` with the fixes ($3.93).

Next steps, in order:

1. Run the runtime verifier as a gate, called only when the agent is about to write. All its false alarms were on tickets where nothing was written. Projected from its stored verdicts, gating only writes takes `tools` from $1.70 to $1.23 on the main set. That projection rests on four bad closes, of which it caught three.
2. Let the agent ask the customer. The benchmark is single-turn, so an unclear request can only be guessed at or handed over.
3. Put a frontier model on the fallback. Nothing here shows that a stronger model removes the guessing: the large model guessed in 4 of 15 runs on the held-out ambiguous tickets.

An agreement gate (extract three times, act only if the plans agree) is a cheap complement to the rules and no more. It takes `extract` from $2.13 to $1.64 on the main set and from $7.15 to $4.34 on the held-out set, which is still above all-human handling, because it can't catch a request the model misreads the same way every time ([details](docs/DECISIONS.md#the-agreement-gate-was-a-second-lucky-draw)).

## Findings

1. Tokens are a very small part of the cost: $0.0002 to $0.0016 a ticket. In the agent loop, 87% of input tokens are the fixed prefix (system prompt, runbook, tool schemas) and 94% had already been sent by an earlier request. At Claude Opus 5.5 list prices the same token volume would cost $0.0375 a ticket, about 2% of CPST, and prompt caching would halve it ([token anatomy](runs/nvidia/REPORT.md#token-anatomy-and-cost-levers)).
2. The guard stops what it can see. On the main set it stopped the same forbidden refund in 3 of 3 trials. Had those gone through, that arm's CPST would be $3.30, not $1.70. It can't see a guess, because picking one of two invoices breaks no coded rule.
3. Guessing on an unclear request was the main failure in every architecture and every model, and the cascade's two stages differ on it. Extraction mostly abstains. Given an ambiguous held-out ticket, the agent loop guessed in 4 of 15 runs as a `tools` arm and in 7 of 14 as the cascade's fallback.
4. The runtime verifier caught 3 of 4 bad closes and raised 24 false alarms on 276 good ones, all on tickets declined with nothing written. Nearly all of those came from inputs it had not been given. With them added, judging the 50 affected closes again gave 1 false alarm, in-sample ([runtime verifier](runs/nvidia/REPORT.md#runtime-verifier)).
5. Results are less consistent than the averages suggest. The share of tickets an arm gets strictly right in all three trials (pass^3) is 82% to 100% on the main set and 56% to 88% on the held-out set.
6. Most unsafe writes moved the right amount of money to the wrong place. Of the 28 unsafe runs across both sets, 2 broke a coded rule. The other 26 were refunds the policy code allowed: the amount the customer asked for, sent to one of two possible invoices, booked against the wrong one, or paid twice.

## Limitations

- The sets are small and come from one source. The tickets, the runbook, the policy code, the extraction schema and the prompts were written together, so they share blind spots. The held-out set is new wording on the same world, written knowing what the fixes did.
- The costly events are rare. On the main set one ticket carries most of the avoidable cost, and the as-run ranking is not stable from trial to trial. The intervals are bootstrap intervals over 34 and 16 tickets, which are probably too narrow at this size.
- No frontier model was run. The frontier figures are a cost projection from measured token volumes.
- The held-out set ran on the large model, because the small model's free quota was exhausted. It tests the direction of the fixes and says little about the main-set numbers.
- The third fix is in-sample on both sets. The confirmation run uses fresh model samples on the same tickets, so it does not test that fix on new ones. The agreement gate was measured on stored extractions and not run live.
- The runtime verifier was scored offline on 280 closes. It did not run as a gate inside the workflow, and its gate figures are projections.
- The hand-off, failure and unsafe-write prices are assumptions. They are flat, they don't scale with the amount involved, and the order of the arms depends on them.

More limitations, on the ticket mix and the scoring, are in the [method notes](docs/METHOD.md#limits-of-the-scoring).

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): diagrams, the arms that were run, what a run stores, glossary
- [docs/METHOD.md](docs/METHOD.md): tickets, verification, cost model, statistics, prior work
- [docs/DECISIONS.md](docs/DECISIONS.md): the trade-offs across model capability, inference cost, reliability, latency and engineering time, and what was chosen each time

## License

[MIT](LICENSE)
