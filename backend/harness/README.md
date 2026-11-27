# harness: replay, drills, gates

The evaluation harness for KALYX (spec: `docs/superpowers/specs/2026-11-05-kalyx-harness-and-evals-design.md`).
This is level H0: the spine that lets a run be replayed exactly, the safety drills and mutation checks that
prove the safety tests can fail, and a gate runner that reports. Run everything from `backend/`. The code
examples below are call sketches: names such as `now`, `t0`, `path` and `prompts` are assumed to be defined.

## Rules

- The package must stay free of `deepagents`, `langchain` and `backend/spike` imports. It uses the standard
  library, SQLAlchemy, numpy, PyYAML and the backend's own `app` package. The collector in `backend/spike`
  is a separate experiment; the harness reads its output through plain SQL (`import_shadow_db`), never by import.
- Replayed code never reads the wall clock. It asks an injected `Clock`.
- A model call in a replay goes through a cassette. A missing entry fails loudly; it is never answered live.

## Modules

**`clock`**: `Clock` is any callable returning a timezone-aware UTC `datetime`; `system_clock` reads the wall
and `ControlledClock` moves only when told to, and only forward. Example:
`clock = ControlledClock(datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc)); clock.advance(timedelta(minutes=15)); clock()`
gives `2026-11-04T04:15:00+00:00`.

**`store`**: a point-in-time event store. Every item has an `event_time` (when it happened) and an
`available_time` (when the system could first know it); reads filter on `available_time` only, so a story
published at 09:00 but first seen at 12:00 does not exist for an 11:00 replay. `EventStore.add` returns False
for a duplicate `(kind, key)`. Example:
`store = EventStore(make_session_factory()); store.add("story", "NIFTY|abc", event_time=t0, available_time=t0 + timedelta(hours=3), payload={"headline": "h"})`,
then `store.as_of(t0 + timedelta(hours=1), kinds=["story"])` returns `[]` and the same call at `t0 + timedelta(hours=3)` returns one item.

**`recording`**: `RecordingPriceSource` wraps a live price source and stores each price as a `price_tick`
stamped with the injected clock; `price_source_from_store` is the replay side, returning the latest tick
available as of the clock (0.0 when none); `import_shadow_db` copies the collector's stories into the store
(`observed_at` becomes `available_time`) using read-only SQL and can be repeated. Example:
`source = price_source_from_store(store, clock); await source(["NIFTY"])` gives `{'NIFTY': 100.0}` once a
tick at or before the clock exists, and `import_shadow_db("sqlite:///spike/shadow.db", store)` returns
`{"added": n, "duplicates": m}`.

**`cassette`**: recorded model outputs behind the router interface the agents already call. A `Cassette` is an
append-only JSON-lines file keyed by `cassette_key(model=, tier=, system_prompt=, prompt=)`;
`CassetteRouter(cassette, mode, quick_model=, deep_model=, inner=)` has three modes: `live` always calls the
real router and records, `cassette` only replays and raises `MissingCassetteEntry` on a miss, `mixed`
replays what it has and records the rest. Example:
`router = CassetteRouter(Cassette(Path("day.jsonl")), "cassette", quick_model="m", deep_model="m"); await router.generate("p", "s", "quick")`
returns the recorded answer for that exact model, tier, system prompt and prompt.

**`replay`**: runs a window of recorded prices through a real `AgentPod` on a controlled clock and returns a
`RunRecord` (decisions, final positions, realised PnL, config hash) with no database ids, order ids or
timestamps, so two replays of the same inputs have the same `digest()`. The spec carries a `data_class`
(`forward` or `plumbing_only`). It raises `ReplayDataError` for a window it cannot honestly replay (including
debate enabled without `anonymize: false`, because the judge prompt is shuffled at random, and a router whose
`quick_model` / `deep_model` differ from the pod config's, because the ledger would record a model the run did
not use) and `ReplayRunError` when the pod reports errors. The `ledger` argument is optional only until the
first scorer exists: the H1 scorer must pass a ledger so every scored run is counted as a trial (mandatory
registration is deferred to H1). Example:
`record = await replay(plumbing_day(), CassetteRouter(Cassette(path), "cassette", quick_model="m", deep_model="m"), prompts_dir=prompts)`;
the exit test `python -m pytest tests/harness/test_replay.py -q -k identically` records the plumbing day once
and shows the first record, a second replay and a third replay have the same digest.

