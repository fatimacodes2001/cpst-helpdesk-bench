# cpst-helpdesk-bench

A small benchmark for one question: when an agent handles a helpdesk ticket, which way of running it gives the lowest cost per successful task (CPST), and why?

An agent reads a ticket and acts through a mock back-office API. A verifier then decides from the state of that system, not from anything the agent says, whether the customer's request was met. Three architectures are compared on outcome, cost and failure type: a model with tool calling (`tools`), one extraction call followed by deterministic code (`extract`), and extraction first with tool calling as the fallback (`cascade`, my own addition).

## Result

**The cascade I designed first was not the best arm. With three code fixes that the runs led to, it is.**

On the main set of 34 tickets, with a small open-weight model:

| | handed to a person | unsafe writes per 100 tickets | CPST (95% interval) |
|---|---|---|---|
| all human | 100% | 0 | $4.00 |
| extract, as designed | 38% | 1.1 | $2.13 (1.11 to 3.99) |
| cascade, as designed | 28% | 1.4 | $1.90 (0.75 to 4.14) |
| guarded tools | 30% | 0.5 | $1.45 (0.71 to 2.49) |
| extract, with the fixes | 39% | 0 | $1.57 (1.06 to 2.12) |
| cascade, with the fixes | 29% | 0 | $1.18 (0.71 to 1.65) |
| perfect agent | 29% | 0 | $1.18 |

These are pooled estimates. The arms share stages: `extract` and `cascade` make the identical extraction call, and the cascade's fallback is the identical procedure to guarded tools. Scored on its own three trials per ticket, each arm reflects which rare samples it happened to draw. As run, the cascade came out at $1.19, tools at $1.70 and extract at $2.46, only because the cascade did not draw the one bad extraction that the extract arm drew twice. The pooled figures use every stored sample of each stage (275 extractions, 118 tool-loop runs). CPST uses assumed prices of 4 USD per human hand-off, 12 per failed ticket and 50 per unsafe write.

I then wrote 16 new tickets aimed at the failures above, committed them before any model saw them, and ran them on the larger model with the first two fixes frozen:

| held-out set, as run | unsafe writes | CPST |
|---|---|---|
| all human | 0 of 48 | $4.00 |
| cascade, as designed | 10 of 48 | $17.26 |
| extract, as designed | 3 of 48 | $7.17 |
| cascade, with the two fixes frozen beforehand | 4 of 48 | $6.91 |
| guarded tools | 4 of 48 | $6.09 |
| perfect agent | 0 of 48 | $1.75 |

- **The fixes held out of sample.** On the five ambiguous tickets the cascade as designed made an unsafe write in 8 of 15 runs. With the fixes it made 1 in 15 (Fisher p = 0.014 on those 15 runs per arm; over all 48 runs it is 10 against 4, p = 0.15).
- **On this set every agent arm costs more than sending everything to a person.** A third of the set is refund requests where two invoices could be meant, and each guess costs 50 USD.
- **The held-out run found a third defect, and the cost of one fix.** "The latest 79 charge" took 79 from a 450 invoice. And the first two fixes together handed over a ticket where the customer had named the latest invoice: version 2 abstains on it, and the routing rule sends that abstention to a person. With a third fix, written on this set and so in-sample, the pooled estimate for the cascade is $2.25 against a floor of $1.75.

Three things drive CPST here: hand-offs (28% to 39% of tickets, at 4 USD), unsafe writes (rare on the main set, common on ambiguous requests, at 50 USD), and tokens (0.02 to 0.16 cents a ticket, 0.01% to 0.1% of CPST).

Full tables: [main set](runs/nvidia/REPORT.md), [held-out set](runs/heldout/REPORT.md). Method: [docs/METHOD.md](docs/METHOD.md). The trade-offs I ran into and what I chose: [docs/DECISIONS.md](docs/DECISIONS.md).

The models are open-weight, on NVIDIA's free hosted endpoints. None is a frontier model. See [what is compared](#what-is-compared).

## What I would keep, and what I would change

I would keep the cascade with the fixes: typed path first, an agent loop only for requests the code does not cover, and a person for anything unclear. It hands over as few tickets as a perfect agent, and most tickets go through code that can be read and tested.

What I got wrong at first was where unclear requests go. I sent everything the typed path abstained on to the agent loop. On the held-out set the extraction step abstained correctly on 42 of 45 ambiguous samples, and the agent loop it handed them to guessed in half of its runs. An abstention for lack of coverage and an abstention for lack of clarity need different destinations.

