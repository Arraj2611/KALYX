# Signal Score Report Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show what the signals did and whether the rule beats its random-side baseline, after charges.

**Architecture:** Three new read-only modules in `app/signals` (`costs`, `scoring`, `report`) over the existing
`SignalStore`, one new command, and one guarded call after the close in `run`. The watcher and cycle do not change.

**Tech Stack:** Python 3.11+, standard library, PyYAML, SQLAlchemy store already there, pytest.

**Spec:** `docs/superpowers/specs/2026-12-16-signal-score-report-design.md`

## Global Constraints

- All work under `backend/`; tests run from `backend/` with `python -m pytest tests/signals -q`.
- No wall-clock reads: the day comes from `deps.clock()` or the argument. A day is a day in India (`Asia/Kolkata`).
- No order-placing code; `app/signals` imports only `harness.clock` and `harness.store` from the harness.
- Tests never touch `backend/data/` (`tests/signals/conftest.py` redirects the package paths; add no path that
  escapes it).
- Never read or print `backend/.env`.
- Commit explicit paths only; leave `.gitignore`, `INTERVIEW_BRIEF.md`, `.code-review-graphignore` alone.
- Evidence: 200 pairs, 95% interval, 10,000 resamples, seed `20261216`. Unscored warning above 10%.
- Every report ends with: `Quotes are sampled, so moves between samples are missed. Not financial advice.`

## Review Focus

1. A run that lasted minutes: the report shows first and last decision time, not a normal-looking empty day.
2. The same day run dry and then by hand: one pair per day and direction.
3. A run stopped with a signal open: listed as open, not scored, not counted.
4. An empty store or a day with nothing: a short report, no error, no division by zero.
5. A bad date argument or broken costs file: one refusal line, exit code 2; at the close it never stops `run`.

---

### Task 1: Charges

**Files:**
- Create: `backend/app/signals/costs.py`, `backend/config/signal_costs.yaml`
- Test: `backend/tests/signals/test_costs.py`

**Interfaces:**
- Produces: `@dataclass(frozen=True) Costs(brokerage_per_order, stt_sell_pct, stamp_buy_pct, exchange_pct, sebi_pct, ipft_pct, gst_pct)` (all `float`, `_pct` in percent);
  `load_costs(path: Path) -> Optional[Costs]` (None when the file is absent; `ValueError` naming the setting for a
  missing, unknown, negative or non-number value); `round_trip(costs: Costs, buy: float, sell: float, quantity: int) -> float`
  (rupees for one buy order and one sell order, unrounded).

- [ ] **Step 1: Write the failing tests**

```python
RATES = Costs(brokerage_per_order=20, stt_sell_pct=0.15, stamp_buy_pct=0.003,
              exchange_pct=0.03503, sebi_pct=0.0001, ipft_pct=0.0005, gst_pct=18)

def test_round_trip_charges_for_one_lot():
    assert round_trip(RATES, 100.0, 130.0, 65) == pytest.approx(66.3554883)

def test_the_shipped_file_holds_the_spec_rates():
    assert load_costs(BACKEND / "config" / "signal_costs.yaml") == RATES

def test_an_absent_file_is_none(tmp_path):
    assert load_costs(tmp_path / "none.yaml") is None

@pytest.mark.parametrize("change", ["missing", "unknown", "negative", "text"])
def test_a_bad_file_is_refused_naming_the_setting(tmp_path, change): ...
# each writes the seven rates with one fault and asserts pytest.raises(ValueError, match=<that setting's name>)
```

- [ ] **Step 2:** `python -m pytest tests/signals/test_costs.py -q` fails on import.
- [ ] **Step 3:** Implement. GST applies to brokerage + exchange + SEBI + protection fund, not to STT or stamp
  duty. The YAML carries the source URL and the date 2026-12-16 as comments.
- [ ] **Step 4:** Same command passes.
- [ ] **Step 5:** `git add` the three files; commit `feat(signals): broker charges for option round trips`.

### Task 2: Scoring and evidence

**Files:**
- Create: `backend/app/signals/scoring.py`
- Test: `backend/tests/signals/test_scoring.py`

**Interfaces:**
- Consumes: `Costs`, `round_trip`; `Signal` from `app.signals.store` (fields `kind`, `state`, `direction`,
  `created_at`, `fill_price`, `exit_price`, `quantity`, `settings_version`, `paired_with`; states
  `pending|filled|exited|expired|unscored`). Test helper for a `Signal`: see `tests/signals/test_store.py:24`.
- Produces:
  - `net_rupees(fill: float, exit: float, quantity: int, costs: Optional[Costs]) -> float`
  - `outcome(signal: Signal, costs: Optional[Costs]) -> Optional[float]` (exited: net; expired: 0.0; else None)
  - `@dataclass(frozen=True) Pair(signal_id: str, day: date, rule: float, baseline: float)`
  - `pairs(signals: Sequence[Signal], costs: Optional[Costs], settings_version: str) -> list[Pair]`
  - `interval(found: Sequence[Pair], *, resamples: int = 10_000, seed: int = 20261216) -> tuple[float, float]`
  - `@dataclass(frozen=True) Evidence(count: int, mean: Optional[float], low: Optional[float], high: Optional[float], verdict: str)`,
    `NEEDED = 200`, `evidence(found: Sequence[Pair], costs: Optional[Costs]) -> Evidence`. `verdict` is
    `"UNPROVEN"` or `"BEATS BASELINE"`; `mean` is None only when `count == 0`; `low`/`high` are None below `NEEDED`.

