# Signal Wing: First Signals Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record the live NIFTY option market, publish rule-based signals, and watch them with phone alerts so the owner can trade them by hand.

**Architecture:** New package `backend/app/signals/`, one process. A read-only Groww client feeds snapshots into the harness `EventStore`; pure functions turn a snapshot into a proposal, a priced signal and a risk decision; a SQLite store keeps every decision; a watcher follows open signals and sends alerts. Decision logic takes time from an injected clock, so a stored day replays.

**Tech Stack:** Python 3.12, growwapi 1.5.0, pyotp, SQLAlchemy 2, httpx, PyYAML, pytest. No Postgres, Redis or new service.

**Spec:** `docs/superpowers/specs/2026-11-27-nifty-signal-wing-design.md` (read it with this plan).

**Scope:** spec build steps 1 to 3. Daily report and baseline comparison, judges, and the paper executor get their own plans. Baseline signals are recorded and tracked from this plan on, so evidence accrues from day one.

## Global Constraints

- No code may place, change or cancel an order; no file under `app/signals/` contains `place_order`, `modify_order`, `cancel_order` or `smart_order`.
- No key, token or secret in any log, error, stored record or message.
- Every cycle of a market day records exactly one decision: `published`, `blocked` or `no_trade`, with a reason.
- Prices, volume and open interest come only from contract quotes; best buy and sell are `depth.buy[0]` and `depth.sell[0]`.
- NIFTY options only, buy only, 1 lot; lot size from the instrument list.
- Cycle 60 s; strikes quoted 8 each side, calls and puts; stale trade 120 s; throttle at most 8 requests a second and 240 a minute.
- Opening range 09:15 to 09:30; 20-bar average on 5-minute candles carried over from earlier sessions; one proposal per side per day.
- No new signal before 09:30 or after 14:45; limit = best sell rounded to tick, valid 180 s; stop = 35% below limit rounded down to tick, plus the index invalidation level; target = limit + 2 × (limit − stop).
- Delta 0.30 to 0.55 (target 0.40), spread at most 5%, open interest at least 1000, volume at least 100, `min_days_to_expiry` 1.0, expiry day skipped.
- One open signal at a time; 3 published signals a day; loss limit (unset by default) compares the **full premium**.
- Watch every 3 s; data lost after 30 s; warn 15:00; time exit 15:10; unscored at 15:30; "watching" message every 15 min while open.
- Every signal is labelled `UNPROVEN`. Without `--hand-trading`, every signal and message says `DRY RUN, do not trade`.
- Time from `harness.clock.Clock` in decision code; all stored times are UTC; IST is `Asia/Kolkata`.
- Tests never contact Groww or Telegram, never read `backend/.env`, and write only under `tmp_path`.
- Stage explicit paths only. Never commit `.gitignore`, `.code-review-graphignore` or `INTERVIEW_BRIEF.md`. Do not push (the repository is public).
- Commit messages end with `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`.

## Review Focus

1. Groww sends zeros or nulls (chain prices 0, `bid_price` null, empty depth) → `no_trade` with a reason, never a signal. (Tasks 2, 5)
2. Restart with a signal open → reloaded, announced, watched; no second proposal for that side that day. (Tasks 6, 8)
3. Alert delivery fails during the day → new signals blocked, console says so loudly, open signals still watched. (Tasks 6, 7)
4. Computer slept through a breakout → no late signal (`missed_breakout`); open signals report the gap. (Tasks 4, 8)
5. Owner reports a price for an unknown, expired or already closed signal, or a price of 0 or text → refused with a message, nothing changed. (Task 9)

## File Structure

| File (under `backend/`) | Responsibility |
|---|---|
| `config/signals.yaml`, `app/signals/settings.py` | Settings and their version |
| `app/signals/models.py` | Shared data types |
| `app/signals/groww_data.py` | Read-only Groww client, throttle, scrubbing |
| `app/signals/snapshot.py` | Take, check, store and reload a snapshot |
| `app/signals/proposer.py` | Opening-range rule and baseline |
| `app/signals/builder.py` | Contract, prices, risk check |
| `app/signals/store.py` | `signals.db` |
| `app/signals/cycle.py` | One decision per cycle |
| `app/signals/notify.py` | Console and Telegram messages |
| `app/signals/watcher.py` | Fills, exits and alerts |
| `app/signals/__main__.py` | Commands |
| `tests/signals/` | Tests and fakes (`fakes.py`) |

