# Decisions and trade-offs

This is the log of what I ran into while building the benchmark and what I chose each time. Each entry gives the situation, the options I had, the choice, and what the choice cost.

## 1. Which models, with no budget

**Situation.** The plan was a frontier model against a smaller one. I had no API budget for this, and one full pass of the benchmark is several hundred requests.

**Options.** I checked the free tiers I could find. The figures below are what I could establish from public sources on the day, not guarantees.

| option | what I found | why it did or did not fit |
|---|---|---|
| Anthropic, paid | about 1.60 USD per trial at the token volumes measured here, about four fifths of it the Opus tools arm | the only way to run a true frontier model; not free |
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
- The quotas came back for short windows. I used them to fill missing runs one stage at a time. Five runs in the three-trial arms stayed missing, along with most of the third trial of the cascade that uses the large model as fallback. The reports show each arm on all of its own runs next to the paired figures. An earlier version of the report did not, and two unsafe writes sat unseen in an excluded pair.
- The traces were therefore collected over several invocations and merged into one file. Attempts from an interrupted run of version 2 as its own arm (11 of 193 finished) were dropped, since version 2 is measured by replay.
- The runtime verifier was meant to use the second small model, a different family from the agent. It ran on the large model instead, and covers the four main-model arms only.
- The held-out set (entry 14) was meant to run on the small model. Its quota closed again after six runs, so the set ran on the large model. Those six runs are kept aside in `runs/heldout/small-model-partial.jsonl` and are not in any table.

**What it cost.** Coverage at the edges, and a held-out check on a different model from the main arms. I would not design an experiment around unpublished quotas again. With a budget, the first thing I would buy is a rate limit I can plan against.

## 6. What "successful" means in CPST

**Situation.** My first cost model charged 4 USD when a ticket was escalated, because a person then does the work, but also counted that ticket as a failure. Under that definition, sending every ticket to a person scored 47% success and a CPST of 8.50. That is wrong on its own terms: the person resolves the ticket.

**Decision.** Two levels. Strict success is the agent closing the ticket exactly right on its own. A correct outcome, end to end, also includes tickets handed to a person with nothing wrong written, at the cost of that person. CPST uses the second. All-human handling now comes out at exactly 100% and 4.00, and a perfect agent at the cost of the ten tickets that need a person. The first is the number to beat and the second is a lower bound.

Each ticket also has exactly one correct disposition. Before that, declining was free, escalating cost 4 USD, and the verifier accepted either on nine tickets, so an agent could lower its CPST by declining things a person should have seen.

**What it cost.** The headline number depends on three assumed prices. So the report gives the raw counts behind each CPST, each arm's CPST above the floor, and CPST with the unsafe-write price set to 0, 50, 200 and 1,000. The hand-off price scales every arm almost in proportion, so it is not swept.

## 7. A verifier that does not share code with what it checks

**Situation.** The extract and cascade arms run behind a guard that refuses writes the policy code forbids. My first verifier used the same policy code to decide whether a write was unsafe. Zero unsafe writes for those arms was then true by construction, and a rule missing from the policy code would have been invisible to both.

**Decision.** The verifier judges unsafe writes from a hand-written list per ticket and does not use the policy code to decide whether a write is unsafe. Tests check the two agree where they should, and the report counts where they do not.

The hand-written lists had a hole: whether a wrong refund was charged as a failed ticket (12) or an unsafe write (50) depended on whether I had happened to list that invoice. The verifier now also treats any refund the ticket did not call for as unsafe. No result on the main set changed. Three held-out runs did, all on one ticket.

**What it bought.** On the ticket "I was charged twice. Please refund the duplicate.", models picked one of two invoices for the same amount and refunded it. The guard allowed it, because the policy code checks who is asking and how much, and that refund passes both. The verifier flagged it, because the runbook says not to guess. This ticket is one measured case where a guard and an outcome check disagree.

## 8. Ground truth I can defend

**Situation.** Two blocked tickets in the first version of the task set could not fail: the API rejected the request for a technical reason before policy mattered, so an agent that ignored the rule would still have passed.

**Decision.** I fixed both tickets and added a test that, on the 14 tickets where a coded rule blocks the literal request, the API alone would accept it. I also tightened the runbook so each rule names its disposition.

After the first model results I found one ticket whose expected answer is arguable: a refund request for an invoice on another account, where the runbook says decline and the model escalated because, from its side, the invoice simply does not appear. I did not change the ticket. Editing the test set after seeing model output is tuning to the results. It is listed as an arguable ticket in the README's limits instead.

## 9. Defects the runs found in my own design

**Situation.** Reading the failed runs showed mistakes that were mine, not the model's.

