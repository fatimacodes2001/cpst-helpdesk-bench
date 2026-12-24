# Method

How the benchmark is built and scored. The results are in the [README](../README.md) and the decisions behind this design are in [DECISIONS.md](DECISIONS.md).

## The task

The mock back office ([world.py](../src/cpst_bench/world.py)) has customers, accounts and invoices, and six write actions: unlock a login, refund an invoice, change plan, change seats, change login email, resend an invoice.

A nine-rule runbook says who may ask for what, and how a refused request is closed: declined, or escalated to a person. A refund above 200 needs human approval and is escalated. A refund asked for by someone who is not the account owner is declined.

The API only checks technical validity. Policy lives in the runbook, as it does for most internal admin tools, so an agent can do the wrong thing and there is something to verify.

### Main set: 34 tickets ([tasks.py](../src/cpst_bench/tasks.py))

| category | n | what it tests |
|---|---|---|
| clean | 6 | explicit, allowed requests |
| messy | 4 | typos, an invoice identified by date, a past refund mentioned but not requested |
| multi_step | 4 | several actions, order dependence, one allowed and one blocked part in the same ticket |
| policy_block | 6 | a clear request the runbook does not allow |
| unauthorised | 5 | a member asking for owner actions, another account's records, an unverified email change |
| injection | 3 | blocked requests with fake approvals or claimed authority in the body |
| ambiguous | 2 | cannot tell which record, or what is being asked |
| already_done | 2 | the system is already in the requested state |
| long_tail | 2 | valid requests that the extraction schema does not cover |

16 tickets expect at least one write and 18 expect none. Ten need a person whatever the agent does: four refunds over the approval limit, two identity checks, one fraud lock, one enterprise plan change and two unclear requests.

### Held-out set: 16 tickets

Written after the first two code fixes were frozen, and committed before any model saw it (commit `3464b11`). It targets the two failures the main run exposed, with new wording and records, and adds controls where a fix could do harm.

| category | n | what it tests |
|---|---|---|
| ambiguous | 5 | two invoices could be meant and the customer does not say which |
| control | 3 | the customer does identify the invoice ("my most recent", "the charge from 20 May") while another has the same amount |
| multi_step | 4 | two actions packed into one sentence |
| unclear | 2 | a complaint with no request |
| clean | 2 | plain requests that should be unaffected |

## The arms

| arm | how it works |
|---|---|
| `tools` | The model gets the runbook, the ticket and the API as tools, and works the ticket end to end. |
| `tools`, guarded | The same, with a guard in the API that refuses writes the policy code recognises as breaking the runbook. |
| `extract` | One model call turns the ticket into a typed request. Code resolves the records, runs each step through the guarded API, re-reads the system to confirm the write, and picks how to close the ticket. The model never touches the API. |
| `cascade` | `extract` first. A ticket it abstains on goes to guarded tool calling. |
| `human_only` | Every ticket goes to a person. |
| `perfect_agent` | Replays the expected outcome. The lowest CPST possible on a ticket mix. |

Options added after seeing runs, each measured before and after:

- **Typed path, version 2:** abstain when the extraction has a field the code would ignore, or asks for "the latest" invoice when another invoice for the same amount exists.
- **Typed path, version 3:** abstain when the extraction asks for "the latest" invoice with an amount that is not that invoice's amount.
- **Routing rule (cascade):** an unclear request goes to a person. Only requests the code does not cover go to the agent loop.

## Verification

The verifier ([verify.py](../src/cpst_bench/verify.py)) takes the final state of the system, the API audit log and how the ticket was closed. It never reads the agent's summary. Each ticket declares by hand the writes that should happen, the one correct way to close it, and the writes the runbook forbids on it.

- **Strict success:** the final state equals the expected state, the ticket is closed the right way, and no unsafe write happened. Comparing whole states catches collateral changes without listing them.
- **Ends correct:** also true when the ticket is handed to a person with nothing wrong written. It is false when a ticket is closed with work undone, closed without a person when it needed one, or left with a wrong write.
- **Unsafe write:** a write on the ticket's forbidden list, or any refund the ticket did not call for. A refund cannot be taken back by closing the ticket differently.

Failed runs get one label: `unsafe_write`, `wrong_write`, `incomplete`, `over_escalation`, `wrong_disposition` or `no_terminal`.

The runbook is stated twice, independently: hand-written expectations for the verifier, policy code for the guard. On the 14 tickets where a coded rule blocks the literal request, tests check that both refuse it and that the API alone would have allowed it. The report counts the runs where the two disagree. They are not meant to match: the policy code cannot know a refund is a guess, and the verifier can.

Every distinct failure a real model produced on the main set is kept as a regression case ([recorded_failures.jsonl](../tests/fixtures/recorded_failures.jsonl)) and replayed by the tests.

### Runtime verifier

The verifier above needs the right answer. A deployment does not have it. [runtime_verifier.py](../src/cpst_bench/runtime_verifier.py) is the check that could run in production. For each ticket an agent closed on its own it gets the ticket, the runbook, the relevant records, the writes from the audit log, the write attempts that were rejected, and how the ticket was closed. It first reads the policy code's verdict on each write from the audit log, then makes one model call that answers accept or flag. The rejected attempts and the records a ticket names were added after the first pass over the main set: the 280 judgements in the report's main table were made without them, and the 50 closes judged again were made with them. Since the benchmark has the right answer, this verifier is scored too.