**`fixtures`**: canned inputs for the runner. `plumbing_day()` is Wednesday 2026-11-04, 09:30 to 10:45 IST in
15-minute steps, NIFTY only, a price held at 100 then dropped to 89, through a stop at 90; the prices are invented
and the spec is `plumbing_only`, so it tests wiring and says nothing about any strategy. Example:
`write_stub_prompts(tmp_path / "prompts")` writes one stub prompt per agent and returns the directory to pass
as `prompts_dir`.

**`ledger`**: the config manifest and the trial ledger. `config_manifest(pod_config=, prompts_dir=, model_ids=)`
hashes the config, every `*.md` prompt and the model ids into parts and one hash, so any change shows up as a
different hash; `paper_clock_reset_needed` says whether a manifest change resets the paper-trading clock.
`TrialLedger` is append-only: every scored run gets a row, so the number of things tried is always known.
Example: `manifest = config_manifest(pod_config={"a": 1}, prompts_dir=prompts, model_ids=["m"])` gives parts
`config`, `models`, `prompts`; `TrialLedger(make_session_factory()).register(record, level="L3", label="plumbing_day")`
returns the row id (`replay(..., ledger=ledger)` registers its own record).

**`drills`**: the safety drill catalogue S1 to S12 and a runner. A drill is a test marked
`pytest.mark.drill("S<n>")`; marked tests are found by reading syntax trees and run in a child pytest process.
S9 is `pending` (see below); a drill with no test, or a failing test, makes the run fail. Example:
`collect_drill_tests()["S4"]` gives
`['tests/drills/test_new_drills.py::test_model_endpoint_down_places_no_entry_and_stops_still_close']`, and
`run_drills(["S4"])` gives `{'S4': 'passed'}`.

**`mutation`** and **`mutants`**: a mutation check breaks one safeguard in a copy of the tree and proves a
named safety test notices; the real tree is never edited. `mutants.MUTANTS` holds the six safeguards (M1 to
M6). A mutant that survives means its test is too weak; a snippet that is stale raises `ValueError`.
Example: `MUTANTS[0].id` is `M1-halt-not-rechecked`, and `run_mutant(MUTANTS[0], BACKEND_DIR, workdir)` returns a
`MutantResult` with `survived=False` when the test failed as it must.

**`gates`** and **`gates.yaml`**: the gate runner reports `pass`, `fail` or `cannot_conclude` for each gate
against a metrics file; it never changes a stage and never trips the kill switch. A gate cannot be concluded
when its metric is missing, when the metric is `plumbing_only` data but the gate needs `forward` data, when
`n_effective` is below the gate's `min_n`, or when the value is not a finite number. `cannot_conclude` is never
a pass. Thresholds live in `gates.yaml`; the owner changes them in review. Example:
`gates, h = load_gates(DEFAULT_GATES_PATH); evaluate_gates(gates, {"drill_violations": MetricValue(0.0, "plumbing_only", 12)}, now, gates_hash=h)`
gives `G-safety-invariants pass` and the other five gates `cannot_conclude`.

## Commands

All from `backend/` unless noted.

| What | Command |
| --- | --- |
| Safety drills (S1 to S12; S9 pending) | `python -m harness.drills` |
| Mutation checks (slow; six mutants) | `python -m harness.mutation` |
| Gate report | `python -m harness.gates --metrics metrics.json` |
| Collector heartbeat | from `backend/spike`: `.venv/Scripts/python -m laya_shadow.heartbeat --max-age-seconds 2700` |
| Harness tests | `ZERODHA_API_KEY=x ZERODHA_API_SECRET=y python -m pytest tests/harness -q` |