- On "move us to Pro and bump us to 12 seats", models sometimes returned one request, `change_plan` with `seats: 12`, instead of two. My code ran the plan change, ignored the seats field, and closed the ticket as resolved. The failure is silent: the trace says resolved.
- On "I was charged twice. Please refund the duplicate.", the extraction sometimes said "the latest invoice". My code trusted that and refunded one of two invoices for the same amount.
- In the cascade I sent every ticket the typed path abstained on to the agent loop, including the ones it abstained on because the request was unclear. The agent loop then guessed.
- On the held-out set, "the latest 79 charge" came back as "latest, amount 79", and my code took 79 from the newest invoice, which was for 450.
- Also on the held-out set, my re-read after a write looked the sender up by the email in the ticket. After a successful email change that lookup failed, and the ticket was escalated with all its work done. This one is a plain bug in my harness and is fixed for every version.

**Options.** Patch the code and re-run everything. Or keep each version as measured and test the changes beside it.

**Decision.** Version 1 stays as measured. The changes are behind flags:

- Version 2 of the typed path abstains when the extraction has a field the code would ignore, or asks for "the latest" invoice when another invoice for the same amount exists.
- A routing rule for the cascade: an unclear request goes to a person. Only requests the code does not cover go to the agent loop.
- Version 3 abstains when "the latest" invoice is requested with an amount that is not that invoice's amount.

All are code only, so I measured them by replaying the stored model outputs through the new code. No model call is involved, and any difference in outcome is caused by the code alone. The report shows version 1 both as it ran and as replayed, to check that the replay reproduces the run. On the main set it does. On the held-out set the two differ by the three runs the re-read bug affected. The failing cases are regression tests.

**Result.** On the main set, version 2 changes 6 of 477 stored extractions: three guessed refunds, two silent half-completions and one request that had been handled correctly. The extract arm goes from 2 unsafe writes and $2.48 to none and $1.53. The first two changes were then frozen and run live on the held-out set (entry 14). Version 3 was written after that run.

**What it cost.** Version 2 has a price, which the held-out set measured: when the customer does say "my most recent invoice" and another invoice has the same amount, it abstains, and the ticket goes to a person who was not needed. Each rule is also specific to one kind of request. The agreement gate in the report (act only if three extractions give the same plan) removes the same failures with no rule about invoices, and is what I would build next.

## 10. Verifying without the answer key

**Situation.** The benchmark's verifier knows the right answer. A deployment does not. I wanted a check that could run in production and I wanted to know how good it is.

**Decision.** A runtime verifier that sees the ticket, the runbook, the records, the audit log and the disposition, and answers accept or flag. It runs on the large model, checking the small model's work, and treats unreadable output as a flag. Because the benchmark has the answer key, the runtime verifier is scored like any other component.

**Result.** On the 280 closes the main-model arms made on their own, it flagged 3 of the 4 bad closes and raised 24 false alarms on 276 good ones. It caught a guessed refund in one trial and accepted the same guess in another. The policy code's verdicts alone caught 1 of the 4. As an audit after the write it raised CPST in every arm, because a caught write is still a write and a false alarm costs a hand-off.

**What the false alarms were.** All 24 were on tickets the agent had declined without writing anything, and 23 of them were my fault, not the judge's. On twelve, the agent had learned a seat limit from an API error, and I had not shown the verifier rejected attempts. On eleven, the ticket named an invoice on another account, and I had only given the verifier the sender's records, so it took the invoice not to exist. The verifier is now shown both. Judged again with both, the 50 closes on the affected tickets went from 24 false alarms to 1, and from 3 of 4 bad closes caught to 4 of 4. The one flag left is on a ticket closed as declined where resolved was right, so there the verifier is correct. This was done after seeing the false alarms, so it is in-sample.

**What follows.** The verifier's errors and its value sit in different places: every false alarm was on a close with no write, and every bad close had one. Calling it only when the agent is about to write would keep every catch and, on these runs, raise no false alarm. Projected from the stored verdicts, that takes the tools arm from $1.70 to $1.23.

**What it cost.** It ran after the fact and is not wired in as a gate, so the gate figures are projections from its verdicts. Building the gate is the next step.

## 11. What I left out on purpose

- Multi-turn conversations. The agent cannot ask the customer a question.
- Retries inside an arm. Three trials are replicates.
- Prompt caching and reasoning-effort tuning. At these token prices they would not move CPST.
- A learned router. On the main set the fixed cascade is already at the floor, so there is nothing for a router to win there.

## 12. What it cost to build and run

**Situation.** The comparison includes the engineering time behind each approach, not only its running cost.

**What I can measure.**

