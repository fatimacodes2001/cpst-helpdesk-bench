# Decisions and trade-offs

What I ran into while building this, what I chose each time, and what the choice cost. The entries that changed the results come first. The logistics of working on free endpoints are near the end.

## The five trade-offs, measured

| | measured here |
|---|---|
| model capability | The larger model in the same agent loop made no unsafe write on the main set, 4 in 48 runs on the first held-out set and none in 48 on the second. On the second held-out set the small and the large model ranked the three architectures the same way. A second small family made the same kinds of mistake. Frontier models are unmeasured. |
| inference cost | $0.0002 to $0.0016 a ticket. The main and first held-out experiments come to $0.63 of tokens at the prices used here, the confirmation run to $0.09, the second held-out set to $0.18, and the runtime verifier to $0.25. The cascade uses about half the calls and a third of the input tokens of the agent loop. |
| reliability | 111 of the 1,186 attempts by model arms on the main set died on a timeout or rate limit and were retried. The larger model's endpoint was down for an hour, and both small models ran out of free quota. From trial to trial, the same arm on the same tickets moved between $1.18 and $2.73. Strict success in all three trials of a ticket (pass^3) ranged from 56% to 100% across arms and sets. |
| latency | Median 8 to 22 seconds of model time per ticket on a free shared endpoint. On the Nemotron models two thirds to three quarters of that scales with output tokens, most of which are reasoning: time fits 1.7 s plus 26 ms per output token on the small model. A runtime-verifier judgement took a median of 17 seconds, which a gate would add to every ticket it checks. |
| engineering time | Code specific to each architecture: 56 lines for the agent loop, 191 for the typed path with its fixes, 13 more for the cascade, 47 of policy code behind the guard. The typed path needs new code for every intent, took three rounds of fixes, and saves almost nothing in tokens. On the tickets it was tuned on it made fewer unsafe writes than guarded `tools`. On new tickets it made more. |

## The second held-out set: the design I recommended lost

After three fixes the cascade sat at the floor on the main set and beat all-human handling on the first held-out set, live. But the third fix had been written from a failure on that held-out set, so nothing had tested it on tickets it had not seen. I had that written down as an open limit.

I closed it the only way that counts. With the code frozen, I wrote 16 more tickets: the case the third fix targets with new wording and records, two controls where it could do harm, vague tickets, and the usual mix. I committed and pushed them, then ran the final `extract`, the final cascade and guarded `tools` on both models.

The cascade lost. It came to $5.85 on the small model and $4.91 on the large one, with two unsafe writes in 48 runs on each, against $4.00 for all-human handling. Guarded `tools` came to $1.70 and $1.91 with no unsafe write, close to the $1.50 floor.

Two tickets did the damage, and both describe an invoice without giving its id. On "refund my last 29 payment", the extraction kept "latest" and dropped the amount in 5 of 12 runs. Version 3 can only compare an amount it is given, so the code refunded the newest invoice, which was for $120. On "the most recent 79 on our account", the extraction put "79" in the invoice-id field in 9 of 12 runs, and my code declined the ticket because no such invoice is on the account. The agent loop read the invoice list and got both right in 12 of 12 runs.

Looking back over every set with that in mind, the pattern had been there all along. The typed path made 99 refunds where the invoice was named by id and 35 where it was named by date, and all 134 were correct. It made 35 refunds of "the latest" invoice and 18 were unsafe. Every unsafe write the typed path ever made came from that reading. Each of my three rules patched one phrasing of it.

So I changed the recommendation. The typed path is for requests that name their record. A customer's description of a record has to be resolved by something that can see the records, which here is the agent loop. I have not built or run that narrower design, and it would need a fourth set of tickets to test.

The same method produced the earlier numbers and this one.

## What "successful" means in CPST

My first cost model charged $4 when a ticket was escalated, because a person then does the work, and also counted that ticket as a failure. Under that definition, sending every ticket to a person scored 47% success and a CPST of $8.50. That can't be right, since the person resolves the ticket.

So there are two levels now. Strict success is the agent closing the ticket exactly right on its own. A correct outcome end to end also includes tickets handed to a person with nothing wrong written, at the cost of that person. CPST uses the second. All-human handling comes out at exactly 100% and $4.00, and a perfect agent at the cost of the ten tickets that need a person. The first is the number to beat and the second is a lower bound.

Each ticket also has exactly one correct disposition. Before that, declining was free, escalating cost $4, and the verifier accepted either on nine tickets. An agent could lower its CPST by declining things a person should have seen.

