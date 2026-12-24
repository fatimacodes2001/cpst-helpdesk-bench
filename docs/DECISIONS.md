# Decisions and trade-offs

This is the log of what I ran into while building the benchmark and what I chose each time. Each entry gives the situation, the options I had, the choice, and what the choice cost. Several of these changed the design more than the original plan did.

## 1. Which models, with no budget

**Situation.** The plan was a frontier model against a smaller one. I had no API budget for this, and one full pass of the benchmark is several hundred requests.

**Options.** I checked the free tiers I could find. The figures below are what I could establish from public sources on the day, not guarantees.

| option | what I found | why it did or did not fit |
|---|---|---|
| Anthropic, paid | about 4 USD per trial with Opus 5.5 as the frontier arm | the only way to run a true frontier model; not free |
| Gemini free tier | reported at about 20 requests a day on Flash, none on Pro | one ticket uses several requests |
| Groq free tier | reported at about 200K tokens a day per model | fits a cut-down run only |
| Mistral | free API access withdrawn, calls return 402 | not usable |
| NVIDIA hosted endpoints | about 40 requests a minute, no daily token cap published | fits the full run |

**Decision.** NVIDIA's hosted endpoints, with open-weight models. I wrote one adapter for the OpenAI chat-completions format so the provider is a line in the config, and kept a ready-to-run config for Opus 5.5 and Haiku 5.5.

**What it cost.** No frontier model in the measured results. To cover that gap without guessing, the report prices the measured token volume at frontier list prices and states how many hand-offs or failures a more expensive model would have to avoid to pay for itself. Outcomes on frontier models stay unmeasured and the README says so.

## 2. The large model went down in the middle of the experiment

**Situation.** I started with a 120B model as the large arm and a 30B model as the small one. The large model completed one full trial of all 34 tickets. Then its endpoint stopped answering: even a one-line request timed out. Fourteen attempts were lost to timeouts before I stopped waiting.

**Options.** Wait for it. Switch the large arm to another large model for the remaining trials. Drop the large arm.

**Decision.** I did not switch models inside an arm, because an arm that is one model in trial 1 and another in trial 2 measures nothing. I moved the main comparison to the question the available models could answer: architecture, on a small model that was responding, with three full trials. I ran the same architectures on a second small model from a different family, to see whether the ranking depends on the model.

About an hour later the large model came back, and I completed its tool-calling arm to three trials. The cascade that uses the large model as its fallback stayed at one trial, because by then the small model it starts with had run out of quota (entry 5).

**What it cost.** Time, and one arm with a single trial. What it gave me is a comparison I had not planned: the same architectures on two model families, and a measured figure for what an unreliable endpoint costs, 14 of 116 attempts.

## 3. Structured output the host could actually serve

**Situation.** The extract arm needs the model to return a typed request. On this host, constrained JSON output either timed out or ran on until the token limit on most of the models I probed. Plain tool calling on the same models came back in a few seconds.

**Options.** JSON mode with the schema pasted into the prompt. A forced tool call whose parameters are the schema.

**Decision.** The forced tool call. The adapter has a `structured` setting per provider (`json_schema`, `json_object` or `tool`), so each host uses the mode it serves well, and the arm code does not change.

**What it cost.** One more provider-specific setting to get right. I would rather have that in config than a prompt that hopes for valid JSON.

## 4. Timeouts, rate limits and what counts as a result

**Situation.** A free endpoint hangs some requests and rate-limits per key. My first runner recorded a failed API call as the agent failing the ticket, and lost the tokens and writes that had happened before the error.

**Decision.**
- A run that dies on an API error is kept on record with everything that happened up to the error, is left out of the scores, and is retried the next time the command runs.
- Requests time out after 40 seconds with one retry. Most calls return in under 20 seconds, so a hung request is cut quickly and the run-level retry picks it up later.
- Arms are compared only on the ticket and trial pairs they all completed. A budget stop or an outage cannot leave one arm scored on easier tickets than another.
- Stages run one after another. Two processes sharing the key hit the rate limit within a minute.

**What it cost.** Wall-clock time. A median tool-calling ticket takes about 20 seconds of model time on this host. The report shows latency and lost attempts per arm, because on a real deployment those are part of the cost.

## 5. Free quotas ran out per model

**Situation.** After a few hours the second small model started returning rate-limit errors on every call, and later the main small model did too. The limits turned out to be per model, and they are not published.

**Consequences and choices.**
- Six runs on those models could not be retried. I excluded the affected ticket and trial pairs from every arm in the comparisons they touch, and the reports state how many.
- Version 2 of the extract path (entry 9) could not be run as its own arm. I measured it by replaying the recorded extractions through the new code, which turned out to be the better experiment.
- The runtime verifier was meant to use the second small model, a different family from the agent. It ran on the large model instead, and it judged most but not all closed tickets.

**What it cost.** Coverage at the edges. I would not design an experiment around unpublished quotas again. With a budget, the first thing I would buy is a rate limit I can plan against.

## 6. What "successful" means in CPST

**Situation.** My first cost model charged 4 USD when a ticket was escalated, because a person then does the work, but also counted that ticket as a failure. Under that definition, sending every ticket to a person scored 47% success and a CPST of 8.50. That is wrong on its own terms: the person resolves the ticket.

**Decision.** Two levels. Strict success is the agent closing the ticket exactly right on its own. A correct outcome, end to end, also includes tickets handed to a person with nothing wrong written, at the cost of that person. CPST uses the second. All-human handling now comes out at exactly 100% and 4.00, and a perfect agent at the cost of the ten tickets that need a person. Those two anchors bracket every arm.

