# NSE Archive Sensor: daily NSE files into the point-in-time event store

Date: 2026-11-24 | Branch: `feat/broker-abstraction` | Status: draft for approval
Part of: harness and evals track, step H1 (event study), `2026-11-05-kalyx-harness-and-evals-design.md`.
Items marked **(verified)** were checked on 2026-11-24 against NSE's public archive; everything else is a
proposal or my call.

## 1. Intent and why

The owner asked to use NSE bhavcopy data for analysis. The H1 event study needs years of daily market
data stamped with when it could first have been known, and the pre-event radar needs the same data going
forward. The two NSE MCP servers available in this session proved the data is rich enough, but they are
account-level connectors that the KALYX runtime cannot call (no endpoint in any project config). NSE
publishes the same data as public daily files, so the sensor fetches those itself.

**Goals**
- Backfill 2019-01-01 to today, then collect each new trading day.
- Keep the original files untouched (hash, size, source URL, fetch time) so any later parser can be rerun.
- Register every file in the harness event store with an honest `available_time`.
- Parse the two small files (participant open interest, index closes with India VIX) into compact event-store
  items now, because the first event-study features need them.

**Non-goals (v1)**
- No live or intraday quotes (no public file exists; scraping NSE's website endpoints is fragile).
- No normalising of the two big files (cash bhavcopy, F&O bhavcopy) into feature tables: which fields matter
  is decided by the first event-study features (H1), so those parsers are H1's first task.
- No scheduling on an always-on host (D1 undecided): runs by hand or Windows Task Scheduler for now.

**Anti-goals** (a failure even if it runs)
- A file stamped as known earlier than it was (look-ahead).
- A silent gap: a day missing because of a transient error looks the same as a holiday.
- Hammering NSE until our address is blocked.
- Re-publishing the files: private store only (same conditions as D12).

## 2. What NSE publishes (verified)

Base `https://nsearchives.nseindia.com/content/`; a cookie warm-up request to `https://www.nseindia.com/`
and a browser-like User-Agent are needed (plain requests were refused earlier in this project).

| Kind | Path pattern | Verified coverage | Size per day |
|---|---|---|---|
| Cash bhavcopy, old format | `historical/EQUITIES/{YYYY}/{MON}/cm{DD}{MON}{YYYY}bhav.csv.zip` | 2019-01-02 to 2024-07-05 | 0.07 to 0.11 MB |
| Cash bhavcopy, new (UDiFF) | `cm/BhavCopy_NSE_CM_0_0_0_{YYYYMMDD}_F_0000.csv.zip` | 2024-06-28 to 2026-11-20 | 0.16 to 0.21 MB |
| F&O bhavcopy, old | `historical/DERIVATIVES/{YYYY}/{MON}/fo{DD}{MON}{YYYY}bhav.csv.zip` | 2019-01-02 to 2024-07-05 | 0.44 to 0.76 MB |
| F&O bhavcopy, new | `fo/BhavCopy_NSE_FO_0_0_0_{YYYYMMDD}_F_0000.csv.zip` | 2024-06-28 to 2026-11-20 | 1.1 to 1.5 MB |
| Participant open interest | `nsccl/fao_participant_oi_{DDMMYYYY}.csv` | 2019-01-02 to 2026-11-20 | about 1 KB |
| All-indices close (incl. India VIX) | `indices/ind_close_all_{DDMMYYYY}.csv` | 2019-01-02 to 2026-11-20 | 8 to 18 KB |

- Both formats exist for 2024-06-28 to 2024-07-05; the old one is gone from 2024-07-08. Spot checks covered
  nine dates; I did not test every day or any date before 2019.
- A non-trading day returns HTTP 404. A real outage returns 5xx, 403, 429 or a timeout, which is a different
  thing and must not be recorded as "no session".
- Estimated download for 2019 to today: about 2 GB (roughly 1,900 trading days).

## 3. Approaches considered

| | How | Trade-off |
|---|---|---|
| **A. Archive fetcher (my pick)** | Our own throttled downloader of the public daily files into a local archive, registered in the event store | Works in the runtime, replayable, auditable; two file formats; terms of automated download unreviewed |
| B. Use the MCP servers | Query the connectors from a Claude session and save results | No runtime access; manual; no provenance for replays; fine for exploring only |
| C. Live scraping of NSE website endpoints | Poll NSE's JSON endpoints for quotes | Only way to get live data, but undocumented, bot-protected and breaks without notice; wait for D13 |

The owner picked backfill-first over forward-only (2026-11-24): the event study needs history, which NSE's
archive keeps.

## 4. Design

Module `backend/harness/sensors/nse_archive.py` (plain Python; standard library, SQLAlchemy; imports nothing
from `deepagents`, `langchain` or `backend/spike`), CLI:

- `python -m harness.sensors.nse_archive backfill --from 2019-01-01 --to today`
- `python -m harness.sensors.nse_archive daily` (latest trading day; run after about 19:30 IST)
- `python -m harness.sensors.nse_archive status` (coverage, gaps, pending days)

**Storage** (my call): raw files under `backend/data/nse_archive/{kind}/{YYYY}/{filename}`, a SQLite event
store at `backend/data/harness_store.db`, both gitignored.

**Event-store items** (kind `nse_file`): one per downloaded file with payload `{kind, format, trading_date,
url, sha256, bytes, path, fetched_at, availability, terms_status}`. Compact parsed items (kind
`participant_oi` and `index_close`) carry the table values and reference the `nse_file` item.

**Point-in-time rule** (my call, important):
- `event_time` = the trading date's close, 15:30 IST.
- Forward collection (`daily`): `available_time` = the real fetch time, `availability = "observed"`.
- Backfill: the true publication time of old files is unknown. `available_time` is the **earlier** of the
  real fetch time and an assumed bound of 08:00 IST on the next calendar day (before the 09:15 open, so
  any late publication that evening is covered); the bound is a named constant. If the bound wins (an old
  file fetched years later), `availability = "assumed"`; if the fetch time wins (a recent day fetched the
  same evening), `availability = "observed"`. A replay can therefore never see a backfilled file before the
  morning after its trading day. I did not verify NSE's real publication times; the bound is a deliberately
  late guess, and evidence tables must say when a result depends on assumed availability.

**Trading days and gaps:** each (trading date, kind) is `fetched`, `pending`, `absent` or `failed`. A day is
`no_session` only when both small files (participant OI and index close) return 404 **and** the date is
older than a 3-day grace window; inside the window every 404 stays `pending` and is retried on each run
(NSE may not have published yet). A 404 on one kind alone, after the window, is `missing_kind` and shows in
`status`. Transient failures (5xx, timeouts) are retried 3 times with backoff and then stay `pending`, never
`no_session`. `daily` catches up every pending or never-seen date since the last complete day, so a missed
evening is repaired by the next run. `backfill` resumes from the manifest and skips files it already holds.

**Politeness** (my call): one request per second with jitter; stop the run with a clear message on the first
403 or 429 after backoff (do not push on); cookie warm-up refreshed on expiry. Backfill of about 1,900 days
times six files is about 11,000 requests, so roughly three hours; it is resumable and can run in pieces.
Any command that makes a real request requires the flag `--accept-unreviewed-terms`, so the first live run
is an explicit act by the owner (see 6).

**Integrity:** each zip is opened and its CSV header checked before it is accepted; the original bytes are
stored and hashed; a re-fetch with a different hash is recorded as a revision, not overwritten.

**Item keys, revisions and the format overlap:** `nse_file` key = `{kind}|{format}|{trading_date}|{sha256[:16]}`,
so a revision is a new item (insert-only store), its `available_time` is its fetch time with
`availability = "observed"`, and parsed items are regenerated for it (their key carries the same hash);
`as_of` returns every version in order and consumers take the latest. For 2024-06-28 to 2024-07-05 both
formats are fetched and stored under distinct keys; the day's cash or F&O kind counts as complete if either
format is present, and the H1 parsers prefer the new format. Nothing re-fetches a held file during `backfill`
or `daily`, so revisions are found only by `verify --days N`, which re-fetches the last N trading days and
compares hashes (manual, off by default).

**Parsers (v1):** participant open interest (the "Client, DII, FII, Pro, TOTAL" table) and all-indices close
(index name, OHLC, change, volume, turnover, P/E, P/B, yield, including India VIX). A column change raises an
error that names the file and the unexpected header.

## 5. Constraints

- Private store only; never exposed through an API or sent to a hosted service; files are not redistributed.
- `terms_status` on each source starts `unreviewed` (NSE's terms on automated downloads are not reviewed;
  see 6).
- No wall-clock reads inside parsing or the point-in-time logic: the fetch time comes from an injected clock.
- Windows paths and line endings must work (the owner's machine); raw bytes are never re-encoded.

## 6. Open items

- **Terms and block risk (owner):** NSE's terms for automated bulk download are not reviewed, and an
  address block is possible. My default is the conservative throttle above, a stop on the first refusal,
  and no redistribution. The owner decides whether to proceed on that basis or review the terms first.
- Files before 2019-01-01 are untested; 2019 matches the event-study scope in the harness spec.
- Whether NSE re-publishes or corrects files is unknown; revisions are detected by hash, not assumed away.
- Holidays are learned from 404 pairs; the project's holiday file stays empty and is not used here.

## 7. Calls I made after an independent builder read (check these)

| Question raised | My call |
|---|---|
| Is a 404 final, and is it re-checked? | Provisional inside a 3-day grace window; states `fetched` / `pending` / `absent` / `failed`; `daily` catches up missed days (section 4) |
| Is 23:59 IST a safe publication bound, and what do recent days get? | Changed to the earlier of the fetch time and 08:00 IST the next day, labeled `observed` or `assumed`; real publication times not verified |
| Is a live backfill part of this build? | No. The build is code plus fake-fetcher tests plus a manual single-day live check; the real backfill is the owner's later run, gated by `--accept-unreviewed-terms` |
| How are revisions keyed and found? | Hash in the key, new item per revision, `verify --days N` finds them; nothing else re-fetches |
| Which format counts in the overlap? | Fetch and keep both, complete if either is present, H1 prefers the new one |

## 8. Left to the builder

Module layout inside `harness/sensors`, retry and backoff constants, the manifest table shape, the exact
status output, parser column mapping (inspect the real files), and tests with a fake fetcher (including the
July 2024 format boundary, a 404 pair, a transient failure that must not become "no session", an integrity
failure, a revision, and an assumed-availability backfill replay that cannot see a file early).