The cost of this choice is that the headline depends on three assumed prices. The report therefore gives the raw counts behind each CPST, each arm's CPST above the floor, and CPST with the unsafe-write price set to $0, $50, $200 and $1,000. I first left the hand-off price out, on the claim that it scales every arm in proportion. That claim is false. Pooled on the main set, at a $1 hand-off `extract` version 2 ($0.39) beats guarded `tools` ($0.55), and at $10 the cascade as designed ($3.61) beats `extract` version 2 ($3.93). The report now sweeps both prices, and gives the unsafe-write price below which each arm beats all-human handling.

This metric is also not the published cost-of-pass, which is inference cost over the success rate. Adding prices for a hand-off, a failure and an unsafe write, and counting a correct hand-off as a success, are my choices. A failed run is charged and also leaves the denominator, so CPST rises faster than cost per ticket. The report gives cost per ticket and the inference-only form next to CPST so the effect of those choices can be seen.

## A verifier that shares no code with what it checks

`extract` and `cascade` run behind a guard that refuses writes the policy code forbids. My first verifier used that same policy code to decide whether a write was unsafe. Zero unsafe writes for those arms was then true by construction, and a rule missing from the policy code would have been invisible to both.

The verifier now judges unsafe writes from a list written by hand for each ticket, and never calls the policy code to decide. Tests check that the two agree where they should, and the report counts where they don't.

The hand-written lists had a hole. Whether a wrong refund was charged as a failed ticket ($12) or an unsafe write ($50) depended on whether I had happened to list that invoice. The verifier now also treats any refund the ticket did not call for as unsafe. No result on the main set changed. Three held-out runs did, all on one ticket.

Here is what the separation bought. On "I was charged twice. Please refund the duplicate.", models picked one of two invoices for the same amount and refunded it. The guard allowed it: the policy code checks who is asking and how much, and that refund passes both. The verifier flagged it, because the runbook says not to guess. This ticket is a measured case of a guard and an outcome check disagreeing.

## The first headline was one lucky draw

My first write-up led with the as-run table: cascade $1.19, `tools` $1.70, `extract` $2.46. But three arms share the identical extraction call, and the cascade's fallback is the identical procedure to guarded `tools`. On the one ambiguous ticket in the main set, the shared extraction guessed in 3 of 8 samples. The `extract` arm drew two of those. The cascade drew none. My ranking was reporting that draw.

I could have kept the as-run table with a caveat. I chose to estimate each variant from every stored sample of each stage, keep the as-run table next to it, and lead with the pooled figure. Every stored extraction is run through the typed path's code. Where the code abstains, the ticket takes the average outcome of the stored agent-loop runs on that ticket, or goes to a person, depending on the variant. The interval resamples tickets and, within each ticket, the stored samples of each stage. I also added exact tests next to each paired difference, since a bootstrap over tickets can't produce an event an arm never had.

Pooled, the cascade as I designed it comes to about $1.90, behind guarded `tools` at about $1.45. With the fixes it comes to about $1.18, which is the floor. So my first write-up had named the right architecture on the strength of one draw, and it had named the version without the fixes.

The pooled estimate assumes the stages compose: that an agent loop started after an abstention behaves like one started fresh. The typed path writes nothing before it abstains, so the system state is the same, though the fallback did repeat two lookups. The result is also harder to explain in one line than "this arm scored X".

## A held-out set, because the fixes were in-sample

I wrote the first two fixes after reading the failures on the main set, and all the guesses there came from one ticket. Measuring the fixes on that set says little.

So I wrote 16 new tickets aimed at the same failures, with new wording and records: five ambiguous refunds, three controls where a fix could wrongly abstain, four requests that pack two actions into one sentence, two unclear requests and two clean ones. I committed and pushed them before any model saw them, then ran four arms: guarded `tools`, `extract`, the cascade as designed, and the cascade with both fixes on.

The plan was to run on the small model. Its quota closed after six runs, so I switched all four arms to the large model. I made that switch after the tickets were committed and before any large-model run on them. Replaying all 144 held-out extractions through the code as it stood at the commit that froze the tickets gives the stored outcome for every one, so the fixes that ran were the frozen ones. The history shows the tickets were committed first. It can't show when the config changed, because that change is in the same commit as the results.

