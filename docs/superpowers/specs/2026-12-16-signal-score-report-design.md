# Signal score report

Approved by the owner on 2026-12-16. Adds the daily report and evidence test of the signal wing design
(`2026-11-27-nifty-signal-wing-design.md`, sections 6.9, 6.10 and 9).

## Intent
The owner wants to see what the signals did and whether the entry rule beats the random-side baseline, so that
trust in it rests on a record.

## What exists
The watcher already follows published, blocked and baseline signals and stores state, fill price, exit price and
exit reason. No new following code is needed.

## Goals
- `python -m app.signals report [YYYY-MM-DD]`, and the same report printed and saved after the close by `run`.
- Decisions by status and reason, with the first and last decision time, so a partial day is visible.
- Fills and exits, profit per signal and per day, rule against its paired baseline.
- Blocked signals shown apart, as what would have happened.
- The owner's reported trades beside the system's.
- Unscored count, with a warning above 10%.
- The evidence test.

## Not goals
Judges' record (no judges yet), setting-change proposals (too little data), any change to how signals are made or
followed, placing orders.

## Rules
- Net rupees of a closed signal: `(exit - fill) x units - charges`. Never filled: 0. Unscored or still open: not
  scored.
- Evidence: mean of (rule net - paired baseline net) over published signals that were filled and closed, of the
  current settings version. A baseline that never filled counts as 0; an unscored or missing baseline drops the
  pair. One published signal per day and direction, the first, so a day run in both modes is not counted twice.
- Below 200 pairs: "n of 200", no interval, `UNPROVEN`. From 200: a 95% interval from resampling whole days
  (10,000 resamples, fixed seed). The rule beats the baseline only when the whole interval is above 0.
- Without charges every figure is labelled gross and the verdict stays `UNPROVEN`.
- The `UNPROVEN` label on signals never changes by itself.
- Dry-run and hand-trading days both count and are labelled.

## Charges
`backend/config/signal_costs.yaml`, not `signals.yaml` as the first design said: a change of broker rates must not
change the settings version and restart the count. Values read from https://groww.in/pricing/futures-and-options
on 2026-12-16 (equity options, NSE). The owner should check them against a contract note.

| Charge | Rate |
|---|---|
| Brokerage | 20 rupees per executed order |
| STT | 0.15% of premium, sell |
| Stamp duty | 0.003% of premium, buy |
| Exchange transaction | 0.03503% of premium, both |
| SEBI turnover | 0.0001%, both |
| Investor protection fund | 0.0005%, both |
| GST | 18% on brokerage, exchange, SEBI and protection fund charges |

## Approaches
A separate scoring module that only reads the store (picked). Scoring inside the watcher was rejected: it would
put reporting code on the live path.