---

### Task 1: Settings

**Files:** Commit as they are: `app/config.py`, `tests/test_config_env.py`, `../.env.example` (already changed; masks Groww keys). Create `config/signals.yaml`, `app/signals/__init__.py`, `app/signals/settings.py`; Test `tests/signals/test_settings.py`.

**Interfaces — Produces:** `SignalSettings` (frozen dataclass; one field per value in Global Constraints, named `cycle_seconds, strikes_each_side, stale_seconds, per_second, per_minute, range_end, sma_bars, entry_from, entry_until, valid_seconds, stop_pct, target_r, delta_low, delta_high, target_delta, max_spread_pct, min_open_interest, min_volume, min_days_to_expiry, max_signals_per_day, max_premium, daily_loss_stop, watch_seconds, data_lost_seconds, warn_at, exit_at, close_at, heartbeat_minutes, baseline_seed`, plus `version: str`); `load_settings(path: Path) -> SignalSettings`.

- [ ] **Step 1:** Run `python -m pytest tests/test_config_env.py -q` (3 passed), commit the three files: `fix(config): accept Groww keys, mask them, never print a rejected value`.
- [ ] **Step 2: Failing tests**

```python
def test_shipped_settings_carry_the_spec_values():
    s = load_settings(SHIPPED)
    assert (s.stop_pct, s.target_r, s.valid_seconds, s.max_signals_per_day) == (0.35, 2.0, 180, 3)
    assert (s.entry_from, s.entry_until, s.exit_at) == (time(9, 30), time(14, 45), time(15, 10))
    assert s.max_premium is None and s.daily_loss_stop is None and s.min_days_to_expiry == 1.0

def test_version_changes_with_content(tmp_path): ...  # copy, change target_r, versions differ; same content, same version

@pytest.mark.parametrize("bad", [{"stop_pct": 0}, {"stop_pct": 1}, {"target_r": 0}, {"max_signals_per_day": 0},
                                 {"unknown_key": 1}])
def test_bad_or_unknown_setting_is_refused(tmp_path, bad): ...  # raises ValueError naming the key
```

- [ ] **Step 3:** Implement; `version` = first 12 hex of SHA-256 of the parsed values as sorted JSON.
- [ ] **Step 4:** Tests pass. **Step 5:** Commit `feat(signals): settings with a version`.

### Task 2: Models and read-only Groww client

**Files:** Create `app/signals/models.py`, `app/signals/groww_data.py`, `tests/signals/fakes.py`; Test `tests/signals/test_groww_data.py`.

**Interfaces — Produces (all frozen dataclasses, aware UTC datetimes):**
- `Candle(start, open, high, low, close)`
- `Contract(symbol, kind: "CE"|"PE", strike: float, expiry: date, lot_size: int, tick: float)`
- `Quote(symbol, last_price: float|None, bid: float|None, ask: float|None, bid_qty, ask_qty, open_interest: float|None, volume: float|None, last_trade_time: datetime|None, received_at)`
- `class DataError(RuntimeError)`
- `class MarketData(Protocol)`: `contracts(day) -> list[Contract]`, `index_price() -> float`, `candles_5m(start, end) -> list[Candle]`, `strikes(expiry) -> dict[float, dict[str, str]]` (strike → kind → symbol), `greeks(expiry) -> dict[str, dict]`, `quote(symbol) -> Quote`
- `GrowwData(api_key: SecretStr, totp_secret: SecretStr, cache_dir: Path, clock: Clock, settings, sdk=GrowwAPI, sleep=time.sleep)` implementing it.
- `FakeData` in `fakes.py` implementing `MarketData` from plain dicts.

- [ ] **Step 1: Failing tests** (a fake `sdk` object returns the shapes seen on 2026-11-27):

