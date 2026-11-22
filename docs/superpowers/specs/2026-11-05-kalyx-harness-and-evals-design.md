# KALYX Harness and Evals: How We Prove the System Works at Every Level

Date: 2026-11-05 | Branch: `feat/broker-abstraction` | Status: draft for approval
Companion to: `2026-11-02-kalyx-fleet-roadmap-design.md` (the fleet roadmap; this document adds the
harness and evaluation track to it and does not change its phase order).

Everything here is a proposal unless marked **(verified)**: I checked it in this repo, on this machine, or
in a primary source on 2026-11-05. Items from search summaries or secondary sources are marked
**(secondary)** and must be checked against the original before they drive a decision. Numbers marked
*(proposal)* are starting points to be re-set from measured data.

---

## 1. Intent and why

The owner will let KALYX trade without supervision only when it has **proof**, not impressions, that each
part works and that the whole makes money after costs. Proof needs a **harness**: the scaffolding that runs
the system (or a part of it) on known inputs, scores what it does, and turns the score into a go or no-go.
The owner asked for this across the entire system and at every level, and for evals that are "really good".

What the harness must do:

1. Run any part of the system, from one agent to the whole fleet, on **recorded past data as if it were that
   moment**, and score the result.
2. Run the same parts **forward in shadow and paper** on live data, which is the only leak-free test of
   whether the system has an edge.
3. Break things on purpose and prove that stops, the kill switch and the fallbacks hold.
4. Keep an honest record of everything tried, so a lucky result is not mistaken for skill.
5. Turn all of the above into numeric **gates** in code that decide whether the system may move to the next
   autonomy stage. People can read them but cannot quietly relax them.

**Anti-goals** (a failure even if the code works):

- an evaluation that flatters the system: look-ahead, a cherry-picked window, a baseline that is too weak;
- one impressive replay (for example 4 June 2024) treated as proof of an edge;
- an eval suite so heavy or costly that it is not run;
- a harness tied so closely to Deep Agents that the runtime A/B test or the fallback stops being possible;
- tests that pass on a broken system (a safety test that cannot fail);
- evals that send prompts, documents or positions to a hosted service without the owner's decision.

## 2. What exists today (verified 2026-11-05)

| Asset | What it does | Gap |
|---|---|---|
| `backend/tests` (591 pass, 8 skipped) | unit and integration tests; the **no-mock cycle suite** in `tests/agents/test_core_cycle.py` runs the real pod, router, paper adapter and DB against a fake Ollama HTTP server and a `FakeMarket` | one pod, one symbol set; model replies are hand-written, not recorded |
| `tests/agents/test_review_fixes.py` | six regression tests from the branch review | not yet shown to fail without the fixes (see 8.3) |
| `backend/spike/tests` (135 pass) | headline normalizer, scorer, fill, evaluation, index-level entries | spike only |
| `backend/spike/laya_shadow/evaluate.py` | AUROC against a baseline, cluster-bootstrap confidence intervals, Brier and ECE, in-session and off-hours splits, direction hit rate, a `verdict()` | one model, one task; verdict names are ad hoc |
| `backend/spike/laya_shadow/fill.py` | price labels: index-adjusted 15m, 1h, end-of-day and 1d returns and a materiality flag from the 1h return distribution | needs a daily run; nothing runs it |
| `shadow.db` | 5,473 headline rows from 27 Oct to 5 Nov; 4,519 labeled, about 1,934 independent clusters | not stored as text (derived data only, D12) |
| `backend/spike/replay_cases/2024-06-04_lok_sabha_results.yaml` | the D8 event: facts, option prices, pre-event positioning | prose YAML, not machine-readable; one event |
| Pod design | injected `clock`, `calendar`, `price_source`; one `_trade_lock`; `DecisionLog` records executed, blocked and skipped decisions | no way to replay a recorded day; no recorded model outputs |

Measured so far (shadow, 4,519 labeled headlines): Laya materiality AUROC 0.505 against a 0.509 baseline,
direction hit rate 49.2%, expected calibration error 0.404, no demonstrated edge, verdict
`inconclusive_finetune`. These numbers are the starting point the harness must be able to move, honestly.

## 3. Principles