- [ ] **Step 1: Write the failing tests**, one behavior each:
  - `outcome`: exited 100 to 130, quantity 65, no costs gives `1950.0`, with `RATES` gives `1950 - 66.3554883`;
    expired gives `0.0`; pending, filled and unscored give `None`.
  - `pairs`: only published signals with state `exited` make a pair; blocked, expired and unscored rule signals do
    not. Baseline expired gives `baseline == 0.0`; baseline unscored, open or absent drops the pair.
  - `pairs`: two published `UP` signals of one day (one dry run, one hand trading) give one pair, the earlier.
    Another settings version is left out.
  - `interval`: every difference equal to 500.0 gives `(500.0, 500.0)`; the same input twice gives the same
    result; whole days are drawn (two days, one with 100 pairs of 0.0 and one with 1 pair of 1000.0, gives a high
    bound of `1000.0`).
  - `evidence`: empty gives count 0, mean None, `UNPROVEN`; 199 winning pairs give no interval and `UNPROVEN`;
    200 winning pairs with costs give `BEATS BASELINE`; the same without costs gives `UNPROVEN`; 200 pairs
    averaging below 0 give `UNPROVEN`.
- [ ] **Step 2:** `python -m pytest tests/signals/test_scoring.py -q` fails on import.
- [ ] **Step 3:** Implement. Resampling: group differences by day, draw as many days as there are with
  replacement (`random.Random(seed)`), take the mean over all drawn pairs; percentiles 2.5 and 97.5.
- [ ] **Step 4:** Same command passes.
- [ ] **Step 5:** commit `feat(signals): score signals against their baseline`.

### Task 3: Report text

**Files:**
- Create: `backend/app/signals/report.py`
- Modify: `backend/app/signals/store.py` (add `every_signal() -> list[Signal]`, oldest first)
- Test: `backend/tests/signals/test_report.py`

**Interfaces:**
- Consumes: Task 1 and 2; `store.decisions(day)`, `store.reports(signal_id)`, `store.every_signal()`.
- Produces: `report_lines(store: SignalStore, day: date, costs: Optional[Costs], settings_version: str) -> list[str]`;
  `save_report(folder: Path, day: date, lines: Sequence[str]) -> Path` (writes `<folder>/YYYY-MM-DD.txt`, UTF-8,
  replacing an earlier one).

Layout, in this order (rupees with 2 decimals and sign):

```
Signal report 2026-12-16 (NET after charges)          <- "(GROSS, charges not set)" without costs
Decisions: 312 (published 1, blocked 0, no_trade 311), first 09:15, last 15:29
  no_trade  <reason before ";">  x<n>                  <- most common first
Published signals: 1
  <id> (dry run|hand trading)  BUY <symbol>  bought 100.00, sold 130.00 (target)  +1883.64  | baseline -412.10
  <id> ...  not filled | unscored (data gap) | still open
Day: rule +1883.64, baseline -412.10
Blocked signals (not traded, what would have happened): 0
Your reported trades: none                             <- else one line per closed pair of took/closed, net
Unscored: 0 of 1 (WARNING above 10%)                   <- the word WARNING only when above
Evidence (settings <version>): 1 of 200 closed pairs, mean difference +2295.74: UNPROVEN
  95% interval +a to +b                                <- only from 200
Quotes are sampled, so moves between samples are missed. Not financial advice.
```

Unscored is counted over all published signals of the day: unscored of (exited + unscored).

- [ ] **Step 1: Write the failing tests** against a `SignalStore` in `tmp_path`: an empty day gives
  `Decisions: 0` and the last line, no error; a day with one winning published signal and its baseline shows the
  lines above with those numbers; `first`/`last` show the India times of a two-decision day; a filled signal left
  open shows `still open` and the day total excludes it; a `took` 101.0 then `closed` 120.0 report shows the
  owner's net; one unscored of one shows `WARNING`; without costs the title says `GROSS, charges not set`;
  `save_report` twice leaves one file with the second text.
- [ ] **Step 2:** `python -m pytest tests/signals/test_report.py -q` fails on import.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Same command passes.
- [ ] **Step 5:** commit `feat(signals): daily signal report`.

### Task 4: Command, after-close report, README

**Files:**
- Modify: `backend/app/signals/__main__.py`, `backend/app/signals/README.md`
- Test: `backend/tests/signals/test_cli.py`

**Interfaces:**
- Consumes: `load_costs`, `report_lines`, `save_report`.
- Produces: `COSTS_PATH = _BACKEND / "config" / "signal_costs.yaml"`; `report(deps: Deps, day_text: Optional[str]) -> int`;
  `python -m app.signals report [DAY]`, DAY as `YYYY-MM-DD`, default today in India. Saved to `DATA_DIR / "reports"`
  (read `DATA_DIR` at call time, so the tests' redirect holds).

- [ ] **Step 1: Write the failing tests** with the file's existing deps helper: `report` prints the report, saves
  the file and returns 0; `report 2026-13-99` says `Refused: DAY must be YYYY-MM-DD` and returns 2; a broken costs
  file gives one line naming the setting and returns 2; `run` to the close of a day with decisions prints and saves
  the report; `run` with a broken costs file still ends with code 0 and says `report failed`; `run` on a holiday
  saves no report; `report` takes no run lock (works while it is held).
- [ ] **Step 2:** `python -m pytest tests/signals/test_cli.py -q -k report` fails.
- [ ] **Step 3:** Implement. In `_run_alone`, after the closing `watch(watcher.tick)`: only when `code == 0` and
  the day has decisions, call the report inside `try/except Exception`, saying
  `report failed: <type name>` (a `ValueError` from the costs file may show its text). README: add the command row
  and a short "Reading the report" section with the evidence rule.
- [ ] **Step 4:** `python -m pytest tests -q` passes.
- [ ] **Step 5:** commit `feat(signals): report command and after-close report`.