`KALYX_RUN_SLOW=1` only matters for the slow pytest test of the mutation checks (`tests/harness/test_mutation_full.py`);
the mutation CLI never reads it. The `ZERODHA_API_KEY` and `ZERODHA_API_SECRET` variables are only needed for a bare
pytest run (the drill and mutation runners set placeholder values for their child processes).

Drills exit 1 on any failed drill or any drill with no test, and 0 otherwise (pending is not a failure).
Mutation exits 1 if any mutant survives or errors. The gate report exits 0 whatever the verdicts are and 2
when a file cannot be read or is invalid; `metrics.json` is `{metric: {value, data_class, n_effective}}`.
The heartbeat check prints one line and exits 0 when the collector's last feed pass is recent enough, 1
otherwise (missing, stale, corrupt or in the future). Three missed 15-minute passes (2700 s) is the default.

## NSE archive sensor

`harness/sensors/nse_*.py` archives NSE's daily end-of-day files for later replay (design:
`docs/superpowers/specs/2026-11-24-nse-archive-sensor-design.md`). Raw bytes are kept untouched under
`backend/data/nse_archive/{kind}/{YYYY}/`, each file is registered in the event store (`backend/data/harness_store.db`,
kind `nse_file`), and the two small kinds are also parsed into compact items. `backend/data/` is gitignored and the files
are private: never exposed through an API, never redistributed.

The six file kinds (checked for the dates shown; 2019 is the start of the event-study scope):

| Kind | Coverage |
| --- | --- |
| Cash bhavcopy, old format | 2019-01-02 to 2024-07-05 |
| Cash bhavcopy, new (UDiFF) | 2024-06-28 onward |
| F&O bhavcopy, old format | 2019-01-02 to 2024-07-05 |
| F&O bhavcopy, new (UDiFF) | 2024-06-28 onward |
| Participant open interest | 2019-01-02 onward |
| All-indices close (incl. India VIX) | 2019-01-02 onward |

Both formats exist for 2024-06-28 to 2024-07-05. A cash or F&O day counts as complete if either format is held.

Commands, all from `backend/`:

```
python -m harness.sensors.nse_commands backfill --from 2019-01-01 [--to YYYY-MM-DD|today] [--retry-failed]
    [--recheck-no-session] [--max-no-session-streak 4] --accept-unreviewed-terms
python -m harness.sensors.nse_commands daily [--lookback-days 7] [--retry-failed] [--max-no-session-streak 4]
    --accept-unreviewed-terms
python -m harness.sensors.nse_commands verify --days N --accept-unreviewed-terms
python -m harness.sensors.nse_commands live-check --date YYYY-MM-DD --accept-unreviewed-terms
python -m harness.sensors.nse_commands status [--from YYYY-MM-DD] [--to YYYY-MM-DD|today]
```

`--root` and `--db` override the default locations (which come from the package location, not the current directory);
a relative path is resolved against the current directory once, so every stored path is absolute.
The days iterated are the weekdays plus a short list of weekend trading sessions (`EXTRA_SESSIONS` in
`nse_catalog.py`: Budget days, Diwali muhurat sessions, special Saturday sessions; only 2026-02-01 and 2026-11-08 are
confirmed, a wrong date costs a few 404s and shows as NO_SESSION). A day whose 15:30 IST close is still ahead of the
clock is not requested.
`backfill` and `daily` skip days already COMPLETE or NO_SESSION and resume from the manifest, so a stopped run can be
repeated. `daily` is meant for the evening (after about 19:30 IST) and catches up every undecided session day since
the last COMPLETE day in the manifest, and at least those of the last `--lookback-days` calendar days (default 7, so
5 or 6 weekdays): it starts at whichever of the two is earlier (the lookback alone before any day is complete), so
any number of missed evenings is repaired by the next run. It never asks a day after today, nor today before its
close. `verify` re-fetches the held files of the last N session days and records any
whose bytes changed as a revision (a new item, never an overwrite). `live-check` fetches one day into a temporary
store that is deleted afterwards and prints one line per kind and format (outcome, bytes, sha256 prefix, state); it
writes nothing under the default root. `status` reads the manifest only: it makes no request and never creates the
root or the database (before the first run it says nothing has been fetched).

