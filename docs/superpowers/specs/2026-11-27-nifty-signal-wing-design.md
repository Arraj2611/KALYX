# NIFTY options signal wing

Date: 2026-11-27 | Branch: `feat/broker-abstraction` | Status: approved by the owner on 2026-11-27

Labels used below: **Owner** = decided by the owner. **Call** = my proposal, change it if wrong.
**Verified** = observed on 2026-11-27 (live Groww check or code read).

## 1. Intent and why

The owner wants to see results from the system on the live market: a complete, usable signal that can later be
passed to an executor, and that is produced and recorded even when no paper order happens. The signal wing runs on
its own, without the pod, the desks or an executor, and is the first working form of the fleet's decision loop.

Example of the output (made-up numbers):

```
SIGNAL 20261127-1035-01  published 10:35:00  valid until 10:38:00   evidence: UNPROVEN
NIFTY 01-Dec 25700 CE   BUY 1 lot (65)   limit 140.55   stop 91.35   target 238.95
Max loss 3198 + costs   Exit by 15:10   Wrong if NIFTY < 25610
Judges: trend support | positioning support | premium support | news abstain | skeptic no objection
```

## 2. Goals, non-goals, anti-goals

**Goals**
- On every cycle of a market day, record exactly one decision: a signal, a blocked signal, or "no trade", each with
  its reason.
- Every signal carries contract, side, buy limit, stop, target, invalidation level, time stop, lot, quantity,
  maximum loss, validity window and the judges' views.
- Score every published and blocked signal against later quotes, daily, against a baseline.
- Change behaviour only through versioned settings the owner approves.

**Non-goals (this version)**
- Real orders. Stocks, stock options, other indices, option selling, more than one lot, overnight holding,
  foreign markets. **Owner.**
- Desks, story ledger, Deep Agents runtime.
- A web page. Changing the existing pod.

**Anti-goals** (a failure even if it runs)
- Any code path that can place, change or cancel an order.
- A signal built on stale, zero or missing data.
- A cycle that ends with nothing recorded.
- A key or token in a log, error or stored record.
- A signal presented as proven before the evidence rule in section 9 is met.
- A model choosing a price, a stop, a target or a size.
- A signal published while the exit watcher or its alert channel is not working.
- An exit condition that passes without an alert, or a watcher that stops silently.

## 3. Decisions

| # | Decision | By |
|---|---|---|
| 1 | NIFTY 50 index options only; buy calls or puts only; exactly 1 lot | Owner |
| 2 | Indian market only | Owner |
| 3 | Same-day: every signal is closed the day it opens | Call (stated to the owner, not objected to) |
| 4 | Standalone signal wing with a small council inside it ("lean fleet") | Owner |
| 5 | Groww is the live data source; paid plan active; keys in `backend/.env` | Owner |
| 6 | Judges are independent; code, never a model, sets prices and size | Owner approved the design that says so |
| 7 | Maximum loss per signal is a setting, unset by default; every signal shows both the full premium and the planned loss at the stop | Call (owner asked nothing different) |
| 8 | The owner places trades by hand from the signals, so entry and exit alerts must work from the first signal | Owner |
| 9 | A loss limit, when set, counts the **full premium paid** | Call (asked, not yet answered) |

## 4. Approaches considered

| | How | Trade-off | Result |
|---|---|---|---|
| A. Extend the pod | Richer analyst output | Fastest, but built on the path the owner wants retired; a model picks prices; one symbol | Rejected |
| **B. Standalone signal wing** | New package with its own loop and store; reuses the options code | Needs new data client, record and scorer | **Picked** |
| C. Full fleet first | Signal is the council's output | Months before the first signal, nothing measured on the way | Rejected |

## 5. What the live check showed (Verified, 2026-11-27 13:04 IST)

- Login with the TOTP token and secret works; the free trial refuses all live data; the paid plan returns it.
- NIFTY lot size 65. Weekly expiries 1, 8, 15 and 22 December.
- Instrument list columns include `expiry_date`, `strike_price`, `lot_size`, `underlying_symbol`, `tick_size`.
- `get_option_chain` returned 277 strikes with Greeks, but **`ltp`, `open_interest` and `volume` were 0** on the
  sampled call and put. Only one strike was sampled.
- `get_quote` for that call returned a last price, open interest and volume. **`bid_price` and `offer_price` were
  empty**; the best buy and sell were in `depth.buy[0]` and `depth.sell[0]` (140.20 / 140.55).
- `last_trade_time` was in epoch **seconds** (the docs say milliseconds).
- Documented limits: live data 10 a second, 300 a minute. The older candle method keeps intraday history for 3
  months; the newer backtesting candle method is documented as covering index and option candles, with open interest,
  from 2020 (added 2026-11-27 after approval; not yet checked live). Candles carry no buy and sell prices, so our own
  snapshot record is still needed.
- The existing `GrowwAdapter` reads field names Groww does not return (`ltp`, `bid`, `ask`, `oi`, `expiry`,
  `strike`). The page where keys are made says they reset daily at 6 AM.

## 6. Design

