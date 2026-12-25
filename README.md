# cpst-helpdesk-bench

A small benchmark of helpdesk agent architectures, scored on cost per successful task (CPST).

An agent reads a helpdesk ticket and acts through a mock back-office API. A verifier then decides, from the state of that system and its audit log, whether the customer's request was met. It never reads what the agent says it did. Three ways of running the agent are compared on outcome, cost and type of failure.

What it shows:

- The cost of a helpdesk agent is in hand-offs and wrong writes. Tokens are under 0.1% of it.
- A code-first design looked best on the tickets it was tuned on and lost on new ones. On tickets written after the code was frozen, a guarded tool-calling agent cost $1.70 to $1.91 per successful task with no unsafe write, against $4.00 for all-human handling and $4.91 to $5.85 for the code-first cascade.
- That result appeared only on held-out tickets. Every number here rebuilds from stored traces with no model call.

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

Cost is the measured tokens plus three assumed prices: $4 when a ticket is handed to a person, $12 when it ends wrong, and $50 for an unsafe write (a write the runbook forbids on that ticket, or a refund nobody asked for). A ticket handed to a person with nothing wrong written counts as ending correct, so sending every ticket to a person costs exactly $4.00, the baseline an agent has to beat.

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
- "As designed" is the first version of the code, where the cascade sent both kinds of abstention to the agent loop (the dotted edge). "Final" is the code after three fixes, described under [How the fixes were measured](#how-the-fixes-were-measured).

### Ticket sets and models

| set | tickets | written |
|---|---|---|
| main | 34 | first. The three fixes came out of failures on this set and the next. |
| first held-out | 16 | after the first two fixes, to target the failures on the main set |
| second held-out | 16 | after the code was frozen. No rule was written from it. |

Each held-out set was committed before any model ran on it. All runs use open-weight models on NVIDIA's free hosted endpoints: `nvidia/nemotron-3.5-lightning-30b-a3b` (small), `nvidia/nemotron-3.5-super-vl-120b-a12b` (large) and `z-ai/glm-5.3-flash` (a second small model). No frontier model was run. [configs/anthropic.yaml](configs/anthropic.yaml) holds the same arms for Claude Opus 5.5 and Haiku 5.5 and would cost about $1.60 per trial at the token volumes measured here.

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
uv run cpst-bench report --config configs/heldout2.yaml --out runs/heldout2
```

Each config under [configs/](configs/) has a run folder of the same name under [runs/](runs/). The `report` command reproduces the committed reports exactly, so `git diff` stays empty.

Run against models:

```bash
cp .env.example .env      # add a free key from build.nvidia.com
uv run cpst-bench run --limit 4 --trials 1 --out runs/smoke   # four tickets, checks the live path
uv run cpst-bench run --out runs/local     # a fresh full run, resumable
uv run cpst-bench judge --out runs/local   # runtime verifier over the stored runs
```

Without `--out`, commands use `runs/nvidia`, so `run` would resume the committed run and append to its traces. The config defaults to [configs/nvidia.yaml](configs/nvidia.yaml). Any OpenAI-compatible endpoint works by adding a provider entry there.

## Results

The final code, run live, three trials per ticket. Each cell is CPST and the number of unsafe writes.

| | main set, small model | first held-out, large model | second held-out, small model | second held-out, large model |
|---|---|---|---|---|
| all human | $4.00 | $4.00 | $4.00 | $4.00 |
| `tools`, guarded | $1.70, 1 in 101 runs | $6.09, 4 in 48 | $1.70, 0 in 48 | $1.91, 0 in 48 |
| `extract`, final | $1.61, 0 in 102 | $2.50, 0 in 48 | $3.56, 0 in 48 | $4.31, 1 in 48 |
| `cascade`, final | $1.18, 0 in 102 | $2.47, 0 in 48 | $5.85, 2 in 48 | $4.91, 2 in 48 |
| perfect agent | $1.18 | $1.75 | $1.50 | $1.50 |

The perfect agent replays the expected outcome, so its CPST is the floor for that ticket mix. It still hands over the tickets the runbook says need a person.

On the two sets its rules were written from, the cascade is the cheapest arm and makes no unsafe write. On the second held-out set it is the most expensive arm and costs more than sending every ticket to a person, while guarded `tools` is close to the floor on both models. The sets are small and the intervals are wide, but the direction is the same on both models.

The cascade failed on the two new tickets that describe an invoice without giving its id. On "refund my last 29 payment", the extraction kept "latest" and dropped the amount in 5 of 12 runs, and the code refunded the newest invoice, which was for $120. On "the most recent 79 on our account", the extraction put "79" in the invoice-id field in 9 of 12 runs, and the ticket was declined with the refund undone. The extraction step never sees the records, so it cannot resolve a description. The agent loop reads the invoice list first, and got both tickets right in 12 of 12 runs.

Guarded `tools` failed on the first held-out set, where a third of the tickets are refund requests that two invoices fit equally well. It picked one in 4 of 15 runs. On the two such tickets in the second held-out set it escalated every time.

Reports: [main set](runs/nvidia/REPORT.md), [first held-out](runs/heldout/REPORT.md), [second held-out](runs/heldout2/REPORT.md), and the live runs of the final code on the first two sets ([main](runs/confirm/REPORT.md), [held-out](runs/confirm-heldout/REPORT.md)).

### How the fixes were measured

The cascade as designed sent everything the typed path abstained on to the agent loop. Three fixes followed, each measured by replaying stored model outputs through the new code ([replay section](runs/nvidia/REPORT.md#fixes-measured-by-replay)):

1. Version 2 of the typed path abstains when the extraction has a field the code would ignore, or asks for "the latest" invoice when another has the same amount.
2. The routing rule sends an unclear request to a person. Only requests the code doesn't cover go to the agent loop.
3. Version 3 abstains when "the latest" invoice is requested with an amount that is not that invoice's amount.

On the main set, pooled over every stored sample of each stage:

| | handed to a person | unsafe writes per 100 tickets | CPST (95% interval) |
|---|---|---|---|
| `extract`, as designed | 38% | 1.1 | $2.13 (1.11 to 3.99) |
| `cascade`, as designed | 28% | 1.4 | $1.90 (0.75 to 4.14) |
| `tools`, guarded | 30% | 0.5 | $1.45 (0.71 to 2.49) |
| `extract`, final | 39% | 0 | $1.57 (1.06 to 2.12) |
| `cascade`, final | 29% | 0 | $1.18 (0.71 to 1.65) |

The figures are pooled because the arms share stages: `extract` and `cascade` make the same extraction call, and the cascade's fallback is the same procedure as guarded `tools`. Scored on its own three trials per ticket, an arm's result depends on which rare bad samples it drew. As run, the cascade as designed came out at $1.19 and `extract` at $2.46, only because the cascade didn't draw the one bad extraction that `extract` drew twice.

On the first held-out set, run with the first two fixes, the cascade's unsafe writes fell from 10 to 4 in 48 runs and its CPST from $17.26 to $6.91. On the five ambiguous tickets they fell on three and rose on none. No arm beat all-human handling in that run. Version 3 was written from what it exposed.

The estimates for the final code were then checked by running it live on those two sets. All four live figures fell inside the estimated intervals: $1.18 against an estimate of $1.18 and $1.61 against $1.57 on the main set, $2.47 against $2.25 and $2.50 against $2.56 on the first held-out set.

Each rule did what it was written for. On the second held-out set version 3 cut the typed path's unsafe writes from 8.3 to 2.1 per 100 tickets on the small model, and from 6.3 to 3.1 on the large one. It did not remove them, because the new tickets used a phrasing that no rule covered.

## Which architecture to use

Plan on guarded tool calling. On tickets written after the code was frozen it was the cheapest arm on both models, made no unsafe write in 96 runs, and needs no code per intent.

Use the typed path only for requests that name their record. Across every set, the typed path made 99 refunds where the invoice was given by id and 35 where it was given by date, and all 134 were correct. It made 35 refunds of "the latest" invoice, and 18 of them were unsafe. All of its unsafe writes came from that one reading. The narrower typed path this implies has not been built or run. It is the first item under [Not explored for lack of time](#not-explored-for-lack-of-time).

| if | use | because |
|---|---|---|
| customers describe records in their own words | `tools`, guarded | $1.70 and $1.91 against $4.00 on new tickets, with no unsafe write. It reads the records before acting. |
| requests name the record by id or date, or need no record (unlock, seats, plan), and each action has to be explained by code a reviewer can read | the typed path, for those requests only | no wrong refund in 134 that named their invoice. One model call instead of three. |
| two records often fit equally well, and a wrong write is expensive | a person, or a check before the write | the agent loop picked one in 4 of 15 such runs on the first held-out set |

These choices move with the assumed prices. On the first held-out set guarded `tools` beats all-human handling only while an unsafe write costs under $27.

An agreement gate (extract three times, act only if the plans agree) helps but does not close the gap. On the second held-out set it takes the final `extract` from $4.68 to $3.73 on the small model and from $4.73 to $2.94 on the large one, still above guarded `tools` ([details](docs/DECISIONS.md#the-agreement-gate)).

## Findings

1. Tokens are a very small part of the cost: $0.0002 to $0.0016 a ticket. In the agent loop, 87% of input tokens are the fixed prefix (system prompt, runbook, tool schemas) and 94% had already been sent by an earlier request. At Claude Opus 5.5 list prices the same token volume would cost $0.0375 a ticket, about 2% of CPST, and prompt caching would halve it ([token anatomy](runs/nvidia/REPORT.md#token-anatomy-and-cost-levers)).
2. Rules written from failures did not generalise. Three rounds of fixes took the cascade to the floor on the tickets they came from, and it still made 4 unsafe writes in 96 runs on new ones.
3. The guard stops a write that breaks a coded rule and nothing else. On the main set it stopped the same forbidden refund in 3 of 3 trials. Had those gone through, that arm's CPST would be $3.30 instead of $1.70. It cannot see a guess: of the 33 runs with an unsafe write across all sets, 2 broke a coded rule and 31 were refunds the policy code allowed.
4. Both paths guess, in different places. The typed path guesses when a customer describes a record. The agent loop guesses when two records fit, and it closed a vague ticket without a person in 3 of 18 runs on the second held-out set.
5. The runtime verifier caught 3 of 4 bad closes and raised 24 false alarms on 276 good ones, all on tickets declined with nothing written. Nearly all of those came from inputs it had not been given. With them added, judging the 50 affected closes again gave 1 false alarm, in-sample ([runtime verifier](runs/nvidia/REPORT.md#runtime-verifier)).
6. Results are less consistent than the averages suggest. The share of tickets an arm gets strictly right in all three trials (pass^3) ranges from 56% to 100% across arms and sets.

## Limitations

### Technical limitations

- The sets are small and come from one source. The tickets, the runbook, the policy code, the extraction schema and the prompts were written together, so they share blind spots, and the expected outcomes have a single annotator. Both held-out sets are new wording on the same world.
- The costly events are rare, and a handful of tickets carries most of the avoidable cost on every set. The intervals are bootstrap intervals over 34 and 16 tickets, which are probably too narrow at this size.
- The hand-off, failure and unsafe-write prices are assumptions. They are flat, they don't scale with the amount involved, and the order of the arms depends on them.
- Tickets are single-turn. The agent cannot ask the customer a question, so an unclear request can only be guessed at or handed over.
- Only open-weight models were run. The frontier figures are a cost projection from measured token volumes.
- The first held-out set ran on the large model only, because the small model's free quota was exhausted at the time.

Further technical limitations, on the ticket mix and the scoring, are in the [method notes](docs/METHOD.md#limits-of-the-scoring).

### Not explored for lack of time

What would be done with more time, in order:

1. Narrow the typed path to requests that name a record by id or date, and send described records to the agent loop. This follows from the counts under [Which architecture to use](#which-architecture-to-use). It has not been built or run, and testing it needs a fourth ticket set.
2. Run the runtime verifier as a gate, called only when the agent is about to write. It was scored on stored runs only. Projected from its stored verdicts, the gate takes `tools` from $1.70 to $1.23 on the main set. The projection rests on four bad closes, of which it caught three.
3. Let the agent ask the customer. This needs a multi-turn version of the benchmark.
4. Put a frontier model in the agent loop. The config is ready ([configs/anthropic.yaml](configs/anthropic.yaml)) and needs a paid API. Nothing here shows that a stronger model removes the guessing.

The agreement gate was also measured on stored extractions only and not run live.

### Architectural limitations

- The extraction step never sees the records, so the typed path cannot resolve a customer's description of a record. All of its unsafe writes came from one such reading, "the latest" invoice.
- The typed path needs new code for every intent, and each of its abstention rules covers one phrasing. Rules written from failures did not carry over to new tickets.
- The agent loop reads the records but guesses when two of them fit the request equally well, and it sometimes closes a vague ticket without a person.
- The guard only sees coded rules. A refund of the wrong invoice that breaks none of them goes through.
- The cascade runs the typed path's plan before the agent loop is involved, so it inherits the typed path's misreadings. Its routing rule also depends on the extraction telling an unclear request from one the code does not cover.
- The runtime verifier can only judge what it is shown. Nearly all of its false alarms came from inputs it had not been given.

The measurements behind these are under [Results](#results) and [Findings](#findings).

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): diagrams, the arms that were run, what a run stores, glossary
- [docs/METHOD.md](docs/METHOD.md): tickets, verification, cost model, statistics, prior work
- [docs/DECISIONS.md](docs/DECISIONS.md): the trade-offs across model capability, inference cost, reliability, latency and engineering time, and what was chosen each time

## License

[MIT](LICENSE)