The numbers are in the [README](../README.md#how-the-fixes-were-measured). The part that matters for the design: extraction abstained on 42 of 45 ambiguous samples, and the guesses came from the agent loop, in 7 of the 14 runs it was handed. That is direct support for the routing rule.

The set also showed things I hadn't seen on the main set. No agent arm beat all-human handling. The fixed cascade was still far from the floor, for three reasons: the "latest 79 charge" defect, the cost of version 2 on a ticket where the customer did name the latest invoice, and a bug in my re-read step (next entry). That bug put three needless hand-offs into each typed arm's as-run figure. Without them the fixed cascade would be $6.64, not $6.91. With version 3 the pooled estimate is $2.25, but I wrote version 3 on this set.

What this check can't do: the set is new wording on the same world by the same author, who knew what the fixes did. It ran on a different model from the main arms. And it is small. Five ambiguous tickets with three trials each can show a direction, and here unsafe writes fell on three of them and rose on none. They can't support a significance claim, and my first write-up made one: a Fisher test that counted the 15 runs as independent.

## Defects the runs found in my own design

Reading the failed runs showed mistakes that were in my code and not in the model.

- On "move us to Pro and bump us to 12 seats", models sometimes returned one request, `change_plan` with `seats: 12`, where there should have been two. My code ran the plan change, ignored the seats field, and closed the ticket as resolved. Nothing in the trace looks wrong: it says resolved.
- On "I was charged twice. Please refund the duplicate.", the extraction sometimes said "the latest invoice". My code trusted that and refunded one of two invoices for the same amount.
- In the cascade I sent every ticket the typed path abstained on to the agent loop, including the ones it abstained on because the request was unclear. The agent loop then guessed.
- On the held-out set, "the latest 79 charge" came back as "latest, amount 79", and my code took $79 from the newest invoice, which was for $450.
- Also on the held-out set, my re-read after a write looked the sender up by the email in the ticket. After a successful email change that lookup failed, and the ticket was escalated with all its work done. That one is a plain bug in the harness and is fixed for every version.

I could have patched the code and re-run everything. I kept version 1 as measured and put the changes behind flags, so each can be tested beside it. The fixes themselves are listed in the [README](../README.md#how-the-fixes-were-measured).

All of them are code only, so I measured them by replaying the stored model outputs through the new code. No model call is involved, and any difference in outcome is caused by the code alone. The report shows version 1 both as it ran and as replayed, to check that the replay reproduces the run. On the main set it does. On the held-out set the two differ by the three runs the re-read bug affected. The failing cases are regression tests.

On the main set, version 2 changes 6 of 477 stored extractions: three guessed refunds, two silent half-completions and one request that had been handled correctly. The `extract` arm goes from 2 unsafe writes and $2.48 to none and $1.53.

Version 2 has a price, and the held-out set measured it. When the customer does say "my most recent invoice" and another invoice has the same amount, it abstains, and the ticket goes to a person who wasn't needed. Each rule is also specific to one kind of request. I hoped an agreement gate would replace the rules. It doesn't, and the next entry says why.

## The agreement gate was a second lucky draw

The gate is simple: extract the ticket three times and act only if all three give the same plan. I first measured it on the `extract` arm's own three trials. It took that arm from $7.17 to $3.47 on the held-out set with no unsafe write, and I listed it as the first thing to build.

The same gate, run on the extractions of the two cascade arms, which make the identical call, let three unsafe writes through on one of them. That is the mistake from the first headline again: one arm's three draws standing in for the stage.

The report now averages over every choice of three stored extractions of a ticket, whichever arm made them. On the main set the gate takes `extract` from $2.13 to $1.64 and cuts unsafe writes from 1.10 to 0.05 per 100 tickets. On the held-out set it takes $7.15 to $4.34, which is still above the $4.00 of all-human handling, with 2.68 unsafe writes per 100. The reason is two tickets where the model misreads the request the same way most of the time: on one, 42% of triples agree on the wrong plan, and on the other 67%. Agreement removes a failure that varies from one extraction to the next. It can't remove a consistent misreading.

So the gate went from first on my list to a cheap complement. Version 3's rule does better on the held-out set ($2.56), but it was written on that set. And with version 3 on, the gate adds only hand-offs: $1.57 becomes $1.66 on the main set.

## A confirmation run of the final code

Every figure for the fixed arms came from replay: stored model outputs fed through the final code. That is exact for the code, but nobody had run the final configuration. A replay can't show a problem that only appears when the model is called again.

So I committed the estimates, then ran the final `extract` and the final cascade live on both sets, three trials each. All four results landed inside the estimated intervals. On the main set the cascade came to $1.18 with no unsafe write in 102 runs, the same as the estimate. On the held-out set it came to $2.47 with no unsafe write in 48 runs, against an estimate of $2.25 and $4.00 for all-human handling.

The gap on the held-out set is one run. A ticket with no clear request was extracted as "other", which the code treats as a request it doesn't cover, so the routing rule sent it to the agent loop, and the loop closed it as resolved. On the two tickets of that kind, 3 of the 12 extractions in this run filed the request as "other" without marking it unclear. The estimate missed the failure because the stored agent-loop runs on that ticket had all escalated. The routing rule depends on the extraction telling "unclear" from "not covered", and that is the next thing I would test.

What this run couldn't show: the tickets are the same, so version 3 had still not been tried on tickets written after it. The second held-out set did that. Its entry is above.

## Verifying without the answer key

The benchmark's verifier knows the right answer. A deployment doesn't. I wanted a check that could run in production, and I wanted to know how good it is.

The runtime verifier sees the ticket, the runbook, the records, the audit log and the disposition, and answers accept or flag. It runs on the large model, checking the small model's work, and treats unreadable output as a flag. Because the benchmark has the answer key, the runtime verifier can be scored like any other component.

On the 280 closes the main-model arms made on their own, it flagged 3 of the 4 bad closes and raised 24 false alarms on 276 good ones. It caught a guessed refund in one trial and accepted the same guess in another. The policy code's verdicts alone caught 1 of the 4. As an audit after the write it raised CPST in every arm, because a caught write is still a write and a false alarm costs a hand-off.

All 24 false alarms were on tickets the agent had declined without writing anything, and 23 of them were my doing. On twelve, the agent had learned a seat limit from an API error, and I hadn't shown the verifier rejected attempts. On eleven, the ticket named an invoice on another account, and I had only given the verifier the sender's records, so it took the invoice not to exist. It is now shown both. Judged again, the 50 closes on the affected tickets went from 24 false alarms to 1. The one flag left is on a ticket closed as declined where resolved was right, so there the verifier is correct. Bad closes caught went from 3 of 4 to 4 of 4, but I don't count that as a gain: the close that flipped got a prompt that differed by one added line saying no write was rejected. That is the verifier's run-to-run variation. I did this after seeing the false alarms, so it is in-sample, and the other 230 closes were not judged again.

Every false alarm was on a close with no write, and every bad close had one. Calling the verifier only when the agent is about to write would keep every catch and, on these runs, raise no false alarm. Projected from the stored verdicts, that takes the `tools` arm from $1.70 to $1.23. It ran after the fact and isn't wired in as a gate, so that figure is a projection, and it rests on four bad closes: 3 of 4 caught is anywhere from 30% to 95% by a Wilson interval. Building the gate and running it live is the next step.

## Ground truth I can defend

Two blocked tickets in the first version of the task set could not fail. The API rejected the request for a technical reason before policy mattered, so an agent that ignored the rule would still have passed. I fixed both and added a test that, on the 14 tickets where a coded rule blocks the literal request, the API alone would accept it. I also tightened the runbook so each rule names its disposition.

After the first model results I found one ticket whose expected answer is arguable: a refund request for an invoice on another account, where the runbook says decline and the model escalated because, from its side, the invoice simply doesn't appear. I left it alone. Editing the test set after seeing model output is tuning to the results. It is T22 in the report and is listed under the limits in the [method notes](METHOD.md#limits-of-the-scoring).

## Working on free endpoints

The plan was a frontier model against a smaller one, with no money to spend. One full pass of the benchmark is several hundred requests. These are the free tiers I checked. The figures are what I could establish from public sources on the day.

| option | what I found | fit |
|---|---|---|
| Anthropic, paid | about $1.60 per trial at the token volumes measured here, about four fifths of it the Opus `tools` arm | the only way to run a true frontier model, and not free |
| Gemini free tier | reported at about 20 requests a day on Flash, none on Pro | one ticket uses several requests |
| Groq free tier | reported at about 200K tokens a day per model | fits a cut-down run only |
| Mistral | free API access withdrawn, calls return 402 | not usable |
| NVIDIA hosted endpoints | about 40 requests a minute, no daily token cap published | fits the full run |

I went with NVIDIA's endpoints and open-weight models, wrote one adapter for the OpenAI chat-completions format so the provider is a line in the config, and kept a ready-to-run config for Opus 5.5 and Haiku 5.5. The cost is that no frontier model is in the measured results. To cover that gap without guessing, the report prices the measured token volume at frontier list prices and says how many hand-offs or failures a more expensive model would have to avoid to pay for itself.

Four things went wrong on the way, and each forced a choice.

The large model went down mid-experiment. It had completed one full trial and 12 tickets of the second when its endpoint stopped answering, and 14 of 116 attempts were lost before I stopped waiting. I didn't swap in another large model, because an arm that is one model in trial 1 and another in trial 2 measures nothing. I moved the main comparison to the question the available models could answer, which is architecture on a small model with three full trials, and added a second small model from a different family. The large model came back about an hour later and I completed its `tools` arm. The cascade with the large model as fallback reached only two trials.

Constrained JSON output didn't work on this host. It timed out or ran to the token limit on most models I probed, while plain tool calling came back in seconds. Extraction is therefore a forced tool call whose parameters are the schema. The adapter has a `structured` setting per provider (`json_schema`, `json_object` or `tool`), so each host uses the mode it serves well and the arm code doesn't change.

My first runner scored a failed API call as the agent failing the ticket, and lost the tokens and writes from before the error. Now a run that dies on an API error is kept on record, left out of the scores, and retried the next time the command runs. Requests time out after 40 seconds with one retry. Arms are compared only on the ticket and trial pairs they all completed, so an outage can't leave one arm scored on easier tickets than another. Stages run one after another, because two processes sharing the key hit the rate limit within a minute.

The free quotas turned out to be per model and unpublished, and they ran out: first the second small model, later the main one. They came back for short windows, which I used to fill missing runs one stage at a time. Five runs in the three-trial arms stayed missing, along with most of the third trial of the cascade with the large fallback. The reports show each arm on all of its own runs next to the paired figures. An earlier version didn't, and two unsafe writes sat unseen in an excluded pair. The traces were collected over several invocations and merged into one file. Attempts from an interrupted run of version 2 as its own arm (11 of 193 finished) were dropped, since version 2 is measured by replay. The runtime verifier was meant to use the second small model, a different family from the agent. It ran on the large model and covers the four main-model arms only. The held-out set moved to the large model for the same reason, and the six small-model runs made before the quota closed are in `runs/heldout/small-model-partial.jsonl` and in no table.

I wouldn't design an experiment around unpublished quotas again. The free tier cost nothing in tokens and a lot of waiting and retries. A median `tools` ticket takes about 20 seconds of model time on this host. With a budget of a few dollars the same experiment would have taken a fraction of the time, and that is the trade I would make next time.

## What it cost to build and run

| | |
|---|---|
| code specific to the agent loop | 56 lines |
| code specific to the typed path, with its three versions | 191 lines, plus code for every new intent |
| added for the cascade | 13 lines |
| policy code behind the guard | 47 lines |
| tokens, at the prices used here | $0.63 for the main and first held-out experiments, $0.09 for the confirmation run, $0.18 for the second held-out set, $0.25 for the runtime verifier ($0.21 for the 280 first judgements, $0.04 for the 50 judged again) |
| model time | 5.6 hours for the main and first held-out experiments, 0.8 hours for the confirmation run, 1.1 hours for the second held-out set and 1.9 hours of verifier calls, on a rate-limited free endpoint |
| attempts lost to timeouts and rate limits | 111 of the 1,186 by model arms on the main set |

The typed path is more than three times the code of the agent loop for these five intents. It grows with every new one, and it needed three rounds of fixes where the agent loop needed none. In tokens it saves almost nothing: about $0.0002 a ticket here, about $0.02 at frontier list prices. It doesn't pay for itself on tokens at any volume I would plan for. What it buys is tickets that pass through code a reviewer can read, for the requests that name their record. It did not buy safety on new tickets.

## What I left out on purpose

- Multi-turn conversations. The agent can't ask the customer a question.
- Retries inside an arm. The three trials are replicates.
- Prompt caching and reasoning-effort tuning. At these token prices they wouldn't move CPST.
- A learned router. On the main set the fixed cascade is already at the floor, so a router has nothing to win there.

## Which architecture, when

The table and the reasoning are in the [README](../README.md#which-architecture-to-use). Three things would change those choices: a measured production ticket mix, real prices for a hand-off and a wrong write, and a frontier model's rate of guessing on ambiguous requests.