Package `backend/app/signals/` (**Call**), run as `python -m app.signals run`. One process, one cycle per minute
while the market is open (**Call**).

```
Groww (read only) -> Snapshot -> Data check -> Proposer -> Contract and prices -> Judges -> Chair -> Risk check
                        |                                                                                |
                        v                                                                                v
                   stored as seen                                               Decision record -> output -> tracker -> daily report
```

The contract is picked before the judges, so the premium judge looks at the actual option.

### 6.1 Market data (read only)
- A small client that holds the Groww SDK privately and exposes only: log in, instrument list, index price, index
  candles, option chain (strikes and Greeks), contract quote. No order method is wrapped; a test fails if the
  package references one.
- Prices, volume and open interest come **only from contract quotes**; best buy and sell come from depth. The chain
  is used for the strike list and as a Greek cross-check.
- Quotes are asked for the strikes near the index (default: 8 each side, both types), within the rate limit.
- Logs in again after the daily reset. Errors are reported with their text, with every key and token removed.

### 6.2 Snapshot store
Every cycle stores what was seen (index, candles, quotes, Greeks, headlines used) with the time it was received,
in the harness `EventStore`. Reason: option history from the broker is limited, so our own record starts on day one
and makes any day replayable.

### 6.3 Data check
No decision beyond "no trade" when: the index price or a needed quote is missing or zero; the last trade is older
than 120 seconds; there is no depth; or the market is closed. Thresholds are settings (**Call**). The NSE holiday
list (`backend/config/market_holidays.yaml`, empty today, **Verified**) must be filled from the exchange circular.

### 6.4 Proposer (rules decide first)
Interface: snapshot in; `UP`, `DOWN` or `NONE` out, with the index level that proves it wrong.
First rule (**Call**): opening-range breakout. The range is the first 15 minutes. The **first** 5-minute close above
it, with the price above its 20-bar average, proposes `UP`; the mirror proposes `DOWN`; the other side of the range
is the invalidation. At most one proposal per side per day. The 20-bar average runs on 5-minute candles and carries
over from the previous session. This rule is a starting point to be measured, not a claim of edge. The owner may
write or replace it.
A **baseline proposer** is paired with every proposal (before judges and risk check), recorded and tracked, never
published: a seeded random side, the same premium stop, target and time stop, and an invalidation placed the same
number of index points from the index level at that moment, on the losing side of the baseline's direction. Report
shows rule alone and rule after judges, each against it.

### 6.5 Judges and chair
Each judge sees the snapshot and the proposal, never another judge, and returns `support`, `oppose` or `abstain`,
a confidence, a short reason and the data it used.

| Judge | Rule (**Call**; thresholds untested, settings) | Built as |
|---|---|---|
| Price trend | Support when the last 5-minute and 15-minute closes are both on the proposal's side of their 20-bar averages; oppose when both are against; else abstain | code |
| Option positioning | Change in open interest since the day's first snapshot, 5 strikes each side of the index. For `UP`: support when put increase is at least 1.2 times call increase, oppose when call increase is at least 1.2 times put increase; mirrored for `DOWN`; else abstain | code |
| Premium and volatility (veto) | Oppose when the spread exceeds 2% or one day's time decay exceeds 20% of the premium; else support. Implied volatility is recorded but not judged until our own history exists | code |
| News and events | Headlines of the last 60 minutes from the local collector database (read only; market-wide and NIFTY 50 names) and a hand-kept events file (`backend/config/market_events.yaml`: RBI, budget, major results) | language model |
| Skeptic (veto) | Is this late, crowded or already moved? | language model |

Chair (**Call**: plain code in this version): act only if no judge with veto opposes (premium and volatility,
skeptic) and at least 2 judges support. A judge that fails or has no model abstains and the record says so. Without
a language model key the wing runs with the three code judges. The model provider is a setting; its answers are
recorded for replay. Judge weights start equal and change only by owner approval.

### 6.6 Contract and prices (code)
- Contract: the existing `pick_contract` rules (delta 0.30 to 0.55, target 0.40; spread at most 5%; minimum open
  interest and volume), fed from contract quotes. Only expiry day is skipped, for the next weekly expiry
  (**Call**: the existing default `min_days_to_expiry = 2.0` would also skip the day before, so the wing sets 1.0).
- Buy limit: best sell price at decision time, rounded to tick (**Call**). Valid for 3 minutes (**Call**).
- Stop: 35% below the limit (existing default) **and** the index invalidation level; whichever comes first.
- Target: limit plus 2 times (limit minus stop) (**Call**).
- Time stop: 15:10. No new signal before 09:30 or after 14:45 (**Call**).
- Quantity: 1 lot, lot size read from the instrument list.

### 6.7 Risk check (code)
Blocked, with the reason, when: the kill switch is on; a signal is already open or a position the owner reported is
still open; 3 signals have been published today (**Call**); the alert channel failed its last test message; the
maximum loss per signal (compared with the full premium) or the daily loss stop is set and would be exceeded.
The wing's kill switch is a flag file (an unreadable flag counts as on), because the existing switch lives in the
app's database, which the wing does not need (**Verified**). **A halt set through the app's API therefore does not
stop signals** until an executor is connected (**Call**).