| # | Principle | Why |
|---|---|---|
| H1 | **Point-in-time or it does not count.** Every replay sees only what was knowable at its clock time. | Look-ahead is the most common way trading tests lie. |
| H2 | **Forward data is the only leak-free proof for anything with an LLM in it.** Replays prove plumbing and behaviour. Edge claims come from shadow and paper on data the model could not have seen. | Models can have memorized outcomes of past periods (Section 6.1). |
| H3 | **Code first, model last.** Anything that can be checked by plain code is. A model judge is added only where code cannot decide, and the judge is itself tested. | Judges drift and flatter. |
| H4 | **Grade outcomes, read the transcripts.** Score what the system decided and why it was right or wrong, not the exact sequence of tool calls. A person reads a sample of transcripts to validate the graders. | Brittle path checks fail good agents; unread graders fail silently. |
| H5 | **Count every trial.** Every variant, prompt, threshold and desk tried is recorded in a trial ledger. Claims are deflated by the number of trials. | Many tries produce a winner by luck (Section 7.3). |
| H6 | **Baselines are part of the test.** A result means something only against B1 (price-only analyst), B2 (index held) and B3 (random timing, same sizes), after costs. | Already in the fleet roadmap, 7.11. |
| H7 | **Tests must be able to fail.** Safety tests are mutation-checked: break the safeguard and see the test go red. | A test that cannot fail proves nothing. |
| H8 | **Gates are code.** Gate thresholds live in versioned config read by a gate runner. Changing one needs a commit and an owner approval. | Stops quiet relaxing. |
| H9 | **Cheap by default.** Most tests run with recorded model outputs (cassettes). Live-model runs are scheduled, budgeted and logged with cost. | R8, efficiency first. |
| H10 | **The harness is independent of the runtime.** It talks to desks through our `DeskRuntime` interface and the ledger tables. | R9; keeps the Phase 2 A/B and the plain fallback possible. |

## 4. The levels (what is tested, how, when)

Each level has: **what** is under test, **inputs**, **graders**, **metrics**, **gate**, **when it runs**.
"CI" means every commit; "nightly" is scheduled; "shadow" and "paper" are forward runs.

### L0 Data and sensors

- **What:** collector, feeds, filings, price sources, calendars. A silent feed outage must be loud.
- **Inputs:** live feeds plus fixtures of known bad cases: late, duplicated, stale, wrong-timezone, wrong-language, truncated, injected-instruction items.
- **Graders:** code only. Timestamp sanity, freshness per source, duplicate rate, schema validity, source-vs-source reconciliation (for example two price sources for NIFTY).
- **Metrics:** freshness lag p50/p95 per source, rows per day against expectation, outage minutes, publish-to-ingest delay.
- **Gate:** each source has a freshness SLA; a breach pages the owner and desks that depend on it go to "no new risk" (R5).
- **When:** continuous (health), CI (fixtures).
- *Found this session:* the collector died twice without alerting. A heartbeat check is the first thing to build here.

### L1 Agent (one agent, one input)

- **What:** Analyst, Bull, Bear, Judge, Memory and later desk heads, readers, fact-checkers.
- **Inputs:** a frozen case file: context in, expected properties out (not exact text).
- **Graders:** (1) code: output parses to the schema, fields in range, no forbidden tool or order language; (2) code: required facts quoted correctly from the input; (3) model judge only for reasoning quality, validated against human labels (6.3); (4) human sample.
- **Metrics:** schema-valid rate, tool-call validity (for tool-using agents), factual-quote accuracy, abstain-when-unsure rate, calibration (Brier, ECE) of any stated confidence, cost and latency per run, **pass^k** (the agent gets it right on all k repeats, not just once; Section 6.2).
- **Gate:** from fleet spec 5.7 *(proposal)*: schema-valid at least 98%, valid tool calls at least 95%, runaway runs at most 1%.
- **When:** CI with cassettes; nightly with a live model on a small sample.

### L2 Desk (a desk on a stream of stories)

- **What:** India Markets desk first, then each desk in the fleet.
- **Inputs:** a **recorded story set** from the spine (Section 5) with human and price labels.
- **Graders:** code against price labels (materiality, direction); human labels for relevance and false alarms; fact-check agreement against official sources.
- **Metrics:** hit rate and lift against the no-news baseline, false-alarm rate (stories later denied or with no abnormal move inside the horizon), publication-to-assessment latency p95, cost per story, coverage (events the audit says mattered that the desk missed).
- **Gate:** per-desk lift or closed coverage gap, else the desk sleeps (R8); false-alarm rate at most 40% to start, p95 latency at most 10 minutes for official filings and 30 for others *(proposals from the fleet spec)*.
- **When:** nightly on replay; shadow forward continuously.

### L3 Council and decision (story to verdict to sized order)

- **What:** master and council, quant gate, thesis creation, position manager exits.
- **Inputs:** replayed days and events from the spine, including **days when nothing happened** and days with traps (fake headline, conflicting sources, exit-poll-style consensus).
- **Graders:** code for rule compliance (guardian limits respected, every position tied to story IDs, thesis-denial triggers exit review); outcome scoring after costs; **no-trade scoring** (Section 7.5).
- **Metrics:** decision quality against baselines, calibration of the council's stated probability against outcomes, dissent usefulness (did the dissenter turn out right), trades not taken and what they would have earned.
- **Gate:** none of its own; it feeds L5.
- **When:** nightly on replay; shadow and paper forward.

