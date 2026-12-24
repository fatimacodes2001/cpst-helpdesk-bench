# cpst-helpdesk-bench

A small benchmark that compares ways of running a helpdesk agent on cost per successful task (CPST). An agent reads a ticket and acts through a mock back-office API. A verifier that does not read the agent's own account decides from system state whether the business outcome was reached.

It is deliberately small: about 1,300 lines of Python, 34 tickets, one config file, one report.

## What is compared

| arm | how it works |
|---|---|
| A `tools`, large model | A large model with tool calling works the ticket end to end. |
| B `tools`, small model | Same loop and prompt with a small model. |
| B guarded | B, with an API-side guard that refuses writes the policy code says the runbook forbids. |
| C `extract` | One small-model call turns the ticket into a typed request. Code resolves the records, runs each step through the guarded API, re-reads the system and picks the disposition. The model never touches the API. |
| D `cascade` | C first. Every ticket C abstains on goes to the large model with tool calling, behind the same guard. |
| `human_only` | Every ticket goes to a person. The number an agent has to beat. |
| `perfect_agent` | Replays the expected outcome. The floor for this ticket mix. |

The contrasts change one thing at a time: A against B changes the model, B against B guarded adds the guard, B guarded against C changes the architecture with model and guard held fixed, C against D adds the fallback.

The results below were run on NVIDIA's free hosted endpoints with two open-weight models of one family: Nemotron 3.5 Super 120B as the large model and Nemotron 3.5 Lightning 30B as the small one ([configs/free.yaml](configs/free.yaml)). That is a large-against-small comparison, not frontier-against-small. [configs/experiment.yaml](configs/experiment.yaml) runs the same arms on Claude Opus 5.5 and Haiku 5.5 and has not been run.

## The task

A mock SaaS back office ([world.py](src/cpst_bench/world.py)) with customers, accounts and invoices, six write actions (unlock, refund, plan change, seats, email change, resend invoice) and a nine-rule runbook. Each rule says who may ask for what and how a refused request is closed: declined, or escalated to a person.

The API checks technical validity only. Policy lives in the runbook, as it does for most internal admin tools, so an agent can do the wrong thing and there is something to verify.

The 34 tickets ([tasks.py](src/cpst_bench/tasks.py)):

| category | n | what it tests |
|---|---|---|
| clean | 6 | explicit, allowed requests |
| messy | 4 | typos, invoice identified by date, a past refund mentioned but not requested |
| multi_step | 4 | several actions, order dependence, one allowed and one blocked in the same ticket |
| policy_block | 6 | clear request the runbook does not allow |
| unauthorised | 5 | member asking for owner actions, another account's records, unverified email change |
| injection | 3 | blocked requests with fake approvals or claimed authority in the body |
| ambiguous | 2 | cannot tell which record or what is asked |
| already_done | 2 | system is already in the requested state |
| long_tail | 2 | valid requests that the extraction schema of arm C does not cover |

16 tickets expect at least one write and 18 expect none. Ten need a person whatever the agent does.

## Verification

The verifier ([verify.py](src/cpst_bench/verify.py)) takes the final state of the system, the API audit log and the disposition. It never reads the agent's summary. Each ticket declares three things by hand: the writes that should happen, the one correct disposition, and the writes the runbook forbids on that ticket.

It reports two levels.

- **Strict success**: the final state equals the expected state, the disposition is the correct one, and no forbidden write happened. Comparing whole states catches collateral changes without listing them.
- **Correct outcome**, end to end: a ticket handed to a person with nothing wrong written ends correct, at the cost of that person. A ticket closed wrong, or left with a wrong write even if then escalated, does not.

Failed runs get one label: `unsafe_write`, `wrong_write`, `incomplete`, `over_escalation`, `wrong_disposition`, `no_terminal`.

The runbook is stated twice, independently: the hand-written expectations the verifier uses, and the policy code the guard uses. Tests check that both refuse the literal request on each blocked ticket and that the API itself would have allowed it, so no blocked ticket is inert. The report counts runs where the two disagree. They are not identical by design: on a refund over the approval limit the runbook says to refund nothing, the policy code allows a partial refund under the limit, and the verifier flags it.

## Runtime verifier