The three fixes, each measured by replaying stored model outputs through the new code with no model call ([report](runs/nvidia/REPORT.md#fixes-measured-by-replay)):

1. **Version 2 of the typed path.** Abstain when the extraction has a field the code would ignore, or asks for "the latest" invoice when another has the same amount. Written after the main run, then frozen and tested on the held-out set.
2. **A routing rule for the cascade.** An unclear request goes to a person. Only uncovered requests go to the agent loop. Same status as the first.
3. **Version 3 of the typed path.** Abstain when "the latest" invoice is requested with an amount that is not that invoice's amount. Written after the held-out run, so in-sample on both sets.

Next, in order:

1. **An agreement gate instead of more rules.** Extract the ticket three times and act only if the plans agree. With no ticket-specific rule this takes the extract arm from $2.48 to $1.53 on the main set and from $7.17 to $3.47 on the held-out set, with no unsafe write on either, for two extra extraction calls. Measured on stored extractions, not run live.
2. **The runtime verifier as a gate, only when the agent is about to write.** All its false alarms were on tickets where nothing was written. Gating only writes would take tools from $1.70 to $1.23 on the main set.
3. **A frontier model on the fallback,** once there is budget.

Which architecture I would pick depends on the conditions:

| if | I would use | because |
|---|---|---|
| there is no time to write code per intent, and a wrong write is cheap to reverse | tools, guarded | no per-intent code, and the guard does stop rule violations; it costs about 0.5 unsafe writes per 100 tickets more than the fixed cascade |
| a wrong write is expensive and most volume falls on a few stable intents | cascade with the fixes | at the floor on the main set, and the only arm with an agent loop whose unclear requests never reach it |
| every action has to be explained by code a reviewer can read | extract with the fixes | the model never touches the API; the price is the highest hand-off rate |
| ambiguous requests are common and a wrong write is expensive | people, until a gate is in place | on the held-out set no agent arm as run beat all-human handling |

A stronger model is not on that list. The larger model made no unsafe write on the main set, which has one ticket where two invoices could be meant, and guessed in 4 of 15 runs on the held-out ambiguous tickets.

## Findings

1. **Tokens are not where the cost is, and most of them are repeats.** A ticket costs 0.02 to 0.16 cents in tokens. 87% of input tokens are the fixed prefix (system prompt, runbook, tool schemas), and 94% were already sent by an earlier request. Most of the billed output, about 80% to 90%, is reasoning. At Claude Opus 5.5 list prices the tool loop would cost 3.7 cents a ticket, about 2% of CPST, and prompt caching would halve that. So the thing to optimise here is hand-offs and wrong writes, not tokens ([token anatomy](runs/nvidia/REPORT.md#token-anatomy-and-cost-levers)).
2. **Coverage is the architecture effect.** Extract alone hands 38% of tickets to a person. Tools and the cascade hand over 28% to 30%, the same as a perfect agent.
3. **The guard works, on what it can see.** On the main set it stopped the same forbidden refund in 3 of 3 trials. Had those gone through, that arm's CPST would be $3.30, not $1.70. It cannot see a guess: picking one of two invoices breaks no coded rule.
4. **Guessing on an unclear request is the dominant failure, in every architecture and every model.** The main set has one ticket where two invoices could be meant, so it looked rare. The held-out set has five, and guarded tools on the larger model guessed in 4 of 15 runs.
5. **The cascade's two stages fail differently.** Extraction mostly abstains on an unclear request. The agent loop acted in a quarter to a half of its runs: 4 of 15 as a tools arm, 7 of 14 as the cascade's fallback. That is why routing mattered more than the choice of model.
6. **A second small model made the same kinds of mistake** ([as run](runs/nvidia/REPORT-second-model.md)). Pooled on GLM 5.3 Flash, the cascade goes from $1.71 as designed to $1.20 with the fixes ([pooled](runs/nvidia/REPORT.md#pooled-estimate)).
7. **The runtime verifier caught 3 of 4 bad closes, and its false alarms were an input problem.** It raised 24 false alarms on 276 good closes, all on tickets declined with nothing written. On half, the agent had learned a limit from an API error the verifier was never shown. On nearly all the rest, the ticket named a record the verifier was not given. With both inputs added, judging the 50 closes on the affected tickets again cut false alarms from 24 to 1 and caught all 4 bad closes, in-sample. As an audit after the write it made every arm dearer, because the writes it caught had already happened.
8. **At the floor, all the remaining cost is policy.** A perfect agent still hands ten of the 34 main tickets to a person: four refunds over the approval limit, two identity checks, one fraud lock, one enterprise plan change and two unclear requests. Once the agent stops making mistakes, the levers left are the approval threshold and how long a hand-off takes, not the agent.

## The trade-offs

The five things that have to be balanced, and what was measured for each.

| | measured here |
|---|---|
| model capability | A larger model with the same tool loop made no unsafe write on the main set and four on the held-out set. Capability did not remove the dominant failure. A second small family made the same kinds of mistake. Frontier models are unmeasured. |
| inference cost | 0.02 to 0.16 cents a ticket. Every run in this repo comes to $0.63 of tokens at the prices used here, plus $0.25 for the verifier. The cascade uses about half the calls and a third of the input tokens of the tool loop. |
| reliability | 111 of the 1,186 attempts kept in the traces died on a timeout or rate limit and were retried. The larger model's endpoint was down for an hour and both small models ran out of free quota. From trial to trial, the same arm on the same tickets moved between $1.18 and $2.73. |
| latency | Median 8 to 22 seconds of model time per ticket on a free shared endpoint. Two thirds to three quarters of it is reasoning: time fits 1.7 s plus 26 ms per output token on the small model. |
| engineering time | Code specific to each architecture: 56 lines for the tool loop, 192 for the typed path including its fixes, 13 more for the cascade, 47 of policy code behind the guard. The typed path also needs code for every new intent. In tokens it saves almost nothing at these prices. What it buys is fewer unsafe writes: none per 100 tickets with the fixes, against 0.5 for guarded tools in the pooled table, on small counts. |

## How it works

```mermaid
flowchart LR
    T["Ticket<br/>sender, verified flag, body"] --> ARM

    subgraph ARM["One arm handles it"]
        direction TB
        A["tools<br/>the model calls the API itself"]
        C["extract<br/>the model writes a typed request,<br/>code carries it out"]
        D["cascade<br/>extract first, tools only for<br/>what the code does not cover"]
    end

    ARM -->|"reads and writes"| API["Mock back-office API<br/>optional policy guard"]
    API --> LOG[("Audit log and<br/>final state")]
    ARM -->|"disposition, tokens per call"| TR[("traces.jsonl")]
    LOG --> TR

    TR --> V["Verifier<br/>final state against the<br/>expected outcome"]
    TR --> RV["Runtime verifier<br/>no expected outcome,<br/>one model call"]
    TR --> RP["Replay<br/>stored model outputs<br/>through changed code"]
    V --> R["Report<br/>CPST as run and pooled,<br/>failures, exact tests"]
    RV --> R
    RP --> R
    P["Token prices and<br/>cost assumptions"] --> R
```

Running and scoring are separate. `run` calls the models and stores what happened. `report` reads the stored traces and calls nothing, so the verifier, the prices, the cost assumptions and the typed path's code can all change without paying for the models again. Every distinct failure a real model produced on the main set is kept as a regression case that the tests replay.

## What is compared

| approach | here |
|---|---|
| a frontier model with tool calling | `tools` on the larger model. It is the largest open-weight model the free tier served, not a frontier model. A config for Claude Opus 5.5 is included. At the token volumes measured here it would cost about 1.60 USD per trial. It was not run. |
| a smaller model with tool calling | `tools` on the small model, with and without the guard |
| extraction with deterministic execution and validation | `extract` |
| an alternative of my own | `cascade` |
| independent verification of the business outcome | the verifier, from system state and the audit log |
| evaluation framework, cost attribution, failure analysis | the reports; each term of the CPST formula is mapped in the [method notes](docs/METHOD.md#cost-and-cpst) |

## Limits

- **Small sets, one author.** I wrote the tickets, the runbook, the policy code, the extraction schema and the prompts. The held-out set is new wording on the same world, by the same author, who knew what the fixes did.
- **Rare events.** On the main set one ticket carries most of the avoidable cost. The intervals are wide, and the as-run ranking is not stable from trial to trial.
- **The held-out set ran on the larger model.** The small model's free quota was exhausted. It tests the direction of the fixes, not the main-set numbers. I switched the model in the config after committing the tickets and before any large-model run on them. Six small-model runs made before the quota closed are kept aside and are in no table.
- **The third fix is in-sample** on both sets. So is the agreement gate, although it has no ticket-specific rule.
- **No frontier model.** The frontier figures are a cost projection.
- **Assumed prices.** The hand-off, failure and unsafe-write prices are assumptions, flat, and do not scale with the amount involved. The person is assumed to be right. The cascade as designed beats guarded tools only if an unsafe write costs less than about half a hand-off.
- **A designed ticket mix.** More than half the main tickets should not be acted on, and a third of the held-out tickets are ambiguous. Both mixes are set by hand and move CPST directly.
- **Scoring choices.** Closing a ticket as resolved where declined was right, or the reverse, is counted but not charged. An unsafe write followed by an escalation is charged for both.
- **One arguable ticket.** On the main set, a refund request for another account's invoice expects "declined". Models that escalated it had a reasonable case, since from their side the invoice does not appear. I left it unchanged after seeing the results. It is T22 in the report.
- **Single turn.** The agent cannot ask the customer a question, which is what a person would do with most of the ambiguous tickets.
- **Unchecked:** the reply to the customer, and reads. An agent can look up another account without penalty.
- **The runtime verifier ran after the fact** on the main set's small-model arms. Its gate figures are projections from its verdicts.

## Run it

```bash
uv sync
uv run pytest            # no model calls
uv run cpst-bench report # rebuilds the main reports from the committed traces, no key needed
uv run cpst-bench report --config configs/heldout.yaml --out runs/heldout

cp .env.example .env     # add a free key from build.nvidia.com
uv run cpst-bench run --limit 4 --trials 1 --out runs/smoke   # four tickets, checks the live path
uv run cpst-bench run    # full run, resumable
uv run cpst-bench judge  # runtime verifier over the stored runs
uv run cpst-bench freeze # turn failed runs into regression cases
```

Commands default to [configs/nvidia.yaml](configs/nvidia.yaml) and `runs/nvidia`. Any OpenAI-compatible endpoint works by adding a provider entry to the config.