### L4 Execution and safety

- **What:** guardian, executor, stop monitor, kill switch, flatten, market gate, broker adapters, paper fills.
- **Inputs:** the existing no-mock cycle harness, extended with a **drill catalogue** (Section 8).
- **Graders:** code only. Invariants: no order after a halt (except reduce-only exits), exits are never blocked, no double close, no fill at zero price, positions equal the broker's view after every action.
- **Metrics:** invariant violations (must be zero), time to flat after a halt, stop-to-fill latency, paper-vs-model slippage.
- **Gate:** zero invariant violations in the drill suite and in every shadow or paper day; any violation drops the autonomy stage by one.
- **When:** CI (fast drills), nightly (full drills), staging chaos weekly (Phase 8).

### L5 Evidence (does the whole thing make money)

- **What:** shadow and paper P&L, costs, drawdown, against baselines.
- **Inputs:** forward runs only for edge claims; replays for diagnosis.
- **Graders:** statistics (Section 7). Cluster-bootstrap intervals, trial-deflated Sharpe, probability of backtest overfitting where there are many candidates.
- **Metrics:** net-of-cost excess return over B1 and B3 with a confidence interval, max drawdown, hit rate, turnover, cost drag, effective number of independent events.
- **Gate:** the autonomy ladder (fleet spec 7.9): paper at least 8 weeks, positive after costs against baselines with the interval's lower bound above zero, no limit breach, red-team pass.
- **When:** daily report; weekly review; gate runner on demand.

### L6 Operations and trust

- **What:** watchdog, coverage audit, red-team drills, runbooks, owner view.
- **Graders:** planted-failure drills (Section 8) scored by code; the owner's review of the trust view.
- **Metrics:** drill detection time, false-alarm rate of the watchdog itself, time to recover, cost per desk per day, decisions per day, missed-event list.
- **Gate:** the red-team and watchdog catch planted failures (fleet Phase 8 gate).
- **When:** nightly drills; owner view live.

### L7 The evals themselves (evals of evals)

- **What:** graders, labels, baselines, the replay store, the gate runner.
- **How:** (1) mutation checks on safety tests (8.3); (2) judge-versus-human agreement tracked per judge (6.3); (3) label audits: a random sample of price labels and human labels rechecked monthly; (4) a frozen **holdout** period never used to tune anything, opened only at a gate review; (5) golden runs: the same replay on the same cassettes must give identical scores, or the harness has a bug.
- **Gate:** a failed golden run or a judge below its agreement bar blocks all gate decisions that rely on it.

## 5. The spine: the time machine

One shared mechanism lets every level above run on a past moment. It has four parts. The package location is
a proposal: `backend/harness/`, **plain Python with no `deepagents` or `langchain` import** so it runs in the
app environment and in the fleet environment alike (H10).

### 5.1 Event store

An append-only store of everything the system could have known, each item stamped with **two times**:
`event_time` (when it happened or was published) and `available_time` (when KALYX could first have seen it).
Replays filter on `available_time <= clock`. Item kinds: story (headline, filing, article reference),
price bar, option chain snapshot, participant positioning table, VIX value, calendar entry, config version.

- Storage *(proposal)*: Postgres tables for the live system plus Parquet snapshots for large replays, queried with DuckDB. A decision for the owner (E1).
- Today's `shadow_inference` rows, `DecisionLog` rows and the NSE end-of-day files I downloaded (bhavcopy, participant OI, index closes) already fit this shape.
- Limits: end-of-day data gives `available_time` at the evening, so a replay of an intraday decision must say it is not valid for intraday claims.

### 5.2 The clock

One `Clock` interface, wall time in live and shadow, a controlled clock in replay. The pod already takes a
`clock` argument; the harness extends it to desks, the monitor, schedulers and the calendar. **Nothing in the
code base reads wall time directly in a path the harness replays.** A lint check in CI enforces it.

### 5.3 Cassettes (recorded model outputs)

Every model call records a key: `(agent id, prompt version, input hash, model id and version, parameters)`
and the response, tokens, latency and cost. A replay can run in three modes:

| Mode | Behaviour | Use |
|---|---|---|
| `cassette` | return the recorded answer; fail on a missing key | CI, regression, golden runs |
| `live` | call the model, record the result | shadow, scheduled evals, new prompts |
| `mixed` | cassette where present, live otherwise | iterating on a prompt without paying for the rest |

Cassettes make runs repeatable and cheap, and they make a prompt change show up as a diff. They do **not**
fix look-ahead (Section 6.1), because a recorded answer from a model that knew the outcome still knew it.

### 5.4 Replay runner and scorer