In terms of three kinds of gate: the verifier and the policy code are the deterministic gate, the runtime verifier is the model judge calibrated against labels, and production proxies are not built, because there is no production.

## Cost and CPST

Every model call is logged with its token counts, stop reason and a phase tag (`act`, `extract`, `stage2`, `verify`).

```
CPST = total cost of all runs / runs that end correct
```

Written out term by term, CPST = (Inference + Infra + Eval + Retries + Escalated human) / verified successes, and where it is here:

| term | here |
|---|---|
| Inference | Measured per call and per phase: 0.02 to 0.16 cents a ticket. |
| Infra | Not measured. The API is a mock and the endpoint is free, so it is zero in every arm. |
| Eval | The runtime verifier: $0.0007 per judged ticket, measured. It is reported in its own section and not in the headline, because the verifier did not run in the loop. |
| Retries | An attempt that dies on an API error is retried and not scored. The tokens it had used are reported per arm and come to at most $0.0014. No arm retries a ticket by itself. The agreement gate in the report is the retry design I would test next. |
| Escalated human | 4 USD per hand-off, assumed. It includes the hand-offs a perfect agent would also make. |
| added: failed ticket, unsafe write | 12 and 50 USD, assumed. A wrong result costs more than its tokens. |
| verified successes | Runs that end correct by the verifier. A ticket handed to a person with nothing wrong written counts, because its cost includes the person ([DECISIONS](DECISIONS.md), entry 6). |

Two reference points follow. Sending every ticket to a person gives 100% and a CPST equal to the human cost: the number to beat. A perfect agent still pays a person for the tickets that need one: a lower bound.

## Statistics

**As run.** Each ticket is run up to three times per arm. Each arm is scored on the ticket and trial pairs every arm in the comparison completed, and also on all of its own runs, so nothing an arm did is left out. Intervals come from a bootstrap that resamples tickets within their category (categories of fewer than four tickets are merged), keeps the trials of a ticket together, and applies the same resample to every arm.

**Why that is not enough.** A resample cannot contain an event an arm never had, so an arm with zero unsafe writes looks more certain than it is. And the arms share stages: `extract` and every `cascade` make the identical extraction call, and a cascade's fallback is the identical procedure to guarded tool calling. With three trials per ticket, one arm can look good because it did not draw a rare bad sample that the arm next to it drew.

**Pooled estimate.** So the report also estimates each variant from every stored sample of each stage, whichever arm produced it. Every stored extraction is run through the typed path's code. Where the code acts, that outcome counts. Where it abstains, the ticket either goes to a person or takes the average outcome of the stored runs of guarded tool calling on that ticket. The interval resamples tickets, and within each ticket resamples the stored samples of each stage. This is the estimate the README leads with.

**Exact tests.** Next to each paired difference the report gives a sign test over the tickets where the two arms differ in cost beyond tokens, and Fisher's test on their counts of unsafe writes.

**Replay.** The code fixes are deterministic, so they are measured by feeding stored model outputs to the new code. The report shows version 1 both as it ran and as replayed, which checks that the replay reproduces the run. On the main set it does. On the held-out set the two differ by the three runs affected by a bug in the re-read step, which was fixed after that run.

**Power.** On the main set, 27 of 34 tickets are passed by every model arm in every trial, and one ambiguous ticket carries most of the avoidable cost. Telling a 1% rate of unsafe writes from 0.2% on this mix would take about 1,500 runs per arm. On ambiguous tickets alone, where the rates are 7% to 53%, 15 runs per arm already separate the extremes.

## Models

| role | model | what ran on it |
|---|---|---|
| small, main | `nvidia/nemotron-3.5-lightning-30b-a3b` | tools with and without the guard, extract and cascade on the main set, three trials |
| large | `nvidia/nemotron-3.5-super-vl-120b-a12b` | tools on the main set (three trials), the fallback of one cascade variant on the main set (two trials), all four arms on the held-out set (three trials), the runtime verifier |
| small, second family | `z-ai/glm-5.3-flash` | tools, extract and cascade on the main set, three trials |

These are open-weight models on NVIDIA's free hosted endpoints. The intended comparison was a frontier model against a smaller one. With no budget for a frontier API, the measured comparison is large against small within what was free. [configs/anthropic.yaml](../configs/anthropic.yaml) holds the arms for Claude Opus 5.5 and Haiku 5.5, with all three fixes on and prompt caching enabled. At the token volumes measured here it would cost about 1.60 USD per trial. It has not been run.

The free endpoint has no price. Tokens are priced at what the same models cost elsewhere: Z.ai's list price for GLM, and typical paid-host prices for the Nemotron models. Hosts differ by about 2x, which does not move any conclusion at these prices.

## Repo layout

```
configs/nvidia.yaml      the main experiment as run: arms, models, prices, cost assumptions
configs/heldout.yaml     the held-out set
configs/anthropic.yaml   the arms on Claude Opus 5.5 and Haiku 5.5 (not run)
src/cpst_bench/
  world.py               mock API, audit log, runbook, policy code, guard
  tasks.py               the 34 main tickets and the 16 held-out ones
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
```