```python
def test_quote_takes_best_prices_from_depth_not_the_empty_fields():
    q = client(quote={"last_price": 140.55, "bid_price": None, "offer_price": None,
        "depth": {"buy": [{"price": 140.2, "quantity": 3185}], "sell": [{"price": 140.55, "quantity": 390}]},
        "open_interest": 153073.0, "volume": 1971950, "last_trade_time": 1795764883}).quote("NIFTY26D0125700CE")
    assert (q.bid, q.ask) == (140.2, 140.55)
    assert q.last_trade_time == datetime(2026, 11, 27, 7, 34, 43, tzinfo=timezone.utc)  # seconds, not milliseconds

@pytest.mark.parametrize("depth", [{}, {"buy": [], "sell": []}, {"buy": [{"price": 0, "quantity": 0}]}, None])
def test_missing_or_zero_depth_gives_none_never_zero(depth): ...  # q.bid is None and q.ask is None

def test_last_trade_time_in_milliseconds_is_also_understood(): ...  # values above 10**11 are milliseconds
def test_contracts_come_from_expiry_date_and_strike_price_columns(): ...  # CSV text; NIFTY CE/PE only; BANKNIFTY excluded
def test_chain_prices_are_never_exposed(): ...  # strikes() and greeks() return no ltp, open_interest or volume
def test_errors_never_contain_a_key_or_token(): ...  # sdk raises with the secret in the message; str(DataError) has "***"
def test_it_logs_in_again_after_the_six_am_reset(): ...  # login count 1 at 09:15, 2 on the next day at 09:15
def test_a_refused_call_logs_in_once_more_then_raises(): ...
def test_the_throttle_holds_both_limits(): ...  # fake sleep and clock: 9th call in a second waits; 241st in a minute waits
def test_no_signals_file_references_an_order_method(): ...  # scan app/signals/*.py for the four names
```

- [ ] **Step 2:** Run, expect failures. **Step 3:** Implement. Calls: `get_access_token(api_key=, totp=pyotp.TOTP(secret).now())`; `get_ltp(exchange_trading_symbols="NSE_NIFTY", segment=SEGMENT_CASH)`; `get_historical_candles(exchange="NSE", segment=SEGMENT_CASH, groww_symbol="NSE-NIFTY", start_time, end_time "YYYY-MM-DD HH:MM:SS" IST, candle_interval=CANDLE_INTERVAL_MIN_5)` (candle times are IST text); `get_option_chain(exchange="NSE", underlying="NIFTY", expiry_date=)`; `get_quote(trading_symbol=, exchange="NSE", segment=SEGMENT_FNO)`. Download the instrument CSV yourself from `GrowwAPI.INSTRUMENT_CSV_URL` into `cache_dir/instruments-<date>.csv` (the SDK writes it outside the project). Hold the SDK in a private attribute.
- [ ] **Step 4:** Pass. **Step 5:** Commit `feat(signals): read-only Groww market data`.

### Task 3: Snapshots, data check, holidays, `record` command

**Files:** Create `app/signals/snapshot.py`, `app/signals/__main__.py`; Modify `config/market_holidays.yaml`; Test `tests/signals/test_snapshot.py`.

**Interfaces — Produces:**
- `Snapshot(taken_at, index_price, candles: tuple[Candle], expiry: date, contracts: tuple[Contract], quotes: dict[str, Quote], greeks: dict[str, dict], errors: tuple[str])`
- `take_snapshot(data, clock, settings) -> Snapshot` (nearest expiry that is not today and at least `min_days_to_expiry` away; strikes around the index; a failed quote goes to `errors`)
- `save_snapshot(events: EventStore, snap) -> str` (kind `signal_snapshot`, key = taken_at ISO, event and available time = taken_at); `load_snapshot(events, key) -> Snapshot`
- `data_problems(snap, now, settings, calendar: MarketCalendar) -> list[str]` with codes `market_closed, index_missing, no_candles, no_quotes, stale_quote:<symbol>, no_depth:<symbol>`; per-symbol codes remove only that contract; the cycle fails when no usable contract is left.
- `usable_contracts(snap, now, settings) -> list[tuple[Contract, Quote]]`
- Command `python -m app.signals record` (run from `backend/`): every cycle while open, take and save, print one line. Keys from `app.config.settings` (`GROWW_*`).

- [ ] **Step 1: Failing tests:** `test_snapshot_round_trips_through_the_event_store` (loaded equals saved); `test_expiry_today_or_inside_minimum_is_skipped` (Tue 1 Dec on Mon 30 Nov 14:45 is chosen; on Tue itself, 8 Dec); `test_eight_strikes_each_side_are_quoted`; `test_one_failed_quote_is_recorded_not_fatal`; `test_zero_index_price_is_a_problem`; `test_stale_and_depthless_contracts_are_dropped_and_named`; `test_weekend_and_listed_holiday_are_closed`; `test_record_refuses_when_no_nse_holiday_is_listed_for_the_year` (exit 2, message names the file).
- [ ] **Step 2–4:** Run, implement, pass.
- [ ] **Step 5:** Fill `NSE:` in `market_holidays.yaml` from the exchange's published trading holiday list for 2026 (open the page on nseindia.com; add the source URL as a comment). If it cannot be read, stop and ask the owner; do not fill from memory.
- [ ] **Step 6:** Commit `feat(signals): snapshots, data check and record command`.