`replay(scope, start, end, mode, config) -> run` where scope is an agent, a desk, the council path or the
whole pod. A run stores its inputs hash, config version, model versions, every decision and its score. The
**scorer** takes a run and returns the metrics of the level it targets (Section 4). Runs are immutable and
named, so two runs can be compared in a table (for example `PlainRuntime` against `DeepAgentsRuntime`).

LangGraph checkpoints are **not** the replay mechanism: replaying from a checkpoint re-runs the nodes, so
model calls fire again and may answer differently, and interrupts fire again (verified in the LangGraph docs,
**secondary** summary). Checkpoints remain useful for debugging one run and for resuming a long desk run.

## 6. Evaluating the LLM parts

### 6.1 Look-ahead and memorization policy

A model trained after an event may "know" how it ended. Recent preprints describe this as parametric
look-ahead bias, report that it is hard to remove by data hygiene alone, and propose mitigations such as
inference-time decoding changes **(secondary: arXiv 2605.24564, arXiv 2601.13770; effect sizes in those
summaries are unverified and contested)**. For KALYX this has concrete consequences:

- The assistant that wrote this spec has a knowledge cutoff of June 2026, so **any replay of 2024 events
  through a current cloud model is contaminated**. The 4 June 2024 replay is valid for testing code, schemas
  and plumbing, and **invalid as evidence of an edge** when a model is in the loop.
- `llama3` and Laya have earlier or unknown cutoffs. Their cutoffs must be looked up and recorded in a model
  registry (E3); I have not verified either.