### 6.8 Decision record and output
One record per cycle in `backend/data/signals.db` (**Call**: own SQLite file, no Postgres or Redis): status
(`published`, `blocked`, `no_trade`), reason, all signal fields, judge views, snapshot reference, settings version,
evidence label. Published signals print to the console and are sent by the existing Telegram service when it is
configured. Repeated identical "no trade" lines are printed once. Before the wing uses that service, two faults
must be fixed: a failed send logs error text that can contain the bot token, and unescaped text such as `<` in HTML
mode can make a message fail silently.

### 6.9 Tracker (what would have happened)
For published and blocked signals, quotes are followed until closed. Conservative fills: bought only if the best
sell is at or below the limit within the validity window, at that price; sold at the best buy price on target,
stop, invalidation or time stop. Quotes are sampled, so moves between samples are missed; the report says so.
A gap in data keeps the position open and flags it; it never invents a price. A position still without a usable
quote at market close is closed as `unscored (data gap)`, which frees the open slot; the report states how many and
warns above 10% (**Call**).
Costs (brokerage, taxes, exchange charges) are a settings table filled from the broker's published charges before
any net figure is shown; until then results are labelled gross.

### 6.10 Daily report and improvement
After the close: decisions by status and reason; fills; target, stop and time exits; profit after costs; the same
for the baseline; each judge's record (right and wrong when it supported or opposed). It may **propose** setting
changes. A change is applied only after the owner approves it and gets a new settings version, logged in
`signals.db` with what changed, why, who approved and when (the existing trial ledger records scored runs only,
**Verified**; scored replays are registered there).

### 6.11 Alerts for trading by hand
The wing never places orders; the owner does. (**Call** for all values.)

- **Channel:** Telegram to the owner's phone, plus the console. Needs the owner's bot token and chat id in
  `backend/.env` (not configured today, **Verified**: the file holds only broker keys). No signal is published until
  a test message at start-up succeeds.
- **Messages:** signal (with "place your own stop order with the broker at the stop price"); signal expired, do not
  buy; target reached; stop reached; index level broken; time stop, warned at 15:00 and sent at 15:10; price data
  lost or stale for 30 seconds, "manage this position yourself"; watcher restarted; kill switch on.
- **Reporting what you did:** `python -m app.signals took <signal id> <price>`, `... skipped <signal id>`,
  `... closed <signal id> <price>`. With a reported price, stop and target are recalculated from it and sent back.
  Without a report, alerts follow the system's own conservative fill, and say so. Replying inside Telegram is a
  later step.
- **Watching speed:** open signals and positions are checked every 3 seconds (within the rate limit). Alerts can
  still be late or missed: the broker-side stop order the owner places is the real protection.
- **Not silent:** while anything is open, a short "watching" message every 15 minutes; if it stops arriving, the
  watcher is down. Open items are stored, reloaded on restart and announced. The computer must stay awake and online
  during market hours; always-on hosting is a separate decision.
- **Two records:** the system's conservative fill and the owner's reported trade are kept separately. The evidence
  rule and the report's baseline use the system's record; the owner's results are shown beside it.

### 6.12 Executor handoff
The published record is the contract for a later executor. This version stops at publishing and tracking. The paper
adapter prices only the index today (**Verified**), so option paper orders are a later step, together with fixing
`GrowwAdapter`'s field names.

## 7. Constraints
- Python, in the existing backend; the Groww SDK; no new service to run.
- No wall-clock reads in decision logic: time comes from the harness clock, so days can be replayed.
- Private data stays local, except what a chosen language model provider is sent (headlines and market figures,
  never keys or account data).
- Groww's terms for automated data use have not been reviewed; the throttle stays inside the documented limits.
- For the owner's own use. Offering signals to others has regulatory requirements that this design does not cover.

## 8. Build order (each step runs on its own)
1. Data client, snapshot recorder, data check. Starts building history at once.
2. Proposer, contract and prices, risk check, decision record, console output. Signals are printed and recorded,
   marked `DRY RUN, do not trade`.
3. Exit watcher and alerts (with the Telegram fixes). **First signals meant for hand trading.**
4. Tracker records, baseline, daily report.
5. Code judges and chair.
6. Language model judges.
7. Paper executor handoff.

## 9. Evidence rule
Every signal is labelled `UNPROVEN` until, over at least 200 filled and closed published signals, mean net rupees
per signal minus its paired baseline has a 95% bootstrap interval (resampled by day) entirely above zero
(**Call**). Blocked, unfilled and unscored signals do not count toward the 200 and are reported. 200 is only a floor:
as a guide, it is roughly what separates a 60% hit rate from 50%, while 55% needs about 800. The harness statistics
kit does not exist yet; this interval is built with the report. Changing the rule or judges restarts the count.

## 10. Left to the builder
Module layout, record schema, retry and throttle constants, candle source details, test fakes (including: zero
chain prices, empty bid fields with filled depth, a refused call, a stale quote, a day replayed from snapshots
giving the same decisions).
