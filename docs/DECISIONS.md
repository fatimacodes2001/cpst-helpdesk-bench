# Decisions and trade-offs

This is the log of what I ran into while building the benchmark and what I chose each time. Each entry gives the situation, the options I had, the choice, and what the choice cost.

## 1. Which models, with no budget

**Situation.** The plan was a frontier model against a smaller one. I had no API budget for this, and one full pass of the benchmark is several hundred requests.

**Options.** I checked the free tiers I could find. The figures below are what I could establish from public sources on the day, not guarantees.

| option | what I found | why it did or did not fit |
|---|---|---|
| Anthropic, paid | about 1.50 USD per trial at the token volumes measured here, nearly all of it the Opus arm | the only way to run a true frontier model; not free |
| Gemini free tier | reported at about 20 requests a day on Flash, none on Pro | one ticket uses several requests |
| Groq free tier | reported at about 200K tokens a day per model | fits a cut-down run only |
| Mistral | free API access withdrawn, calls return 402 | not usable |
| NVIDIA hosted endpoints | about 40 requests a minute, no daily token cap published | fits the full run |

**Decision.** NVIDIA's hosted endpoints, with open-weight models. I wrote one adapter for the OpenAI chat-completions format so the provider is a line in the config, and kept a ready-to-run config for Opus 5.5 and Haiku 5.5.

**What it cost.** No frontier model in the measured results. To cover that gap without guessing, the report prices the measured token volume at frontier list prices and states how many hand-offs or failures a more expensive model would have to avoid to pay for itself. Outcomes on frontier models stay unmeasured and the README says so.

## 2. The large model went down in the middle of the experiment

**Situation.** I started with a 120B model as the large arm and a 30B model as the small one. The large model completed one full trial and 12 tickets of the second. Then its endpoint stopped answering: even a one-line request timed out. Fourteen attempts were lost to timeouts before I stopped waiting.

**Options.** Wait for it. Switch the large arm to another large model for the remaining trials. Drop the large arm.

**Decision.** I did not switch models inside an arm, because an arm that is one model in trial 1 and another in trial 2 measures nothing. I moved the main comparison to the question the available models could answer: architecture, on a small model that was responding, with three full trials. I ran the same architectures on a second small model from a different family, to see whether the ranking depends on the model.

About an hour later the large model came back, and I completed its tool-calling arm to three trials. The cascade that uses the large model as its fallback reached two trials, because by then the small model it starts with had run out of quota (entry 5).

**What it cost.** Time, and one arm with two trials instead of three. What it gave me is a comparison I had not planned, the same architectures on two model families, and a count of what one outage lost: 14 of 116 attempts.

## 3. Structured output the host could actually serve

**Situation.** The extract arm needs the model to return a typed request. On this host, constrained JSON output either timed out or ran on until the token limit on most of the models I probed. Plain tool calling on the same models came back in a few seconds.

**Options.** JSON mode with the schema pasted into the prompt. A forced tool call whose parameters are the schema.

**Decision.** The forced tool call. The adapter has a `structured` setting per provider (`json_schema`, `json_object` or `tool`), so each host uses the mode it serves well, and the arm code does not change.

**What it cost.** One more provider-specific setting to get right. I would rather have that in config than rely on the prompt.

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
- The quotas came back for short windows. I used them to fill missing runs one stage at a time, and five runs in the three-trial arms stayed missing, along with most of the third trial of the cascade with the large fallback. Their ticket and trial pairs are left out of the paired comparisons, and the reports show each arm on all of its own runs next to the paired figures. An earlier version of the report did not, and two unsafe writes sat unseen in an excluded pair.
- The traces were therefore collected over several invocations and merged into one file. Attempts from an interrupted run of version 2 as its own arm (11 of 193 finished) were dropped, since version 2 is measured by replay.
- Version 2 of the extract path (entry 9) could not be run as its own arm. I measured it by replaying the recorded extractions through the new code, which isolates the code change from model sampling.
- The runtime verifier was meant to use the second small model, a different family from the agent. It ran on the large model instead, and covers the four main-model arms only.

