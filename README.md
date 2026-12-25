# cpst-helpdesk-bench

A small benchmark of helpdesk agent architectures, scored on cost per successful task (CPST).

An agent reads a helpdesk ticket and acts through a mock back-office API. A verifier then decides, from the state of that system and its audit log, whether the customer's request was met. It never reads what the agent says it did. I compare three ways of running the agent on outcome, cost and type of failure.

```
CPST = total cost of all runs / runs that end correct
```

Cost is the measured tokens plus three assumed prices: $4 when a ticket is handed to a person, $12 when it ends wrong, and $50 for an unsafe write (a write the runbook forbids on that ticket, or a refund nobody asked for). A ticket handed to a person with nothing wrong written counts as ending correct, so sending every ticket to a person costs exactly $4.00. That is the number an agent has to beat.

In short:

- On the main set (34 tickets, `nvidia/nemotron-3.5-lightning-30b-a3b`) the cascade as I first designed it came to $1.90 and was not the cheapest arm. With three code fixes that came out of the runs it comes to $1.18, which is what a perfect agent costs on this ticket mix. The fixes were written on this set, so that figure is in-sample.
- On a harder held-out set (16 tickets, `nvidia/nemotron-3.5-super-vl-120b-a12b`) the first two fixes cut the cascade's unsafe writes from 10 to 4 in 48 runs. No agent arm beat sending everything to a person there, at the $50 I assume for an unsafe write.
- I would keep the cascade with the fixes. Next I would run the runtime verifier as a gate before writes, and let the agent ask the customer when a request is unclear.
- Tokens are 0.01% to 0.1% of CPST. Hand-offs and wrong writes are the rest.

The models are open-weight, on NVIDIA's free hosted endpoints. No frontier model was run.

Contents:

