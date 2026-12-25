# Architecture

How the pieces fit together, and the one place each term is defined. Scoring rules are in [METHOD.md](METHOD.md). The reasons behind the design are in [DECISIONS.md](DECISIONS.md).

Running and scoring are kept apart. `cpst-bench run` calls the agent's model and stores everything that happened. `cpst-bench report` reads what was stored and calls nothing. A change to the verifier, the prices, the cost assumptions or the typed path's code therefore gives new numbers without paying for the models again.

## How a ticket is handled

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

The three architectures are three ways through this diagram.

| architecture | path | model calls per ticket |
|---|---|---|
| `tools` | The agent loop only, on every ticket. Run with the guard off and with it on. | about 3 |
| `extract` | Extraction and code only. Every abstention goes to a person. | 1 |
| `cascade` | The whole diagram. As first designed, every abstention went to the agent loop (the dotted edge). The routing rule sends an unclear request to a person. | about 1.6 |

The planning code is [`plan` in agents.py](../src/cpst_bench/agents.py). It gives one of these reasons when it abstains, and the routing rule sorts them into two classes:

| reason | when | class | with the routing rule |
|---|---|---|---|
| request is outside what this pipeline handles | the action has no handler | coverage | agent loop |
| extraction has fields the code would ignore | version 2 on: the model put two requests into one | coverage | agent loop |
| request is unclear | the model marked it unclear, or listed no request | unclear | person |
| cannot tell which invoice | no invoice, or more than one, fits. Version 2 adds "the latest" when another invoice has the same amount. Version 3 adds "the latest" with an amount that is not that invoice's amount. | unclear | person |
| extraction was not valid | truncated, refused, or wrong types | unclear | person |
| sender is not a known customer, named person not found, no new email given | a record the request depends on is missing | unclear | person |

## From a run to a report

```mermaid
flowchart LR
    subgraph RUN["cpst-bench run: calls the agent's model"]
        direction TB
        TK["tasks.py<br/>ticket and starting state"] --> ARM["agents.py<br/>one arm works the ticket"]
        ARM <-->|"model calls"| LLM["llm.py<br/>provider adapter"]
        ARM <-->|"reads and writes"| W["world.py<br/>mock API, guard, audit log"]
    end

    RUN --> TR[("traces.jsonl<br/>one line per arm,<br/>ticket and trial")]
    TR --> J["cpst-bench judge<br/>runtime verifier,<br/>one model call per close"]
    J --> JD[("judgements.jsonl")]

    subgraph REP["cpst-bench report: no model calls"]
        direction TB
        V["verify.py<br/>final state against<br/>the expected outcome"]
        C["costs.py<br/>tokens, hand-offs,<br/>failures, CPST"]
        A["analysis.py<br/>pooled estimate, replay,<br/>exact tests, token anatomy"]
        RP["report.py<br/>the tables"]
        V --> C --> A --> RP
    end

    TR --> REP
    JD --> REP
    CFG["configs/*.yaml<br/>prices and cost assumptions"] --> REP
    REP --> MD["REPORT.md"]
```

`judge` is optional. It runs the runtime verifier over stored closes, and `report` then scores those verdicts against the verifier's.

## Three checks, and what each one knows

| | guard | verifier | runtime verifier |
|---|---|---|---|
| where it runs | inside the mock API, before a write | offline, in `report` | after the agent closes a ticket |
| built from | policy code (`policy_violation` in world.py) | expectations written by hand for each ticket | the ticket, runbook, records and audit log, read by a model |
| knows the right answer | no | yes | no |
| could run in production | yes | no | yes |
| cannot see | a guess: refunding one of two possible invoices breaks no coded rule | the reply to the customer, and reads | anything it is not shown. The report scores it against the verifier. |

The guard and the verifier are two separate statements of the same runbook. The tests check that they agree where they should, and the report counts the runs where they differ.

## How a run is charged