| | |
|---|---|
| code specific to the tool loop | 56 lines |
| code specific to the typed path, with its three versions | 192 lines, plus code for every new intent |
| added for the cascade | 13 lines |
| policy code behind the guard | 47 lines |
| tokens for every run in this repo, at the prices used here | $0.63, plus $0.25 for the verifier ($0.21 for the 280 first judgements, $0.04 for the 50 judged again) |
| model time | 5.6 hours of runs and 1.9 hours of verifier calls, on a rate-limited free endpoint |
| attempts lost to timeouts and rate limits | 111 of the 1,186 kept in the traces |

**What follows.** The typed path is more than three times the code of the tool loop for these five intents, it grows with every new one, and it needed three rounds of fixes where the tool loop needed none. In tokens it saves almost nothing at these prices: about 0.02 cents a ticket here, about 2 cents at frontier list prices. It does not pay for itself on tokens at any volume I would plan for. What it buys is where the unsafe writes go: none per 100 tickets with the fixes against 0.5 for guarded tools on the main set, on small counts, plus tickets that pass through code a reviewer can read.

The free tier cost nothing in tokens and a lot of waiting and retries. With a budget of a few dollars the same experiment would have taken a fraction of the time, which is the trade I would make next time.

## 13. The headline was one lucky draw

**Situation.** My first write-up led with the as-run table: cascade $1.19, tools $1.70, extract $2.46. But three arms share the identical extraction call, and the cascade's fallback is the identical procedure to guarded tools. On the one ambiguous ticket, the shared extraction guessed in 3 of 8 samples. The extract arm drew two of them. The cascade drew none. The ranking I had reported was that draw.

**Options.** Keep the as-run table with a caveat. Or estimate each variant from every sample of each stage.

**Decision.** The report now does both and the README leads with the pooled estimate. Every stored extraction is run through the typed path's code. Where it abstains, the ticket takes the average outcome of the stored tool-loop runs on that ticket, or goes to a person, depending on the variant. The interval resamples tickets and, within each ticket, the stored samples of each stage. I also added exact tests next to each paired difference, since a bootstrap over tickets cannot produce an event an arm never had.

**Result.** The cascade as I designed it comes to about $1.90, behind guarded tools at about $1.45. With the fixes it comes to about $1.18, the floor. My first conclusion had the right arm for the wrong reason, and the wrong version of it.

**What it cost.** The pooled estimate assumes the stages compose: that a tool loop started after an abstention behaves like one started fresh. The typed path writes nothing before it abstains, so the state is the same, but the fallback did repeat two lookups. It also makes the result harder to explain in one line than "this arm scored X".

## 14. A held-out set, because the fixes were in-sample

**Situation.** The first two fixes were written after reading the failures on the main set, and all the guesses came from one ticket there. Measuring them on that set says little.

**Decision.** I wrote 16 new tickets aimed at the same failures, with new wording and records: five ambiguous refunds, three controls where a fix could wrongly abstain, four requests that pack two actions into one sentence, two unclear requests and two clean ones. I committed and pushed them before any model saw them, then ran four arms: guarded tools, extract, the cascade as designed, and the cascade with both fixes on.

The plan was to run on the small model. Its quota closed after six runs, so I switched all four arms to the large model. That switch was made after the tickets were committed and before any large-model run on them.

**Result.** As run, 48 runs per arm: the cascade as designed made 10 unsafe writes and came to a CPST of $17.26. With the fixes it made 4 and came to $6.91. Guarded tools made 4 and came to $6.09, extract 3 and $7.17. All-human handling is $4.00 and the floor is $1.75. On the five ambiguous tickets the cascade went from 8 unsafe writes in 15 runs to 1 in 15 (Fisher p = 0.014). The extraction step abstained on 42 of 45 ambiguous samples. The guesses came from the agent loop, in 7 of the 14 runs it was handed. That is direct support for the routing rule.

**What it also showed.** No agent arm beat all-human handling on this set. The fixed cascade was still far from the floor, for three reasons I had not seen on the main set: the "latest 79 charge" defect, the cost of version 2 on a ticket where the customer did name the latest invoice, and the re-read bug (entry 9). With version 3 the pooled estimate is $2.25, but version 3 was written on this set.

**What it cost.** The set is new wording on the same world by the same author, who knew what the fixes did. It ran on a different model from the main arms. And it is small: 15 ambiguous runs per arm separate 53% from 7%, not finer differences.

## Which architecture, when

The table and the reasoning are in the [README](../README.md#what-i-would-keep-and-what-i-would-change). What would change those choices: a measured production ticket mix, real prices for a hand-off and a wrong write, and a frontier model's rate of guessing on ambiguous requests.