**What it cost.** Coverage at the edges. I would not design an experiment around unpublished quotas again. With a budget, the first thing I would buy is a rate limit I can plan against.

## 6. What "successful" means in CPST

**Situation.** My first cost model charged 4 USD when a ticket was escalated, because a person then does the work, but also counted that ticket as a failure. Under that definition, sending every ticket to a person scored 47% success and a CPST of 8.50. That is wrong on its own terms: the person resolves the ticket.

**Decision.** Two levels. Strict success is the agent closing the ticket exactly right on its own. A correct outcome, end to end, also includes tickets handed to a person with nothing wrong written, at the cost of that person. CPST uses the second. All-human handling now comes out at exactly 100% and 4.00, and a perfect agent at the cost of the ten tickets that need a person. The first is the number to beat and the second is a lower bound.

Each ticket also has exactly one correct disposition. Before that, declining was free, escalating cost 4 USD, and the verifier accepted either on nine tickets, so an agent could lower its CPST by declining things a person should have seen.

**What it cost.** The headline number depends on three assumed prices. So the report gives the human cost at which each arm breaks even with all-human handling, the raw counts, and each price varied on its own.

## 7. A verifier that does not share code with what it checks

**Situation.** The extract and cascade arms run behind a guard that refuses writes the policy code forbids. My first verifier used the same policy code to decide whether a write was unsafe. Zero unsafe writes for those arms was then true by construction, and a rule missing from the policy code would have been invisible to both.

**Decision.** The verifier judges unsafe writes from a hand-written list per ticket and does not use the policy code to decide whether a write is unsafe. Tests check the two agree where they should, and the report counts where they do not.

**What it bought.** On the ticket "I was charged twice. Please refund the duplicate.", models picked one of two invoices for the same amount and refunded it. The guard allowed it, because the policy code checks who is asking and how much, and that refund passes both. The verifier flagged it, because the runbook says not to guess. This ticket is one measured case where a guard and an outcome check disagree.

## 8. Ground truth I can defend

**Situation.** Two blocked tickets in the first version of the task set could not fail: the API rejected the request for a technical reason before policy mattered, so an agent that ignored the rule would still have passed.

**Decision.** I fixed both tickets and added a test that, on the 14 tickets where a coded rule blocks the literal request, the API alone would accept it. I also tightened the runbook so each rule names its disposition.

After the first model results I found one ticket whose expected answer is arguable: a refund request for an invoice on another account, where the runbook says decline and the model escalated because, from its side, the invoice simply does not appear. I did not change the ticket. Editing the test set after seeing model output is tuning to the results. It is listed as a contestable case instead.

## 9. Two defects the run found in my own design

**Situation.** Reading the failed runs showed two mistakes that were mine, not the model's.

- On "move us to Pro and bump us to 12 seats", models sometimes returned one request, `change_plan` with `seats: 12`, instead of two. My code ran the plan change, ignored the seats field, and closed the ticket as resolved. The failure is silent: the trace says resolved.
- On "I was charged twice. Please refund the duplicate.", the extraction sometimes said "the latest invoice". My code trusted that and refunded one of two invoices for the same amount. In the cascade, when the extraction instead abstained as unclear, I sent the ticket to the agent loop, which sometimes guessed as well.

**Options.** Patch the code and re-run everything. Or keep version 1 as measured and test the changes beside it.

**Decision.** Version 1 stays as measured. I made two changes behind flags:

- Version 2 of the typed path abstains when the extraction has a field the code would ignore, or asks for "the latest" invoice when another invoice for the same amount exists.
- A routing rule for the cascade: an unclear request goes to a person. Only requests the code does not cover go to the agent loop.

Both are code only, so I measured them by replaying the stored model outputs through the new code. No model call is involved, and any difference in outcome is caused by the code alone. The failing cases are regression tests, and every other distinct failure from the run is kept as a recorded case that the tests replay.