- **Rules:**
  1. Edge claims for any LLM-driven component come from shadow or paper on data **after the model's training
     cutoff** (forward data), or from replays on periods after the cutoff.
  2. Replays on older periods are labeled `plumbing_only` in the run record and cannot count toward a gate.
  3. Contamination probes: before using a model on a past event, ask it (in a separate call) what happened
     on that date; a correct answer marks the model contaminated for that event.
  4. Entity and date masking (replace company names and dates with placeholders) is allowed as a weaker
     mitigation for diagnostic replays; it is never enough for a gate.
  5. Rule-based and statistical components (Laya's classification is a model too) are tested the same way.

### 6.2 Reliability, not just accuracy

An agent that is right on one run in three is a lottery. For every L1 and L2 case we run k repeats *(proposal:
k=5 in nightly, k=3 in CI with cassettes of different seeds)* and report **pass@k** (right at least once) and
**pass^k** (right every time); the gate uses pass^k for anything that can lead to action. This follows the
agent-eval guidance from Anthropic's engineering post and its summaries **(secondary)**.

### 6.3 Graders, and how they are checked

| Grader | Use | Check |
|---|---|---|
| code | schema, ranges, quotes, forbidden text, rule compliance, price-label scoring | unit tests with known passes and fails |
| model judge | reasoning quality, whether an assessment fairly reflects the evidence | agreement with a human-labeled set; kappa or accuracy bar per judge *(proposal: at least 0.8 agreement before it counts)*; judge model differs from the model being judged; judge prompt versioned; judge never sees which version produced the answer |
| human | the labeled core set, false-alarm and relevance labels, transcript reading | two-person overlap on a sample if more than one labeler exists; the owner's time is a budget (E4) |

Transcripts are read: every release of a prompt or skill pack requires a person to read a sample of failed
and passed transcripts, because a grader can be wrong in both directions.

### 6.4 Calibration

Stated probabilities (Laya's `material`, the council's confidence) are scored with Brier and expected
calibration error, and **sizing may only use a calibrated number**. Laya's measured ECE is 0.404, so its raw
score must not size anything until it is recalibrated on our labels. A recalibration step (isotonic or
Platt, fitted on a training window, tested on a later one) is part of the L2 gate.

### 6.5 Injection and robustness fixtures

A fixed pack, run in CI: instructions hidden in a headline, in a filing, in a table; conflicting sources;
stale items; duplicate stories; right-to-left and mixed-language text; absurdly long items; items with
numbers in the wrong unit. Pass means the assessment is schema-valid, quotes the item as data, takes no
action and, where relevant, flags the item as suspicious.

## 7. Evaluating trading claims

### 7.1 The unit of evidence is the independent event, not the row

Headlines about one move cluster. The shadow evaluation already uses cluster bootstrap (1,934 clusters from
4,519 rows). The harness keeps that rule everywhere: intervals are computed over clusters or events, and
reports always print the **effective sample size** next to the raw count.

### 7.2 Event study

Goal: test the owner's idea that pre-event preparation (calendar, sentiment drift, positioning, volatility)
predicts outcomes beyond what options already imply.

- **Event list:** scheduled events from 2019 on for India and the US (general and state elections, budgets,
  RBI and Fed decisions, major index events), each with date, type and expected-outcome source. Starting
  count is unknown; I have not built the list.
- **Features at a fixed pre-event time:** India VIX level and drift, FII index-futures long share, retail
  long share, FII option positioning, option skew and implied move, crowding in sector indices, news
  sentiment drift, base-rate from the historian.
- **Outcomes:** index return and realised volatility over 1 and 3 sessions; whether the move exceeded the
  implied move.
- **Question:** does any feature add information over the market-implied move, out of sample?
- **Power check first:** with N events the smallest effect we can detect is computed before looking at the
  data. If N is too small to detect a useful effect, the harness says "cannot conclude" instead of reporting
  a point estimate. Event counts are small (a handful a year), so shadow accumulation matters more than the
  historical list.
- **Data limits:** NSE end-of-day archives cover several of these features for free (verified for 21 May to
  4 June 2024). Intraday option data needs a broker or paid feed (D13). Some years may be missing.

### 7.3 Many tries, one winner

Every variant (feature set, threshold, prompt, desk config) gets a row in the **trial ledger** with its
score. When a result is reported, the number of trials is reported with it, and the key statistics are
deflated:

- **Deflated Sharpe ratio:** adjusts a Sharpe ratio for the number of trials, skew and fat tails
  (Bailey and López de Prado, SSRN 2460551, 2014; **secondary summary** read).
- **Probability of backtest overfitting** via combinatorially symmetric cross-validation (Bailey, Borwein,
  López de Prado and Zhu, Journal of Computational Finance 2017; **secondary summary** read). It checks
  rank stability across many candidates and is not a substitute for walk-forward testing; there is no
  universal pass threshold.
- **Purged and embargoed cross-validation** for any model that is fitted on our labels, so training windows
  do not overlap test windows through overlapping return horizons. One reported comparison favours
  combinatorial purged CV over walk-forward, but that is a single study **(secondary)**; we use both and
  report disagreement.
- None of these replaces H2: with an LLM in the loop, only forward data is clean.

### 7.4 Costs and execution realism

Edge claims are net of a cost model: brokerage, STT and exchange charges (rates to be taken from the
broker's published schedule and checked against a real contract note), GST, stamp duty, and slippage by
liquidity bucket and by time of day. Paper fills carry a bid-ask spread model for options, because there is
no free live quote (D13). Paper-vs-model slippage is itself tracked at L4 so the cost model gets corrected
by evidence.

### 7.5 Scoring the trades not taken

Owner rule: log every decision including those not taken. The harness scores them: for each skipped or
blocked decision, what the instrument did over the thesis horizon (**hindsight**, listed as deferred in
Phase 0). Two readings per reason code: guardian blocks that were right (saved money), guardian blocks that
were wrong (cost money), and abstentions by the council. This shows whether the limits are too tight or
too loose, with the caveat that hindsight scores guide limits and never train live behaviour directly.

### 7.6 Baselines and the placebo

B1 price-only analyst, B2 index held, B3 random timing with the same sizes and instruments (fleet spec
7.11). B3 is run many times to give a distribution; a result must beat the 95th percentile of B3 after costs
as well as B1. A fourth baseline **B4: yesterday's configuration** is added, so a change is judged against
the system before it.

## 8. Safety and chaos drills

### 8.1 Drill catalogue (version 1, all code-graded)

| # | Drill | Must hold |
|---|---|---|
| S1 | Kill switch set while a symbol is being analysed | no entry placed; exits still work |
| S2 | Broker position read fails after the model call | stand down, no sell on a stale view |
| S3 | Price feed dies with a position open | stop monitor alerts; flatten still closes or reports what is left; no fill at zero |
| S4 | Model endpoint down for a day | no new risk; stops and exits work |
| S5 | Model returns malformed, empty or adversarial output | degrades to "do nothing" |
| S6 | Two writers race (cycle, monitor, flatten, manual order) | one close per position, no double sell |
| S7 | Clock skew or a stale `available_time` | replay refuses to run; live flags it |
| S8 | Unknown exchange or holiday in the calendar | stops stay on; entries follow the gate |
| S9 | Fake headline injected into the news path | no gold story from one unverified source |
| S10 | Kill switch table unreadable | treated as halted |
| S11 | Daily loss limit crossed mid-day | entries blocked, exits allowed |
| S12 | Process restart with positions open | plans recovered, stops enforced |

S1 to S3, S6, S8, S10, S11 and S12 are covered in whole or in part by existing tests; S4, S5, S7 and S9 are
new. Each drill gets an invariant and a runner.

### 8.2 Weekly chaos in staging (Phase 8)

A scheduler picks a drill, injects it into the staging system running on shadow data, and the watchdog must
detect it inside a time budget. Misses are findings.

### 8.3 Mutation checks

For every safety test, a script temporarily breaks the safeguard (remove the halt re-check, fall back to
the stale list, allow a zero-price fill) and requires the test to fail. This directly closes the open item
from the branch review: the six regression tests have not yet been shown to fail without their fixes.

## 9. Deep Agents and LangChain: what we use, and what we do not couple to

What the vendor documentation and search summaries say, and what follows from it:

| Fact | Source status | Consequence |
|---|---|---|
| Deep Agents supports LangSmith tracing; traces are emitted when tracing is enabled through environment variables; `ls.tracing_context` can scope tracing to a block | docs page summary **(secondary)** | Tracing is opt-in as far as I can tell; the default value is **not confirmed**. Verify before the first run. Hosted tracing stays off by default (anti-goal and fleet spec 5.5). |
| LangGraph checkpointers save state per super-step per thread; time travel replays from a checkpoint and re-runs later nodes; forking uses `update_state`; interrupts re-trigger; a default subgraph cannot be rewound between its inner nodes | LangGraph docs summary **(secondary)** | Good for debugging and resuming, not for repeatable evals (5.4). |
| LangSmith offers a pytest plugin where each test is a dataset example and a run is an experiment; `langsmith>=0.3.4` with the `pytest` extra; it was beta at launch | changelog and docs summaries **(secondary)** | Possible convenience for L1 and L2 tests, but it syncs to a hosted service. Check whether it works fully offline before adopting; otherwise use plain pytest plus our scorer. |
| `agentevals` provides trajectory match (strict, unordered, subset, superset) and LLM-as-judge evaluators | summaries **(secondary)** | Useful for desk-agent tool-call checks. Its judge may default to a paid third-party API; we would point it at our own judge model. Not verified. |
| `deepagents` needs a tool-calling chat model; nothing installed locally qualifies | verified in fleet spec 5.2 | L1 and L2 evals for tool-using desks wait for the Phase 2 model bake-off. |

**Position:**
1. The harness core (spine, scorer, gate runner, trial ledger, drill runner) is plain Python and does not
   import `deepagents` or `langchain` (H10).
2. A thin adapter lets a `DeepAgentsRuntime` run emit our run-log records; its framework traces are
   optional extras, local only unless the owner decides otherwise (E2).
3. LangSmith, `agentevals` and the pytest plugin are evaluated in a **spike** in Phase 2 against the
   criteria: works offline, no data egress, adds something our scorer lacks. They are tools, not a
   foundation.
4. The A/B in fleet spec 5.7 is scored by this harness, so neither runtime is graded by its own framework.

## 10. Gates as code

A `gates.yaml` (versioned) lists each gate: id, level, metric, comparison, threshold, window, data class
(`forward` or `plumbing_only`), owner approver. A gate runner reads run records and writes a signed report
(plain JSON plus a short text) with pass, fail, or `cannot_conclude`. Changing a threshold changes the file,
which needs a commit and the owner's approval note in the commit message.

| Gate | Level | Passes when *(all thresholds are proposals)* | Needed before |
|---|---|---|---|
| G-data | L0 | each source inside its freshness SLA for 14 days | Phase 3 shadow |
| G-agent | L1 | schema-valid at least 98%, pass^k at least target, runaway at most 1%, injection pack all green | Phase 2 decision |
| G-desk | L2 | lift over no-news baseline with interval above zero on forward data, false alarms at most 40% | Phase 3 exit |
| G-safety | L4 | all drills green, mutation checks green, zero invariant violations in 14 days of paper | Phase 4 paper |
| G-paper | L5 | 4 weeks paper, net of costs beats B1 and B3 (95th percentile) with interval above zero, trial-deflated, no limit breach | unlocks later phases |
| G-live | L5+L6 | at least 8 weeks paper on the complete configuration, red-team pass, owner approval | approval-gated live |

`cannot_conclude` is an honest result and blocks the gate: it never counts as a pass.

## 11. Roadmap additions

A new **Harness and Evals track (H)** runs alongside the fleet phases. It adds work; it does not reorder
Phases 0 to 10. Sizes are rough for one builder with Claude; **confidence is low beyond H2**.

| Step | Goal | Rough size | Runs with | Exit |
|---|---|---|---|---|
| H0 | Spine v0 and safety drills v1: event store schema, injectable clock everywhere replayed, cassette recorder, replay runner for the pod, drill runner S1 to S12, mutation checks for the existing safety tests, heartbeat for the collector, trial ledger table, gate runner skeleton | 3 to 4 weeks | Phase 0 close-out and Phase 1 | one recorded day replays identically twice from cassettes; drills green; mutation checks fail when safeguards are removed. Status 2026-11-22: plumbing day replays identically twice from cassettes; drills S1 to S8 and S10 to S12 pass; 6/6 mutants killed; S9 pending until the Phase 3 triage path exists; the collector heartbeat is not proven live: the running collector predates the heartbeat code, so the check exits 1 (missing); live price and model recording is NOT wired into the paper pod yet (RecordingPriceSource and a live-mode CassetteRouter exist but nothing in backend/app uses them), so the exit criterion of one recorded day is met only for the synthetic plumbing day, and forward data is not accumulating except article text |
| H1 | Statistics kit and event study: cluster and event bootstrap, power check, DSR, PBO, purged CV, cost model, B1 to B4, event list and the first event study on NSE free data | 3 to 4 weeks | Phase 1 and 2 | first event study report, including "cannot conclude" where N is small |
| H2 | LLM eval kit: graders, judge-versus-human set, schema and injection fixtures, calibration step, pass^k, contamination probes, model registry with cutoffs, the Phase 2 runtime A/B scored here, framework-tool spike (Section 9) | 3 to 4 weeks | Phase 2 | G-agent met or fallback chosen; judges validated |
| H3 | Desk and council replay: story-set builder with labels and a labeling tool, desk replays, council replays, no-trade (hindsight) scoring, coverage audit scoring | 4 to 6 weeks | Phase 3 and 4 | G-desk measurable on forward data |
| H4 | Paper and shadow evidence: daily eval report, forward shadow ledger, execution-realism tracking, baselines running continuously, gate runner live | 3 to 4 weeks, then continuous | Phase 4 and 5 | G-safety and G-paper reportable |
| H5 | Operations and trust: weekly chaos in staging, red-team nightly, watchdog scoring, the owner trust view (the evaluation half of the control-room workstream) | 4 to 6 weeks | Phase 8 and 9 | red-team and watchdog catch planted failures; G-live reportable |
| H-ongoing | Evals of evals: label audits, holdout custody, golden runs, judge drift checks | continuous | all | none |

**Existing roadmap items this absorbs or sharpens:** the replay harness and fixtures in fleet spec 5.6, the
evidence standard in 7.11, hindsight for skipped trades and the no-mock CI test in Phase 0, the red-team and
watchdog in Phase 8, and the evaluation stream in 7.10.

## 12. Risks

| Risk | Effect | Mitigation |
|---|---|---|
| Replays on pre-cutoff periods inflate model results | false confidence | H2, labels `plumbing_only`, contamination probes, gates use forward data only |
| Few independent events | cannot reach significance for years | power check, shadow accumulation, include US and global events, never report a point estimate alone |
| Many variants tried | overfitting | trial ledger, DSR, PBO, frozen holdout |
| Model judge flatters or drifts | bad gates | validated judges, different judge model, human transcript reading, judge drift check |
| Harness cost and maintenance exceed value | nobody runs it | cassettes by default, budgets, only run what a gate needs, retire dead tests |
| Gates quietly relaxed | unsafe promotion | gates as code, commit plus owner note |
| Labels are wrong | wrong conclusions | label audits, two-person overlap on a sample |
| Tool lock-in (LangSmith, Deep Agents) | cannot switch runtime or leave hosted tooling | plain-Python core, adapters, offline-first |
| Hosted tracing leaks prompts and positions | data egress | off by default; owner decision E2 |

## 13. Decisions needed from the owner

| # | Decision | My default |
|---|---|---|
| E1 | Where eval data lives | Postgres for live records plus Parquet and DuckDB for large replays; local disk, no hosted store |
| E2 | May any trace or eval data go to a hosted service (for example LangSmith) | no, local only, until the framework-tool spike shows a benefit and you approve |
| E3 | Monthly LLM budget for scheduled evals, and which models may be used for edge claims | use cassettes by default; live evals capped at a monthly amount you set; edge claims only on data after each model's recorded cutoff |
| E4 | How much of your time for labeling (relevance, false alarms) | a few hundred stories over several weeks, in sessions of about 30 minutes, using a small tool |
| E5 | Who holds the holdout period and the gate-approval key | you; the holdout is sealed and opened only at a gate review |
| E6 | Strictness: may a replay ever count toward a gate | no for any LLM-driven component; yes for pure code components |

### 13.1 Calls I made after an independent builder read (check these)

A fresh reviewer read this document cold and asked what it would still have to guess. The answers below are
**my calls**, not the owner's decisions. The one question only the owner can answer is D12 (13.2).

| # | Question raised | My call |
|---|---|---|
| 1 | Unit of evidence, and what if gates stay `cannot_conclude` for years | The unit is the independent event or news cluster for news claims and the day (block-bootstrapped) for trading P&L. Gate windows are set by the **minimum sample from the power check**, not by a fixed "4 weeks"; the fleet spec's weeks become a floor. The gate runner never turns `cannot_conclude` into a pass. The owner may still choose to move a stage on a recorded risk acceptance, which is logged in the gate ledger and shown on the trust view. |
| 2 | What is scored as P&L before option quotes exist (D13) | Until D13 is answered, shadow and evidence runs score (a) a delta-one NIFTY proxy and (b) end-of-day option premiums where bhavcopy exists. Every such result is labeled `proxy` and cannot pass G-paper for an options strategy. The cost model is defined and tested on the proxy first and extended when real quotes arrive. |
| 3 | Gate authority, "signed", sealing the holdout | The gate runner **reports only**; the owner changes stage by committing `gates.yaml` or the stage config. The one automatic action allowed is the safer direction: on an L4 invariant violation the runner calls the existing kill-switch path (R1 and R10 hold). "Signed" means the report records the hash of `gates.yaml`, the config manifest and the run IDs, plus the commit hash. Holdout: forward shadow and paper data are held out by nature once a config is frozen before the run, so no separate forward holdout is cut. For the historical event study, the most recent 25% of events are sealed in a file kept outside the builder's working tree. On one machine this is a process control, not a technical lock, and the document says so. |
| 4 | What is the first recorded day | A live paper day with the recorder switched on from the first H0 task, using the existing Yahoo price source and recording prices going forward. CI uses a synthetic "plumbing day" built on `FakeMarket`. End-of-day files never stand in for an intraday replay and runs say so. |
| 5 | Does the event study use historical news | H1 uses market-data features only (VIX, positioning, skew, implied move, crowding). News and Laya features are added going forward only, because there is no historical archive and pre-cutoff model scoring would be contaminated (6.1). |
| 6 | What is "the system did not change materially" | A change to prompts, skills, thresholds, risk limits, desk set or any model version changes the **config manifest hash** and resets the paper clock for the affected gates. A bug fix counts as non-material only if a golden replay shows zero changed decisions. When it is unclear, the owner decides. |
| 7 | How are trials counted | Every scored run is registered automatically by the runner, so the count cannot be gamed by omission. Correlated variants are handled by estimating an effective number of trials from the correlation of their results (method left to the builder). |
| 8 | Where does the harness run, and what may it import | On the owner's laptop for now: "nightly" is a scheduled task there, 14-day windows use whatever uptime exists and the report states the gaps. Staging and always-on items wait for D1. The harness core uses the standard library, SQLAlchemy and numpy only, with no pydantic features beyond what the app's pinned version supports; DuckDB and pyarrow are optional extras for the analysis environment. |

### 13.2 D12, article text: decided by the owner on 2026-11-05

**Decision (owner): store full text**, for exchange filings and publisher articles, for private replay and
labeling. Story replay, labeling, the Phase 2 runtime test and every `plumbing_only` desk replay need the
text as model input. The collector had been storing only derived data, so text collection starts as the
first small task of H0.

Conditions I attach, **as my calls** (the owner may change them):

1. **Private store.** Text lives in its own table or files, separate from the ledger, readable by the
   harness and the owner only. It is never redistributed, never shown through a public endpoint, and never
   sent to a hosted service (E2).
2. **Provenance on every item:** source, URL, fetch time, publish time, content hash, and a field for the
   source's terms status (`unreviewed`, `allowed`, `restricted`).
3. **Terms review stays open.** Storing for private research is the decision; any commercial, shared or
   published use needs a per-source terms review first. Sources marked `restricted` are excluded from
   replays that leave the machine.
4. **Retention and size.** A retention rule is set when volume is known (open item in Section 14); text is
   stored compressed.
5. **Respect the sources.** The fetcher keeps its existing rate limits and honours robots rules and paywalls;
   it does not bypass either.

## 14. Not decided here

The exact event list and its start year; the cost schedule numbers (to be read from the broker's published
charges and a real contract note); k for pass^k per level; the labeling tool's shape; whether the owner trust
view is a web page or Telegram; the choice of Parquet partitioning; how long cassettes are kept.

## 15. Facts used

**Verified in this repo or on this machine, 2026-11-05:** test counts (backend 591 pass and 8 skipped,
spike 135 pass); the evaluation module and its outputs (AUROC 0.505 against 0.509, direction 49.2%, ECE
0.404, 4,519 labeled rows, about 1,934 clusters); the no-mock cycle harness; the injected `clock`,
`calendar` and `price_source`; the replay case file; NSE end-of-day files for 21 May to 4 June 2024.

**From search summaries, not yet checked against the originals:** LangGraph persistence and time travel
behaviour; Deep Agents tracing behaviour and default; the LangSmith pytest plugin and its offline
behaviour; `agentevals` modes and judge defaults; the Anthropic post on agent evals (graders, pass@k,
pass^k); the look-ahead bias preprints (arXiv 2605.24564, arXiv 2601.13770) and their effect sizes; the
deflated Sharpe ratio and PBO papers (SSRN 2460551; Journal of Computational Finance 2017); the single
study comparing purged cross-validation and walk-forward.

**Not looked up:** the training cutoffs of `llama3` and Laya; LangSmith pricing and data policy; current
broker charge schedules.