**Failed files.** A small file that was saved but failed to parse keeps its hash and path on its manifest row; later
runs parse the held bytes again from disk (no request), and the parsed item takes the stored file item's
availability, so nothing becomes visible earlier than the file did. If the file is missing or its bytes changed, it
is fetched again. A FAILED row without a held file, or an ABSENT row, for a day past the 3-day grace window is not
asked again once it has 5 attempts (`MAX_ATTEMPTS`); `--retry-failed` asks those again. `status` still lists them as
gaps, marked `gave up after 5 attempts`. Pending rows (transient failures, anything inside the window) are never
capped.

**Holidays and blanket 404s.** A day whose small files both 404 past the grace window is NO_SESSION, but a run
settles it only once it vouches for it: when a later day in the same run has a held file, or when the run ends
normally. A run that ends early for any reason (a refusal, a breaker, Ctrl-C, a storage error, even a kill) leaves
those days pending, and the next run asks them again. A day is not NO_SESSION while any of its files is failing for a
reason other than a 404 (a server error, a timeout): it stays pending and is asked again, never capped. `daily` stops
reaching such a day once a later day is COMPLETE and it is older than the lookback; `status` still lists it, and a
`backfill` over that date asks it again. If a day would make more than 4 session days in a row NO_SESSION, counted in
the manifest across runs (days settled by earlier runs and the listed weekend sessions count; an undecided day with
nothing held is passed over), the run stops with exit 3, because a blanket 404 is likelier than a closure; none of that run of days stays settled.
With nightly `daily` runs during a blanket 404, the first four aging days settle, the fifth stops the run and
reopens them, and every later night stops again and settles nothing. For a genuine long closure,
`--max-no-session-streak N` (on `backfill` and `daily`) raises the threshold; a later run that adds a day next to
such a closure counts the whole run of days against its own threshold. `backfill --recheck-no-session` asks days
already settled as NO_SESSION again (for example after a blanket 404 was settled before this check existed).

**One run at a time.** `backfill`, `daily` and `verify` hold a lock file, `nse_archive.lock`, in the archive root for
the whole run (`live-check` locks the default root); `status` takes no lock. A second run exits 2 naming the lock file
and the PID recorded in it. The lock is removed when a run ends, including after Ctrl-C, a refusal or an error; if a
run was killed outright the file stays, and it may be deleted by hand only when no run is active.

Exit codes: 0 done, 2 usage, input or storage error (or another run holds the lock), 3 stopped by a refusal or a
circuit breaker, 130 interrupted. A storage failure partway through a run (an unwritable path, a full disk, a locked
database) prints one `error:` line and also exits 2; the manifest stays consistent and the same command resumes.