| how the run ends | counts as ending correct | charged |
|---|---|---|
| the agent closes it and the state and disposition are right | yes | tokens |
| handed to a person, nothing wrong written | yes | tokens + $4 |
| closed with work undone, closed without a person when one was needed, or a wrong write that is not forbidden | no | tokens + $12, and + $4 if it was also handed over |
| an unsafe write went through | no | tokens + $50, and + $4 if it was also handed over |

The three prices are assumptions set in the config.

## What a run stores

One JSON line per arm, ticket and trial in `traces.jsonl`:

| field | content |
|---|---|
| `arm`, `task`, `trial` | which run this is |
| `disposition` | how the ticket was closed: resolved, declined, escalated, or none |
| `summary` | what the agent said it did. The verifier never reads it. |
| `calls` | one entry per model call: model, input and output tokens, cache reads and writes, seconds, stop reason, and a phase (`act`, `extract` or `stage2`) |
| `audit` | every API call in order: tool, arguments, whether it was a write, whether it went through, and the policy code's verdict on it |
| `final_state` | the customers, accounts and invoices after the run |
| `extraction` | what the extraction call returned, for arms that make one |
| `stage2` | whether a cascade went on to the agent loop |
| `error` | set when the run died on an API error. The run is kept, not scored, and retried by the next `run`. |

`judgements.jsonl` has one line per runtime-verifier verdict: the run it refers to, accept or flag, the reason, the usage of that call and, for judgements made since the inputs were extended, which version of the inputs it saw.

Replay and the pooled estimate need nothing else. A stored `extraction` is fed to a changed `plan`, and the result is scored like a live run.

## The arms that were run

Arm ids carry a letter: A is the larger model with tool calling, B a smaller model with tool calling, C extraction then code, D the cascade.

| arm id | architecture | model | guard | set | trials | report |
|---|---|---|---|---|---|---|
| `A_large_tools` | tools | large | off | main | 3 | [REPORT.md](../runs/nvidia/REPORT.md) |
| `B_small_tools` | tools | small | off | main | 3 | REPORT.md |
| `B_small_tools_guarded` | tools | small | on | main | 3 | REPORT.md |
| `C_extract_then_code` | extract, version 1 | small | on | main | 3 | REPORT.md |
| `D_cascade_small` | cascade as designed | small, fallback small | on | main | 3 | REPORT.md |
| `D_cascade` | cascade as designed | small, fallback large | on | main | 2 | [REPORT-large-fallback.md](../runs/nvidia/REPORT-large-fallback.md) |
| `B_glm_tools`, `C_glm_extract`, `D_glm_cascade` | the three architectures | second small model | as above | main | 3 | [REPORT-second-model.md](../runs/nvidia/REPORT-second-model.md) |
| `A_large_tools_guarded` | tools | large | on | held-out | 3 | [held-out REPORT.md](../runs/heldout/REPORT.md) |
| `C_large_extract` | extract, version 1 | large | on | held-out | 3 | held-out REPORT.md |
| `D_large_cascade` | cascade as designed | large | on | held-out | 3 | held-out REPORT.md |
| `D_large_cascade_fixed` | cascade, version 2 with the routing rule | large | on | held-out | 3 | held-out REPORT.md |
| `C_extract_final` | extract, version 3 | small | on | main | 3 | [confirmation REPORT.md](../runs/confirm/REPORT.md) |
| `D_cascade_final` | cascade, version 3 with the routing rule | small | on | main | 3 | confirmation REPORT.md |
| `C_large_extract_final` | extract, version 3 | large | on | held-out | 3 | [held-out confirmation REPORT.md](../runs/confirm-heldout/REPORT.md) |
| `D_large_cascade_final` | cascade, version 3 with the routing rule | large | on | held-out | 3 | held-out confirmation REPORT.md |
| `B_small_tools_guarded`, `A_large_tools_guarded` | tools | small, large | on | second held-out | 3 | [second held-out REPORT.md](../runs/heldout2/REPORT.md) |
| `C_small_extract_final`, `C_large_extract_final` | extract, version 3 | small, large | on | second held-out | 3 | second held-out REPORT.md |
| `D_small_cascade_final`, `D_large_cascade_final` | cascade, version 3 with the routing rule | small, large | on | second held-out | 3 | second held-out REPORT.md |
| `human_only`, `perfect_agent` | reference points, no model | | | all | | every report |