- [The three architectures](#the-three-architectures)
- [What is compared](#what-is-compared)
- [Results](#results)
- [What I would keep, and what I would change](#what-i-would-keep-and-what-i-would-change)
- [Findings](#findings)
- [Limits](#limits)
- [Run it](#run-it)

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (diagrams, the arms that were run, glossary), [docs/METHOD.md](docs/METHOD.md) (tickets, scoring, statistics, prior work) and [docs/DECISIONS.md](docs/DECISIONS.md) (the trade-offs I ran into across model capability, inference cost, reliability, latency and engineering time, and what I chose).

## The three architectures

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
| `cascade` | The whole diagram: code first, the agent loop as the fallback. This one is my addition. | about 1.6 |

Three terms the tables below depend on:

- "Guarded" means the API refuses a write that its policy code recognises as breaking the runbook. `tools` was run with the guard off and with it on. The other two always run with it on.
- The code "abstains" when it will not act. Either it has no handler for the request, or the request is unclear: it cannot tell what is asked or which record is meant.
- "As designed" is the code as I first wrote it, where the cascade sent both kinds of abstention to the agent loop (the dotted edge). "With the fixes" has the three changes listed [further down](#what-i-would-keep-and-what-i-would-change).

## What is compared

| approach | here |
|---|---|
| a frontier model with tool calling | `tools` on the larger model. It is the largest open-weight model the free tier served and is not a frontier model. A config for Claude Opus 5.5 is included and would cost about $1.60 per trial at the token volumes measured here. It was not run. |
| a smaller model with tool calling | `tools` on the small model, with and without the guard |
| extraction with deterministic execution and validation | `extract` |
| an alternative of my own | `cascade` |
| independent verification of the business outcome | For scoring: the verifier, from system state and the audit log ([method](docs/METHOD.md#verification)). Inside the workflow: the typed path re-reads the system after each write, and a runtime verifier that has no answer key judges the close. The runtime verifier was scored offline on 280 closes and did not run as a gate. |
| evaluation framework, cost attribution, failure analysis | the reports. Each term of the CPST formula is mapped in the [method notes](docs/METHOD.md#cost-and-cpst). |

## Results

### Main set

34 tickets, small model:

| | handed to a person | unsafe writes per 100 tickets | CPST (95% interval) |
|---|---|---|---|
| all human | 100% | 0 | $4.00 |
| `extract`, as designed (version 1) | 38% | 1.1 | $2.13 (1.11 to 3.99) |
| `cascade`, as designed | 28% | 1.4 | $1.90 (0.75 to 4.14) |
| `tools`, guarded | 30% | 0.5 | $1.45 (0.71 to 2.49) |
| `extract`, with the fixes (version 3) | 39% | 0 | $1.57 (1.06 to 2.12) |
| `cascade`, with the fixes (version 3 with the routing rule) | 29% | 0 | $1.18 (0.71 to 1.65) |
| perfect agent | 29% | 0 | $1.18 |

The perfect agent replays the expected outcome, so its CPST is the floor for this ticket mix. It still hands ten of the 34 tickets to a person, because the runbook requires it: four refunds over the approval limit, two identity checks, one fraud lock, one enterprise plan change and two unclear requests.

The CPST column is a pooled estimate. `extract` and `cascade` make the same extraction call, and the cascade's fallback is the same procedure as guarded `tools`. With three trials per ticket, an arm's own score depends on which rare bad samples it happened to draw. Scored on their own runs, the cascade came out at $1.19, `tools` at $1.70 and `extract` at $2.46, and the cascade led only because it didn't draw the one bad extraction that the `extract` arm drew twice. The pooled figures use every stored sample of each stage: 275 extractions and 118 agent-loop runs.

The intervals are wide and they overlap. On this set I can say the fixed cascade is at the floor. I can't say it beats guarded `tools` with any confidence. A second small model made the same kinds of mistake: pooled on GLM 5.3 Flash the cascade goes from $1.71 as designed to $1.20 with the fixes ([as run](runs/nvidia/REPORT-second-model.md)). With the larger model as the cascade's fallback, two trials as run came to $2.09 with one unsafe write ([report](runs/nvidia/REPORT-large-fallback.md)).

To reproduce: `uv run cpst-bench report` rebuilds [runs/nvidia/REPORT.md](runs/nvidia/REPORT.md) from the committed traces with no model call. This table is its [pooled estimate](runs/nvidia/REPORT.md#pooled-estimate).

### Held-out set

I then wrote 16 new tickets aimed at the failures above, committed them before any model saw them, and ran them on the larger model with the first two fixes frozen. This table is as run, because the set was a live test of fixes that were fixed beforehand.

| | unsafe writes | CPST |
|---|---|---|
| all human | 0 of 48 | $4.00 |
| `cascade`, as designed | 10 of 48 | $17.26 |
| `extract`, as designed | 3 of 48 | $7.17 |
| `cascade`, with the first two fixes | 4 of 48 | $6.91 |
| `tools`, guarded | 4 of 48 | $6.09 |
| perfect agent | 0 of 48 | $1.75 |

On the five ambiguous tickets the cascade as designed made an unsafe write in 8 of 15 runs, and with the two fixes in 1 of 15. Unsafe writes fell on three of those tickets and rose on none. As run, the two fixes lowered CPST by $10.35 (95% interval $1.35 to $23.64). So the fixes moved things in the direction they were written for, out of sample. Five tickets are too few to claim more: over all 48 runs it is 10 unsafe writes against 4, and a test that counts tickets does not reach significance.

Every agent arm still cost more than sending everything to a person. A third of this set is refund requests where two invoices could be meant, and each guess costs $50. That conclusion depends on the price: the fixed cascade beats all-human handling while an unsafe write costs under $18, and guarded `tools` while it costs under $27.

The run also showed a third defect, and what one of the fixes costs. "The latest 79 charge" took $79 from a $450 invoice. And a customer who did name their latest invoice was handed to a person, because version 2 abstains when another invoice has the same amount. With a third fix the pooled estimate for the cascade is $2.25 against a floor of $1.75, but I wrote that fix after seeing this set. The as-run figures also include three needless hand-offs per typed arm from a bug in my re-read step, fixed after the run. Without them the fixed cascade would be $6.64.

Pooled, the cascade with the first two fixes comes to $5.85 and guarded `tools` to $8.06, so the as-run table is the less flattering of the two.

To reproduce: `uv run cpst-bench report --config configs/heldout.yaml --out runs/heldout` rebuilds [runs/heldout/REPORT.md](runs/heldout/REPORT.md).

## What I would keep, and what I would change

I would keep the cascade with the fixes: the typed path first, an agent loop only for requests the code doesn't cover, and a person for anything unclear. On the main set it hands over as few tickets as a perfect agent, and most tickets go through code that can be read and tested.

What I got wrong at first was where unclear requests go. I sent everything the typed path abstained on to the agent loop. On the held-out set the extraction step abstained correctly on 42 of 45 ambiguous samples, and the agent loop it handed them to then guessed in half of its runs. So the two kinds of abstention now go to different places: uncovered requests to the agent loop, unclear ones to a person.

The three fixes, each measured by replaying stored model outputs through the new code with no model call ([replay section of the report](runs/nvidia/REPORT.md#fixes-measured-by-replay)):

1. Version 2 of the typed path abstains when the extraction has a field the code would ignore, or asks for "the latest" invoice when another has the same amount. I wrote it after the main run, froze it, and tested it on the held-out set.
2. The routing rule for the cascade sends an unclear request to a person. Written and tested at the same time as version 2.
3. Version 3 abstains when "the latest" invoice is requested with an amount that is not that invoice's amount. I wrote it after the held-out run, so it is in-sample on both sets.

What I would do next, in order:

1. The runtime verifier as a gate, called only when the agent is about to write. All its false alarms were on tickets where nothing was written. Projected from its stored verdicts, gating only writes takes `tools` from $1.70 to $1.23 on the main set. That projection rests on four bad closes, of which it caught three, and a judgement took a median of 17 seconds.
2. Let the agent ask the customer. The benchmark is single-turn, so an unclear request can only be guessed at or handed over. A clarifying question is what a person would do with most of the ambiguous tickets, and it is not measured here.
3. A frontier model on the fallback, once there is a budget.

I had an agreement gate at the top of this list: extract the ticket three times and act only if the plans agree. Measured on one arm's own three trials it looked excellent. Averaged over every choice of three stored extractions it takes `extract` from $2.13 to $1.64 on the main set and from $7.15 to $4.34 on the held-out set, which is still above all-human handling. Agreement can't catch a request the model misreads the same way every time. I would use it as a cheap complement to the rules ([how I got this wrong](docs/DECISIONS.md#the-agreement-gate-was-a-second-lucky-draw)).

Which architecture I would pick depends on the conditions:

| if | I would use | because |
|---|---|---|
| there is no time to write code per intent, and a wrong write is cheap to reverse | `tools`, guarded | no per-intent code, and the guard does stop rule violations. It costs about 0.5 unsafe writes per 100 tickets more than the fixed cascade. |
| a wrong write is expensive and most volume falls on a few stable intents | `cascade` with the fixes | at the floor on the main set (in-sample), and the only arm with an agent loop that unclear requests never reach |
| every action has to be explained by code a reviewer can read | `extract` with the fixes | the model never touches the API. The price is the highest hand-off rate. |
| ambiguous requests are common and a wrong write is expensive | people, until a gate is in place | on the held-out set no agent arm as run beat all-human handling |

These choices move with the assumed prices. Pooled on the main set, at a $1 hand-off `extract` with the fixes ($0.39) beats guarded `tools` ($0.55), and at a $10 hand-off the cascade as designed ($3.61) beats `extract` with the fixes ($3.93). The [pooled tables](runs/nvidia/REPORT.md#pooled-estimate) give each variant at other prices.

I have no evidence that a stronger model removes the guessing. The larger model made no unsafe write on the main set, which has one ticket where two invoices could be meant, and it guessed in 4 of 15 runs on the held-out ambiguous tickets. A frontier model might do better, which is why it is step 3 above and why I wouldn't lean on it before measuring.

## Findings

1. Tokens are a very small part of the cost: $0.0002 to $0.0016 a ticket. In the agent loop, 87% of input tokens are the fixed prefix (system prompt, runbook, tool schemas) and 94% had already been sent by an earlier request. At Claude Opus 5.5 list prices the same token volume would cost $0.0375 a ticket, about 2% of CPST, and prompt caching would halve it ([token anatomy](runs/nvidia/REPORT.md#token-anatomy-and-cost-levers)).
2. The guard stops what it can see. On the main set it stopped the same forbidden refund in 3 of 3 trials. Had those gone through, that arm's CPST would be $3.30, not $1.70. It can't see a guess, because picking one of two invoices breaks no coded rule.
3. Guessing on an unclear request was the main failure in every architecture and every model I ran, and the cascade's two stages differ on it. Extraction mostly abstains. Given an ambiguous held-out ticket, the agent loop guessed in 4 of 15 runs as a `tools` arm and in 7 of 14 as the cascade's fallback. The main set has only one such ticket, so the failure looked rare until the held-out set.
4. The runtime verifier caught 3 of 4 bad closes and raised 24 false alarms on 276 good ones, all on tickets declined with nothing written. Nearly all of those came from inputs I hadn't given it. With them added, judging the 50 affected closes again gave 1 false alarm, in-sample. Three of four caught is a rate anywhere between 30% and 95%. Used as an audit after the write it made every arm more expensive, because the writes it caught had already happened ([runtime verifier](runs/nvidia/REPORT.md#runtime-verifier), [what the inputs were](docs/DECISIONS.md#verifying-without-the-answer-key)).
5. Results are less consistent than the averages suggest. The share of tickets an arm gets strictly right in all three trials (pass^3) is 91% to 100% on the main set and 56% to 88% on the held-out set ([consistency](runs/heldout/REPORT.md#consistency-across-trials)).
6. Most unsafe writes moved the right amount of money to the wrong place. Of the 28 unsafe runs across both sets, 2 broke a coded rule. The other 26 were refunds the policy code allowed: the amount the customer asked for, sent to one of two possible invoices, booked against the wrong one, or paid twice.

## Limits

- The sets are small and come from one source. The tickets, the runbook, the policy code, the extraction schema and the prompts were written together, so they share blind spots. The held-out set is new wording on the same world, written knowing what the fixes did.
- The costly events are rare. On the main set one ticket carries most of the avoidable cost, the intervals are wide, and the as-run ranking is not stable from trial to trial.
- The held-out set ran on the larger model, because the small model's free quota was exhausted. It tests the direction of the fixes and says little about the main-set numbers. I switched the model in the config after committing the tickets and before any large-model run on them. The history shows the tickets were committed first. It can't show when the config changed, because that change is in the same commit as the results.
- The third fix is in-sample on both sets. The agreement gate was measured on stored extractions and not run live. The figures for the runtime verifier as a gate are projections from verdicts it gave after the fact.
- The intervals are bootstrap intervals over 34 and 16 tickets, which are probably too narrow at this size. Read them as a lower bound on the uncertainty.
- No frontier model was run. The frontier figures are a cost projection from measured token volumes.
- The hand-off, failure and unsafe-write prices are assumptions. They are flat and don't scale with the amount involved, and the person is assumed to be right. The order of the arms depends on them. The cascade as designed beats guarded `tools` only if an unsafe write costs less than $1.80.

More limits, on the ticket mix and the scoring, are in the [method notes](docs/METHOD.md#limits-of-the-scoring).

## Run it

Needs Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest             # no model calls
uv run cpst-bench tasks   # list the tickets
uv run cpst-bench report  # rebuild the main reports from the committed traces, no key needed
uv run cpst-bench report --config configs/heldout.yaml --out runs/heldout
```

The two `report` commands reproduce the committed reports exactly, so `git diff` stays empty.

To call models:

```bash
cp .env.example .env      # add a free key from build.nvidia.com
uv run cpst-bench run --limit 4 --trials 1 --out runs/smoke   # four tickets, checks the live path
uv run cpst-bench run --out runs/local     # a fresh full run, resumable
uv run cpst-bench judge --out runs/local   # runtime verifier over the stored runs
uv run cpst-bench freeze --out runs/local  # rewrite tests/fixtures/recorded_failures.jsonl from its failed runs
```

Without `--out`, commands use `runs/nvidia`, so `run` would resume my committed run and append to its traces. The config defaults to [configs/nvidia.yaml](configs/nvidia.yaml). Any OpenAI-compatible endpoint works by adding a provider entry there.

## License

[MIT](LICENSE)