**Why the flag.** Every command that makes a real request refuses to start without `--accept-unreviewed-terms`
(exit 2, nothing created). NSE's terms for automated bulk download have not been reviewed and an address block is
possible, so the first live run is an explicit decision by the owner. The throttle is conservative: one request per
second plus jitter, three attempts with backoff, and the run stops at the first refusal (HTTP 401, 403 or 429 after
the transport's re-warm and the backoff), printing the date and URL and whether the cookie warm-up was itself
refused. Circuit breakers also stop a run with exit 3: 10 failed files in a row with no successful request in
between (a file fetched, or in `verify` a re-fetch that succeeded; a 404 neither counts nor resets, and neither does a
file that needed no request, such as a held file or one re-parsed from disk), or one kind and format failing
validation or parsing on 5 days in a row.
The manifest keeps everything fetched before a stop.

Request estimate (computed from the catalog, not measured): 2019-01-01 to 2026-11-26 has 2,073 session days
(weekdays plus the listed weekend sessions), four files a day and six on the six format-overlap days, so a clean
backfill is about 8,300 requests. That figure already includes the holidays, which answer 404 to their four
requests; retries of transient failures (up to three attempts each), the warm-up and retry on a 401 or 403, and days
asked again inside the grace window come on top. At one request a second that is roughly two and a half hours; the
run is resumable and can be done in pieces. The real backfill is the owner's run; nothing here has made one.

**Availability rule.** A file's `event_time` is the trading day's close, 15:30 IST. Its `available_time` is the earlier of
the real fetch time and an assumed bound of 08:00 IST on the next calendar day. If the fetch time wins the item is
`observed`; if the bound wins (an old file fetched long afterwards) it is `assumed`, so a replay never sees a
backfilled file before the morning after its day. The bound is a deliberately late guess, not a measured publication
time, so results that depend on `assumed` availability must say so. A revision is always `observed` at the time it was
seen.

**Day statuses.** A 404 is only provisional: inside the 3-day grace window it stays pending and is asked again. Per
session day, `status` reports:

- COMPLETE: every kind has a fetched file.
- NO_SESSION: both small files are absent past the grace window and no file is failing for another reason (a holiday).
- PARTIAL: some kinds fetched, others absent or failed past the grace window.
- FAILED: nothing fetched and a file keeps failing past the grace window (a gap, not a holiday).
- PENDING: not decided yet; more fetching or more time is needed. Transient failures (5xx, timeouts) are never
  NO_SESSION.

What it does not do:

- No live quotes: this is an end-of-day archive.
- No cash or F&O normalising: those files are stored as raw bytes only; the parsers for them are H1.
- No scheduling: nothing runs `daily` on a timer.
- No holiday calendar: holidays are learned from 404 pairs.
- The real backfill has not been run.

## Text storage (D12)

The collector keeps the full text of fetched articles and filings in the `story_text` table
(`backend/spike/laya_shadow`), for private replay only, on these conditions:

- private store: the table sits in the collector's own database and nowhere else;
- provenance fields on every row: `url`, `source`, `doc_kind`, `published_at`, `fetched_at`, `chars` and the
  sha256 `body_hash` that keys it;
- `terms_status` defaults to `unreviewed`; it moves to `allowed` or `restricted` only when a source's terms
  have been reviewed (`ShadowRecorder.set_terms_status(source, status)`);
- never exposed through an API;
- never sent to a hosted service.

## What H0 does not do

- Live price and model recording is NOT wired into the paper pod. `RecordingPriceSource` and a live-mode
  `CassetteRouter` exist, but nothing in `backend/app` uses them, so the exit criterion "one recorded day" is
  met only for the synthetic plumbing day, and forward data is not accumulating except article text (the
  collector's `story_text`). Wiring recording into the pod is the owner's call.
- Registering runs with the trial ledger is optional: mandatory registration is deferred to H1 (the scorer).
- The gate report does not yet carry the manifest hash, the run ids or the commit hash.
- No nightly scheduling: nothing runs the drills, mutation checks or gate report on a timer.
- No automatic halt on a gate failure: the gate runner only reports.
- S9 (a fake headline injected into the news path) is pending until the Phase 3 triage path exists.
- No staging environment.
- No statistics kit (H1) and no LLM eval kit (H2).

Known deferred minors that matter:

- The manifest hashes prompt files with CRLF read as LF, but `gates_hash` is the sha256 of the raw bytes of
  `gates.yaml`, so it still differs between a CRLF and an LF checkout.
- Gates with `min_n` 0 (`G-safety-invariants`, `G-data-freshness`, `G-live-paper-weeks`) can pass with
  `n_effective` 0, for instance `drill_violations` 0 from zero drills: whatever produces the metric must report
  a real count.
- S7 covers only the replay half (a price available after the clock is invisible, and a window with no price
  at or before its start is refused); the live half, where the running system flags stale data, is not covered.
- The heartbeat covers only the feed pass: it proves the poller loop is alive, not that body fetches or
  scoring succeeded.