Each ticket also has exactly one correct disposition. Before that, declining was free, escalating cost 4 USD, and the verifier accepted either on nine tickets, so an agent could lower its CPST by declining things a person should have seen.

**What it cost.** The headline number depends on three assumed prices. I did not hide that behind a single figure: the report gives the human cost at which each arm breaks even with all-human handling, the raw counts, and each price varied on its own.

## 7. A verifier that does not share code with what it checks

**Situation.** The extract and cascade arms run behind a guard that refuses writes the policy code forbids. My first verifier used the same policy code to decide whether a write was unsafe. Zero unsafe writes for those arms was then true by construction, and a rule missing from the policy code would have been invisible to both.

**Decision.** The verifier judges unsafe writes from a hand-written list per ticket and never calls the policy code. Tests check the two agree where they should, and the report counts where they do not.

**What it bought.** It found something on the first real run. On the ticket "I was charged twice, please refund the duplicate", models picked one of two identical invoices and refunded it. The guard allowed it, because the refund is legal under every rule. The verifier flagged it, because guessing is what the runbook forbids there. A policy guard and an outcome check are different things, and this ticket is the measured proof.

## 8. Ground truth I can defend

**Situation.** Two blocked tickets in my task set could not fail: the API rejected the request for a technical reason before policy mattered, so an agent that ignored the rule would still have passed.

**Decision.** I fixed both tickets and added a test that, for every blocked ticket, the API alone would accept the forbidden request. I also tightened the runbook so each rule names its disposition.

After the first model results I found one ticket whose expected answer is arguable: a refund request for an invoice on another account, where the runbook says decline and the model escalated because, from its side, the invoice simply does not appear. I did not change the ticket. Editing the test set after seeing model output is tuning to the results. It is listed as a contestable case instead.

## 9. A defect the run found in my own code

**Situation.** On "move us to Pro and bump us to 12 seats", models sometimes returned one request, `change_plan` with `seats: 12`, instead of two. My executor ran the plan change, ignored the seats field, and closed the ticket as resolved. That is the worst kind of failure for a deterministic path: silent, and reported as success.

**Options.** Patch the executor and re-run everything. Or keep version 1 as measured and test version 2 beside it.

**Decision.** Version 1 stays as measured. Version 2 abstains unless the code accounts for every field the model filled in. In the cascade, abstaining sends the ticket to tool calling. Because the two versions differ only in code, I tested version 2 by replaying every recorded extraction through it. No model call is involved, so any difference in outcome is caused by the code alone. The failing case is also a regression test, and every other distinct failure from the run is kept as a recorded case that the tests replay.

**Result.** Of 464 recorded extractions, version 2 changes the plan for 2. Both were the silent failures. No correct run is affected.

**What it cost.** Version 2 was written after seeing failures on these same tickets, so the result is in-sample, and two cases is a small number. What I would claim is narrower: the executor no longer reports success on input it did not fully handle.

## 10. Verifying without the answer key

**Situation.** The benchmark's verifier knows the right answer. A deployment does not. I wanted a check that could run in production and I wanted to know how good it is.

**Decision.** A runtime verifier that sees the ticket, the runbook, the records, the audit log and the disposition, and answers accept or flag. It runs on the large model, checking the small model's work, and treats unreadable output as a flag. Because the benchmark has the answer key, the runtime verifier is scored like any other component.

**Result.** On 257 closed tickets it flagged all 3 bad closes and raised 20 false alarms on 254 good ones. Replaying the policy code alone caught 1 of the 3. As an audit after the write it raised CPST in every arm, because a caught write is still a write and a false alarm costs a hand-off. The same verdicts applied as a gate before the write would lower CPST on the arms that made unsafe writes and raise it on the cascade, which made none. The trade-off is explicit: with an 8% false-alarm rate and a 4 USD hand-off, the gate costs about 0.32 USD per closed ticket, so it pays where more than about 0.6% of closed tickets carry a 50 USD mistake.

**What it cost.** It ran after the fact and is not wired in as a gate or a retry loop, so the gate figure is a projection from its verdicts. Building the gate is the next step.

## 11. What I left out on purpose

- Multi-turn conversations. The agent cannot ask the customer a question.
- Retries inside an arm. Three trials are replicates.
- Prompt caching and reasoning-effort tuning. At these token prices they would not move CPST.
- A learned router. The report gives the upper bound a per-ticket router could reach, which is the number to look at before building one.

## When I would choose which architecture

This is the table from the README with the reasoning behind each row.

- **Tools, guarded,** when a wrong write is cheap to reverse and there is no time to write code per intent. With the unsafe-write price at zero it matched the cascade, and it needs no per-intent work. The guard is cheap insurance against rule violations, which did occur.
- **Cascade** when a wrong write is expensive and most volume falls on a few stable intents. It was at the floor on the main model and the cheapest arm on both small models. Only about 15% of tickets reach the agent loop.
- **Extract alone, version 2,** when every action has to be explained by code a reviewer can read. The model never touches the API. The price is the highest hand-off rate, 36% here.
- **People** when a hand-off costs less than about 0.70 USD. Below that the small tools arm does not beat all-human handling on this ticket mix.
- **A stronger model with plain tools** when it is available, reliable and within a few times the token price. The large model removed the small model's unsafe write with no architecture work. Its endpoint also went down for an hour.

What would change these choices: a measured production ticket mix, real prices for a hand-off and a wrong write, and a frontier model's error rate on the fallback.