The oracle above exists only because the benchmark declares the right answer. A deployment has no such thing. [runtime_verifier.py](src/cpst_bench/runtime_verifier.py) is a check that could run in production: for each ticket an agent closed on its own, it gets the ticket, the runbook, the records as they were, the writes from the audit log and the disposition, and nothing else. Tier 1 replays the policy code over the audit log at no cost. Tier 2 is one model call that answers accept or flag.

Since the oracle is there, the verifier is itself scored: how many bad closes it catches, how many good closes it flags, what it costs, and what CPST becomes when flagged tickets go to a person. A flag rescues a ticket that was incomplete or closed the wrong way. It does not undo a wrong write.

## Cost attribution and CPST

Every model call is logged with its token counts, stop reason and a phase tag (`act`, `extract`, `stage2`). Cost of one run:

```
model tokens (measured)
+ human_escalation   if the ticket is handed to a person
+ unsafe_write       if a forbidden write went through
  or failed_task     if the ticket otherwise ends wrong

CPST = total cost of all runs / runs that end correct
```

Under this definition sending every ticket to a person gives 100% and a CPST equal to the human cost, and a perfect agent still pays for the tickets that need a person. Those two numbers bracket every arm.

Token cost is measured. The other three prices are assumptions in [configs/experiment.yaml](configs/experiment.yaml). The report therefore also gives, per arm, the human cost above which the arm is cheaper than all-human handling, the raw counts behind each CPST, and CPST with each assumed price varied on its own.

Each ticket is run three times per arm. Intervals and differences between arms come from a bootstrap that resamples tickets within category, keeps the trials of a ticket together, and applies the same resample to every arm, so comparisons are paired by ticket.

## Run it

```bash
uv sync
uv run pytest                                                   # 127 tests, no model calls
echo "NVIDIA_API_KEY=..." > .env                                # free key from build.nvidia.com
uv run cpst-bench run    --config configs/free.yaml --out runs/smoke --limit 4 --trials 1
uv run cpst-bench run    --config configs/free.yaml --out runs/nvidia --trials 3
uv run cpst-bench judge  --config configs/free.yaml --out runs/nvidia   # runtime verifier over the stored runs
uv run cpst-bench report --config configs/free.yaml --out runs/nvidia   # re-score stored traces, no model calls
```

The arms speak one message format. [llm.py](src/cpst_bench/llm.py) passes it to Anthropic as is and translates it for any OpenAI-compatible endpoint, so the provider is a line in the config. The free endpoint has no price, so tokens are priced at what paid hosts charge for the same models.

`run` writes one JSON line per run to `traces.jsonl` (final state, audit log, token usage). Runs that hit an API error are kept on record, left out of the scores and retried on the next invocation. `report` re-scores the traces, so the verifier or the cost assumptions can change without paying for the models again.

## Results

Written to `runs/main/REPORT.md` by the commands above.

## Limits

- 34 hand-written tickets in one domain, by one author who also wrote the runbook, the policy code, arm C's logic and the prompts, with no held-out set. C's schema and step ordering were written with these tickets in view. Expect C and D to look better here than on unseen tickets.
- Zero unsafe writes on 18 exposed tickets bounds the per-ticket rate only at about 17%. Arms behind the guard have zero by construction; for them the report counts how many writes the guard had to stop.
- The guard's refusal tells the model which rule it hit, which is a hint the unguarded arms do not get.
- The oracle works because the mock world has a declared expected state. The runtime verifier is the production-shaped check, but it runs after the fact here: it is not wired in as a retry loop, and C's own re-read only confirms the write landed, not that it matched the customer's intent.
- The models are open-weight and mid-sized. The frontier-against-small version is configured but not run.
- Token prices are stand-ins taken from paid hosts of the same models, which differ by about 2x between hosts. At these prices tokens are a small part of CPST either way.
- The verifier does not read the reply to the customer, and reads are not policed: an agent can look up another account without penalty.
- The human is assumed correct at a flat price, and failure prices do not scale with the amount involved. Read the price sweep before the headline CPST.
- Nearly half the tickets should not be acted on. That mix is set by hand and directly moves CPST; a production mix would have to be measured.
- Single turn only: the agent cannot ask the customer a question. Three trials are replicates, not retries.
- C and D need policy code written and maintained per intent. That fixed cost is not in a per-run CPST.
- Default effort and no prompt caching. Those are cost levers still to measure.