### Task 4: Proposer and baseline

**Files:** Create `app/signals/proposer.py`; Test `tests/signals/test_proposer.py`.

**Interfaces — Produces:** `Proposal(direction: "UP"|"DOWN", invalidation: float, reason: str, candle_start: datetime)`; `propose(candles: Sequence[Candle], now, proposed_today: set[str], settings) -> Proposal | str` (the string is the no-trade reason: `range_not_complete, too_few_candles, no_breakout, already_proposed, missed_breakout, outside_entry_hours`); `baseline(proposal, index_price: float, day: date, seed: int) -> Proposal`.

- [ ] **Step 1: Failing tests:** range = high/low of candles starting 09:15, 09:20, 09:25 IST; only completed candles count (`start + 5 min <= now`); `test_first_close_above_range_and_average_proposes_up_with_range_low_as_invalidation`; mirrored DOWN; `test_close_above_range_but_below_average_does_not_propose`; `test_average_uses_candles_from_the_previous_session`; `test_fewer_than_20_candles_is_too_few_candles`; `test_second_breakout_same_side_is_already_proposed`; `test_a_breakout_that_closed_earlier_than_the_last_completed_candle_is_missed_breakout`; `test_before_0930_and_after_1445_nothing_is_proposed`; `test_baseline_is_repeatable_and_mirrors_the_distance` (same day and seed give the same side; invalidation is `index ∓ abs(index - proposal.invalidation)` on the losing side of the baseline's own direction).
- [ ] **Step 2–4:** Run, implement, pass. **Step 5:** Commit `feat(signals): opening-range proposer and paired baseline`.

### Task 5: Signal builder and risk check

**Files:** Create `app/signals/builder.py`; Test `tests/signals/test_builder.py`.

**Interfaces**
- Consumes: `app.options.picker.pick_contract(chain, direction, spot, now, horizon_days, PickRules)` and `app.options.contracts.{OptionContract, OptionQuote, ChainRow}`; `usable_contracts`.
- Produces: `Draft(direction, symbol, expiry, strike, side, limit, stop, target, invalidation, valid_until, time_stop, lot_size, quantity, premium_total, loss_at_stop, delta, iv, spread_pct, reasons)`; `build(snap, proposal, now, settings) -> Draft | str` (string = picker rejection reason or `no_usable_contract`); `RiskState(kill_on, open_signal, owner_position_open, published_today, alerts_ok, loss_today)`; `block_reason(draft, state, settings) -> str | None` with codes `kill_switch, signal_open, owner_position_open, daily_signal_limit, alerts_unavailable, premium_over_limit, daily_loss_stop`.

- [ ] **Step 1: Failing tests**

```python
def test_prices_from_the_live_example():          # ask 140.55, tick 0.05, lot 65
    d = build(snapshot_with_ask(140.55), up_proposal, NOW, S)
    assert (d.limit, d.stop, d.target) == (140.55, 91.35, 238.95)
    assert d.premium_total == pytest.approx(9135.75) and d.loss_at_stop == pytest.approx(3198.0)
    assert d.quantity == 65 and d.valid_until == NOW + timedelta(seconds=180)
```

Also: `test_up_picks_a_call_down_picks_a_put`; `test_no_depth_gives_a_reason_not_a_signal`; `test_wide_spread_low_open_interest_and_low_volume_are_rejected_with_the_picker_reason`; `test_monday_afternoon_may_use_tuesday_expiry`; `test_each_block_reason` (parametrized, one per code, in that order of priority); `test_unset_limits_never_block`.
- [ ] **Step 2–4:** Run, implement (`horizon_days` = time from now to today's `exit_at`, in days; stop = limit×0.65 rounded down to tick; target rounded to nearest tick), pass.
- [ ] **Step 5:** Commit `feat(signals): contract, price and risk builder`.

### Task 6: Store, cycle and dry-run `run`

**Files:** Create `app/signals/store.py`, `app/signals/cycle.py`; Modify `app/signals/__main__.py`; Test `tests/signals/test_store.py`, `tests/signals/test_cycle.py`.

**Interfaces — Produces:**
- `SignalStore(path: Path)`: `add_decision(at, status, reason, signal_id, settings_version, snapshot_key)`, `add_signal(Signal)`, `signal(id) -> Signal|None`, `open_signals() -> list[Signal]`, `update_signal(id, **fields)`, `proposed_sides(day) -> set[str]`, `published_today(day) -> int`, `add_report(signal_id, action, price, at)`, `reports(signal_id)`, `add_alert(signal_id, track, kind, at, delivered)`, `alert_sent(signal_id, track, kind) -> bool`, `decisions(day)`.
- `Signal` = `Draft` fields plus `signal_id ("YYYYMMDD-HHMM-NN")`, `kind (published|blocked|baseline)`, `state (pending|filled|exited|expired|unscored)`, `fill_price, exit_price, exit_reason, dry_run, evidence="UNPROVEN", settings_version, created_at`.
- `run_cycle(deps: CycleDeps) -> Decision(status, reason, signal)`; `CycleDeps(data, events, store, calendar, clock, settings, kill_flag: Path, alerts_ok: Callable[[], bool], dry_run: bool)`.
- `kill_is_on(path) -> bool` (missing file = off; exists or unreadable = on).
- `loss_today` = rupees lost (a positive number, wins subtract, floor 0) on today's closed published signals, using the owner's reported prices where both exist, else the system's.
- Command `run` = loop of `run_cycle`, printing published signals in the spec's format, identical consecutive `no_trade` lines once.

- [ ] **Step 1: Failing tests:** `test_every_cycle_records_exactly_one_decision` (closed market, data problem, no breakout, published, blocked); `test_an_exception_anywhere_records_no_trade_with_its_type_and_no_secret`; `test_a_published_cycle_stores_the_signal_its_baseline_and_the_snapshot`; `test_a_blocked_signal_is_stored_and_tracked_as_blocked`; `test_restart_does_not_propose_the_same_side_again` (new `SignalStore` on the same file); `test_alerts_down_blocks_new_signals_when_not_dry_run`; `test_dry_run_signals_are_marked`; `test_replaying_stored_snapshots_gives_the_same_decisions` (`ControlledClock`, `FakeData` built from loaded snapshots; compare status, reason, symbol, prices).
- [ ] **Step 2–4:** Run, implement (SQLite via SQLAlchemy at `backend/data/signals.db`; `backend/data/.gitignore` already ignores it), pass.
- [ ] **Step 5:** Commit `feat(signals): decision store, cycle and dry run`.

### Task 7: Telegram fixes and notifier

**Files:** Modify `app/alerts/telegram.py`; Create `app/signals/notify.py`; Test `tests/alerts/test_telegram_safety.py`, `tests/signals/test_notify.py`.

**Interfaces — Produces:** `TelegramAlertService.deliver(text) -> bool` (retries as today, never raises); `Notifier(service|None, out=print, dry_run: bool)`: `send(text) -> bool`, `ping() -> bool`, `healthy: bool` (False after a failed send until one succeeds); message builders `msg_signal(sig), msg_expired(sig), msg_target(sig, price), msg_stop(...), msg_invalidated(...), msg_time_warning(...), msg_time_exit(...), msg_data_lost(...), msg_data_back(...), msg_restarted(sigs), msg_watching(sigs), msg_kill_on(), msg_owner_levels(sig, price, stop, target)`.

- [ ] **Step 1: Failing tests:** `test_a_failed_send_never_logs_the_bot_token` (httpx mock raising `HTTPStatusError`, `caplog` has no token on any record); `test_angle_brackets_are_escaped` (posted text contains `NIFTY &lt; 25610`); `test_deliver_returns_false_on_failure_true_on_success`; `test_signal_message_has_symbol_limit_stop_target_both_losses_exit_time_unproven_and_the_broker_stop_line` (contains "place your own stop order with the broker at 91.35"); `test_dry_run_messages_say_do_not_trade_and_are_not_sent_to_telegram`; `test_healthy_goes_false_then_true`; `test_a_failed_send_prints_loudly_to_the_console`. Existing alert tests still pass.
- [ ] **Step 2–4:** Run; implement (`html.escape(text, quote=False)` in `_send_message`; log the exception class and status code only); pass.
- [ ] **Step 5:** Commit `fix(alerts): never log the bot token, escape text; feat(signals): messages`.

### Task 8: Watcher

**Files:** Create `app/signals/watcher.py`; Modify `app/signals/__main__.py`; Test `tests/signals/test_watcher.py`.

**Interfaces — Produces:** `Watcher(data, store, notifier, clock, settings)`; `tick() -> None` (one pass over open signals); `announce_restart() -> None`; `run` calls `tick` every 3 s between cycles whenever anything is open.

Rules (system track, all signal kinds; alerts only for `published`):
- `pending`: ask ≤ limit and now ≤ `valid_until` → `filled` at ask; past `valid_until` → `expired`.
- `filled`: first that holds, exit at the bid: index beyond invalidation, bid ≤ stop, bid ≥ target, now ≥ 15:10. No usable bid → no exit, nothing invented.
- No usable quote for 30 s while open → one `data_lost`; one `data_back` on recovery. At 15:30 still open → `unscored`, reason `data_gap`.
- 15:00 → one warning. Each alert kind is sent once per signal and track; an undelivered alert is retried each tick.
- Owner track (published only): after `took p`, stop = p×0.65 down to tick, target = p + 2×(p − stop); alerts against these until `closed`. After `skipped`, no further alerts for that signal. With no report, system-track alerts are sent and say "based on the system's own fill".
- While anything owner-visible is open, `watching` every 15 min.

- [ ] **Step 1: Failing tests:** one per rule above, plus `test_invalidation_wins_over_target_in_the_same_tick`, `test_a_bid_of_none_never_triggers_a_stop`, `test_a_fill_is_never_taken_after_validity`, `test_restart_reloads_open_signals_and_announces_once`, `test_a_gap_longer_than_30_seconds_between_ticks_reports_data_lost_then_back`, `test_failed_delivery_is_retried_and_watching_continues`, `test_baseline_and_blocked_signals_are_tracked_silently`.
- [ ] **Step 2–4:** Run, implement, pass. **Step 5:** Commit `feat(signals): exit watcher and alerts`.

### Task 9: Owner commands, hand-trading mode, docs

**Files:** Modify `app/signals/__main__.py`; Create `app/signals/README.md`; Test `tests/signals/test_cli.py`.

**Interfaces — Produces:** `main(argv, *, deps_factory=build_deps) -> int`. Commands: `record`, `run [--hand-trading]`, `test-alert`, `status`, `took ID PRICE`, `skipped ID`, `closed ID PRICE`, `stop` (create kill flag), `resume`. Exit codes 0 ok, 2 refused or error. Keys come from `app.config.settings` (`GROWW_*`, `TELEGRAM_*`).

- [ ] **Step 1: Failing tests:** `test_hand_trading_refuses_without_telegram_settings`; `test_hand_trading_refuses_when_the_test_message_fails`; `test_run_without_the_flag_is_dry_run`; `test_missing_groww_keys_exit_2_without_printing_anything_secret`; `test_took_recalculates_and_sends_owner_levels` (140.55 → 91.35, 238.95); `test_reports_for_unknown_expired_closed_or_blocked_signals_are_refused`; `test_zero_negative_or_text_price_is_refused`; `test_closed_without_took_is_refused`; `test_stop_blocks_and_resume_unblocks`; `test_stop_sends_the_kill_switch_message`; `test_a_second_run_or_record_is_refused` (lock file `backend/data/signals/run.lock`, held by `run` and `record`, same rules as the sensor's lock: created exclusively, removed on exit).
- [ ] **Step 2–4:** Run, implement, pass.
- [ ] **Step 5:** README: setup (Groww keys, Telegram bot and chat id, `test-alert`), the daily commands, what each message means, that the app's halt button does not stop this wing, that the PC must stay awake, that signals are unproven and not advice.
- [ ] **Step 6:** `python -m pytest tests -q` all green. Commit `feat(signals): owner commands and hand-trading mode`.

### After the last task (owner runs these; they sign in with real keys)

1. `python -m app.signals record` for part of a market day; check snapshot lines and that no quote is zero.
2. `python -m app.signals run` (dry run) for one full market day; read the decisions with `status`.
3. Set up Telegram, `test-alert`, then `run --hand-trading` only after the dry run shows sensible signals.