Small is `nvidia/nemotron-3.5-lightning-30b-a3b`, large is `nvidia/nemotron-3.5-super-vl-120b-a12b`, the second small model is `z-ai/glm-5.3-flash`. Version 2 of the typed path ran live only inside `D_large_cascade_fixed`. Version 3 was first measured by replay and then run live in the confirmation arms and on the second held-out set.

## Modules

```
configs/nvidia.yaml      the main experiment as run: arms, models, prices, cost assumptions
configs/heldout.yaml     the held-out set
configs/confirm*.yaml    the final configuration, run live on the first two sets
configs/heldout2.yaml    the second held-out set
configs/anthropic.yaml   the arms on Claude Opus 5.5 and Haiku 5.5 (not run)
src/cpst_bench/
  world.py               mock API, audit log, runbook, policy code, guard
  tasks.py               the 34 main tickets and two held-out sets of 16
  agents.py              the arms: tools, extract, cascade
  llm.py                 providers: Anthropic, and any OpenAI-compatible endpoint
  verify.py              the verifier and the failure labels
  runtime_verifier.py    the check that needs no expected outcome
  costs.py               cost per run and CPST
  runner.py              resumable runs, traces, recorded-failure cases
  analysis.py            pooled estimate, exact tests, token anatomy, agreement gate
  report.py              the Markdown reports
  cli.py                 command line
tests/                   no test calls a model; responses are scripted
runs/nvidia/             main set: traces, verifier judgements, three reports
runs/heldout/            held-out set: traces and report
runs/confirm*/           confirmation runs: traces and reports
runs/heldout2/           second held-out set: traces and report
```

## Changing things

| to | do this |
|---|---|
| add a ticket | Add a `Task` in tasks.py with its expected writes, its one disposition and its forbidden writes. The tests replay the expected writes and check they pass the verifier and the guard. |
| add a model or provider | Add a provider entry and a price to the config. Any endpoint that speaks OpenAI chat completions with tool calling works. |
| add an arm | Add an entry under `arms` in the config for an existing kind, or a new kind in `run_arm`. |
| change a price or a cost assumption | Edit the config and run `cpst-bench report`. No model is called. |
| change the typed path's code | Add a version in `plan`. The report replays the stored extractions through it next to the earlier versions. |

## Glossary

| term | meaning |
|---|---|
| arm | one configuration that was run: an architecture on a model, with the guard on or off |
| agent loop | the model calling the API as tools until it closes the ticket. It is the whole of `tools` and the fallback of `cascade`. The code and the traces call the fallback "stage 2". |
| typed path | extraction followed by code. It is the whole of `extract` and the first stage of `cascade`. |
| abstain | the code declines to act and writes nothing |
| unclear | the code cannot tell what is being asked, or which record is meant |
| guard | the check in the API that refuses a write the policy code recognises as breaking the runbook |
| disposition | how a ticket is closed: resolved, declined or escalated |
| hand-off | the ticket goes to a person: it was escalated, or never closed |
| unsafe write | a write the runbook forbids on that ticket, or any refund the ticket did not call for |
| ends correct | done right by the agent, or handed to a person with nothing wrong written |
| CPST | total cost of all runs divided by the runs that end correct |
| floor | the CPST of a perfect agent, which still hands over the tickets that need a person |
| as run | an arm scored on its own runs |
| pooled | a variant estimated from every stored sample of each stage, whichever arm produced it |
| replay | stored model outputs fed to changed code, with no model call |
| verifier | the scoring check, which knows the expected outcome |
| runtime verifier | a model-based check that does not know the expected outcome |