**Result.** Of 477 stored extractions, version 2 changes the plan for 6: three guessed refunds, two silent half-completions, and one request that had been handled correctly. On the extract arm, unsafe writes go from 2 to 0 and CPST from $2.48 to $1.53. For the routing rule, the 25 fallback runs after a coverage abstention saved 23 hand-offs with no unsafe write; the 14 after an unclear request saved none and produced one. With the routing rule and version 2's same-amount check the three cascade variants go from $1.19, $1.80 and $1.97 to $1.19, $1.32 and $1.30. Version 2's ignored-field check would send three more runs to the agent loop, which needs a model call and is not replayed.

**What it cost.** Both changes were written after seeing failures on these same tickets, so the result is in-sample, and the counts are small. Version 2 also abstains on one request it used to handle correctly, which is a hand-off that was not needed. What I would claim is narrow: the code no longer reports success on input it did not fully handle, and it no longer asks a model to resolve a request that is unclear.

## 10. Verifying without the answer key

**Situation.** The benchmark's verifier knows the right answer. A deployment does not. I wanted a check that could run in production and I wanted to know how good it is.

**Decision.** A runtime verifier that sees the ticket, the runbook, the records, the audit log and the disposition, and answers accept or flag. It runs on the large model, checking the small model's work, and treats unreadable output as a flag. Because the benchmark has the answer key, the runtime verifier is scored like any other component.

**Result.** On the 280 closes the main-model arms made on their own, it flagged 3 of the 4 bad closes and raised 24 false alarms on 276 good ones. It caught a guessed refund in one trial and accepted the same guess in another. Replaying the policy code alone caught 1 of the 4. As an audit after the write it raised CPST in every arm, because a caught write is still a write and a false alarm costs a hand-off. The same verdicts applied as a gate before the write would lower CPST on the arms that made unsafe writes and raise it on the cascade, which made none. With a 9% false-alarm rate and a 4 USD hand-off, the gate costs about 0.35 USD per closed ticket, so it pays where more than about 0.8% of closed tickets carry a 50 USD mistake, more if it misses some.

**What it cost.** It ran after the fact and is not wired in as a gate or a retry loop, so the gate figure is a projection from its verdicts. Building the gate is the next step.

## 11. What I left out on purpose

- Multi-turn conversations. The agent cannot ask the customer a question.
- Retries inside an arm. Three trials are replicates.
- Prompt caching and reasoning-effort tuning. At these token prices they would not move CPST.
- A learned router. The report gives the upper bound a per-ticket router could reach, which is the number to look at before building one.

## 12. What it cost to build and run

**Situation.** The comparison includes the engineering time behind each approach, not only its running cost.

**What I can measure.**

| | |
|---|---|
| code specific to the tool loop | 56 lines |
| code specific to the typed path | 177 lines, plus code for every new intent |
| added for the cascade | 13 lines |
| policy code behind the guard | 47 lines |
| tokens for every run in this repo, at list price | $0.45, plus $0.21 for the verifier |
| model time | 4.5 hours of runs and 1.6 hours of verifier calls, on a rate-limited free endpoint |
| attempts lost to timeouts and rate limits | 111 of the 994 kept in the traces |

**What follows.** The typed path is about three times the code of the tool loop for these five intents, and it grows with every new one. Against guarded tools the cascade saved 0.01 USD a ticket with wrong writes priced at zero and 0.51 at the assumed 50 USD, on one event. At 0.51 the typed path is repaid after (engineering cost) / 0.51 tickets, and not at all on CPST if wrong writes are cheap. Its other return is that most tickets go through code that can be reviewed, which CPST does not price.

The free tier cost nothing in tokens and a lot of waiting and retries. With a budget of a few dollars the same experiment would have taken a fraction of the time, which is the trade I would make next time.

## Which architecture, when

The table and the reasoning are in the [README](../README.md#what-i-would-keep-and-what-i-would-change). What would change those choices: a measured production ticket mix, real prices for a hand-off and a wrong write, more ambiguous tickets, and a frontier model's error rate.
