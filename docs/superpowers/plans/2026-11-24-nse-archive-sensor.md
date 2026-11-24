# NSE Archive Sensor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a throttled, resumable downloader that archives NSE's public daily files (2019 onward) and registers each one, with an honest availability time, in the harness event store.

**Architecture:** A new package `backend/harness/sensors/` with small modules: a pure catalog (URLs, formats, time rules), a fetcher (cookie warm-up, throttle, retries, refusal stop), an archive store (raw files plus a manifest of per-day state), event-store registration, two parsers, an orchestrator for one trading day, and commands (`backfill`, `daily`, `verify`, `status`, `live-check`) behind a CLI. Everything takes injected transports and clocks, so tests never touch the network.

**Tech Stack:** Python 3.12, stdlib (`urllib`, `zipfile`, `hashlib`, `csv`, `zoneinfo`), SQLAlchemy (same version as the harness), pytest.

**Spec:** `docs/superpowers/specs/2026-11-24-nse-archive-sensor-design.md` (read sections 2, 4 and 5). Event store API it writes to: `backend/harness/store.py` (`EventStore.add / as_of / latest / count`, `make_session_factory(url=None, engine=None)`); clock type: `backend/harness/clock.py` (`Clock = Callable[[], datetime]`).

## Global Constraints

- Package location `backend/harness/sensors/`; imports nothing from `deepagents`, `langchain` or `backend/spike`; stdlib, SQLAlchemy, numpy and PyYAML only; dataclasses, not pydantic (app pins pydantic 2.5.0).
- "Private store only; never exposed through an API or sent to a hosted service; files are not redistributed."
- "`terms_status` on each source starts `unreviewed`."
- "No wall-clock reads inside parsing or the point-in-time logic: the fetch time comes from an injected clock."
- "Windows paths and line endings must work (the owner's machine); raw bytes are never re-encoded."
- Politeness: one request per second with jitter; 3 attempts with backoff for transient failures; stop the run on the first 403 or 429 after backoff; any real request requires the flag `--accept-unreviewed-terms`.
- A 404 is provisional inside a 3-day grace window; `no_session` needs both small files absent after the window.
- Point-in-time: `event_time` = 15:30 IST of the trading date; `available_time` = the earlier of the fetch time and 08:00 IST the next calendar day; `availability` is `observed` when the fetch time wins, else `assumed`.
- Tests run from `backend/` with `ZERODHA_API_KEY=x ZERODHA_API_SECRET=y python -m pytest tests/harness/sensors -q`; no test may make a real network request.
- Commit messages end with `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`. Nothing is pushed. The unrelated uncommitted `.gitignore` edit and `INTERVIEW_BRIEF.md` stay uncommitted (stage files by explicit path).

## Review Focus

1. **A late evening run.** A weekday inside the grace window whose files return 404 must stay `pending`, never `no_session` or `absent` (Task 6).
2. **A 200 response that is not the file** (an HTML error page, a truncated or empty zip) must be rejected as `failed` and never stored or registered (Task 3).
3. **Day boundaries across time zones.** `event_time` and the availability bound are computed in IST and stored as UTC; a weekend date and a date late in the month must not shift a day (Task 1, Task 4).
4. **Odd bytes.** A UTF-8 BOM, CRLF line endings and `-` placeholders in the parsed CSVs must parse, and the stored raw bytes must be identical to what was downloaded (Tasks 3, 5).
5. **Re-running after a partial failure** must not re-download held files or create duplicate event-store items, and a refusal midway must leave the manifest consistent for resuming (Task 7).

---

## File Structure

| Path | Responsibility |
|---|---|
| `backend/harness/sensors/__init__.py` | empty package marker |
| `backend/harness/sensors/nse_catalog.py` | kinds, formats, URLs, filenames, trading-day iteration, time rules |
| `backend/harness/sensors/nse_fetch.py` | transport interface, urllib transport, throttled retrying `Fetcher` |
| `backend/harness/sensors/nse_archive_store.py` | payload validation, raw-file storage, manifest table |
| `backend/harness/sensors/nse_register.py` | availability rule, `nse_file` and parsed item registration |
| `backend/harness/sensors/nse_parse.py` | participant open interest and all-indices-close parsers |
| `backend/harness/sensors/nse_archive.py` | `NseArchive`: fetch one trading day end to end |
| `backend/harness/sensors/nse_commands.py` | `backfill`, `daily`, `verify`, `status`, CLI `main` |
| `backend/tests/harness/sensors/` | one test file per module, following the sibling test directories' convention for `__init__.py` |
| `.gitignore` (modify, explicit line only) | `backend/data/` |
| `backend/harness/README.md` (modify) | a short "NSE archive sensor" section |

---

### Task 1: Catalog (URLs, formats, time rules)

**Files:**
- Create: `backend/harness/sensors/__init__.py`, `backend/harness/sensors/nse_catalog.py`
- Test: `backend/tests/harness/sensors/test_catalog.py`

**Interfaces:**
- Produces (all in `nse_catalog.py`):
  - `class FileKind(str, Enum)`: `CASH="cash"`, `FNO="fno"`, `PARTICIPANT_OI="participant_oi"`, `INDEX_CLOSE="index_close"`; `SMALL_KINDS = (FileKind.PARTICIPANT_OI, FileKind.INDEX_CLOSE)`.
  - `class FileFormat(str, Enum)`: `OLD="old"`, `NEW="new"`, `PLAIN="plain"`.
  - `BASE_URL = "https://nsearchives.nseindia.com/content/"`, `NEW_FIRST_DAY = date(2024, 6, 28)`, `OLD_LAST_DAY = date(2024, 7, 5)`.
  - `formats_for(kind: FileKind, day: date) -> tuple[FileFormat, ...]`: small kinds `(PLAIN,)`; CASH and FNO `(OLD,)` before `NEW_FIRST_DAY`, `(NEW, OLD)` from `NEW_FIRST_DAY` to `OLD_LAST_DAY` inclusive, `(NEW,)` after.
  - `url_for(kind, fmt, day: date) -> str` and `filename_for(kind, fmt, day) -> str` (last URL segment). Patterns from spec section 2, with the month in upper case (`JUN`) and `DDMMYYYY` / `YYYYMMDD` as given there.
  - `event_time_for(day: date) -> datetime` (15:30 IST as UTC-aware) and `assumed_available_time(day: date) -> datetime` (08:00 IST on the next calendar day, UTC-aware); constant `AVAILABILITY_BOUND_IST = time(8, 0)`.
  - `weekdays(start: date, end: date) -> Iterator[date]`: Monday to Friday, inclusive, no holiday logic.

- [ ] **Step 1: Write the failing tests** in `test_catalog.py`: `test_old_cash_url_for_a_2022_date` (`https://nsearchives.nseindia.com/content/historical/EQUITIES/2022/JUN/cm01JUN2022bhav.csv.zip`); `test_new_fno_url_for_a_2025_date` (`.../fo/BhavCopy_NSE_FO_0_0_0_20250102_F_0000.csv.zip`); `test_participant_oi_and_index_close_urls` (`.../nsccl/fao_participant_oi_03062024.csv`, `.../indices/ind_close_all_03062024.csv`); `test_formats_across_the_july_2024_boundary` (2024-06-27 is `(OLD,)`, 2024-06-28 and 2024-07-05 are `(NEW, OLD)`, 2024-07-08 is `(NEW,)`; small kinds always `(PLAIN,)`); `test_event_time_is_1530_ist_as_utc` (2024-06-04 gives `2024-06-04 10:00 UTC`); `test_assumed_bound_is_0800_ist_next_day` (2024-06-04 gives `2024-06-05 02:30 UTC`; a Friday gives Saturday 02:30 UTC; 2024-12-31 gives 2025-01-01 02:30 UTC); `test_weekdays_skip_weekends_and_include_both_ends`.
- [ ] **Step 2: Run** `python -m pytest tests/harness/sensors/test_catalog.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** the module with `zoneinfo.ZoneInfo("Asia/Kolkata")`; month names from an explicit tuple, not `strftime` (locale-proof).
- [ ] **Step 4: Run** the tests. Expected: all pass.
- [ ] **Step 5: Commit** `feat(sensors): NSE archive catalog`.

---

### Task 2: Fetcher (transport, throttle, retries, refusal stop)

**Files:**
- Create: `backend/harness/sensors/nse_fetch.py`
- Test: `backend/tests/harness/sensors/test_fetch.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) Response(status: int, body: bytes)`.
  - `class Transport(Protocol)`: `def get(self, url: str) -> Response` (may raise `OSError` or `TimeoutError`).
  - `class Outcome(str, Enum)`: `OK`, `NOT_FOUND`, `TRANSIENT`.
  - `@dataclass(frozen=True) FetchResult(outcome: Outcome, status: int | None, body: bytes = b"", detail: str = "")`.
  - `class RefusedError(RuntimeError)`: raised on 403 or 429 that persists after the backoff attempts; message names the URL and status.
  - `class Fetcher`: `__init__(self, transport: Transport, *, sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic, min_gap_s: float = 1.0, jitter_s: float = 0.3, max_attempts: int = 3, backoff_s: tuple[float, ...] = (2.0, 5.0, 15.0), rng: random.Random | None = None)`; `fetch(self, url: str) -> FetchResult`.
  - `class UrllibTransport`: `__init__(self, user_agent: str = <a browser-like string>, timeout_s: float = 40.0)`; `warm_up(self) -> None` (GET `https://www.nseindia.com/` to obtain cookies); `get(self, url) -> Response` with a cookie jar and `Referer: https://www.nseindia.com/`; re-runs `warm_up` once and retries on 401 or 403 before returning the response.

- [ ] **Step 1: Write the failing tests** using a `FakeTransport` (a list of scripted `Response` or exceptions per URL) and fake `sleep`/`monotonic`: `test_200_is_ok_with_body`; `test_404_is_not_found_and_not_retried`; `test_5xx_and_timeouts_are_retried_then_transient` (3 attempts, sleeps follow `backoff_s`, outcome `TRANSIENT`); `test_a_5xx_followed_by_200_succeeds`; `test_403_after_all_attempts_raises_refused_error_naming_the_url`; `test_429_raises_refused_error`; `test_consecutive_requests_are_spaced_by_at_least_min_gap` (fake monotonic advances only through fake sleep; assert the total slept time between two fetches is at least `min_gap_s` and at most `min_gap_s + jitter_s`); `test_jitter_is_deterministic_with_a_seeded_rng`.
- [ ] **Step 2: Run** `python -m pytest tests/harness/sensors/test_fetch.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `Fetcher` (the gap is enforced before each request using `monotonic`; the backoff list applies between attempts) and `UrllibTransport` (stdlib `urllib.request` with `http.cookiejar`; no network in tests: it gets no test beyond construction).
- [ ] **Step 4: Run** the tests. Expected: all pass.
- [ ] **Step 5: Commit** `feat(sensors): throttled retrying NSE fetcher`.

---

### Task 3: Archive store (validation, raw files, manifest)

**Files:**
- Create: `backend/harness/sensors/nse_archive_store.py`
- Test: `backend/tests/harness/sensors/test_archive_store.py`

**Interfaces:**
- Consumes: `FileKind`, `FileFormat`, `filename_for` (Task 1); `make_session_factory` from `harness.store`.
- Produces:
  - `class PayloadError(ValueError)`.
  - `validate_payload(kind: FileKind, fmt: FileFormat, body: bytes) -> None`: zip kinds must open as a zip, pass `testzip()`, contain exactly one `.csv` member with a header row whose first columns match the kind and format; plain kinds must start (after an optional UTF-8 BOM) with the expected header text. Raises `PayloadError` naming the kind and the problem for an HTML page, an empty body, a truncated zip or a wrong header. The implementer inspects ONE real file per kind and format to pin the header markers (fetch to a scratch directory, never commit it); tests use synthetic minimal files.
  - `class DayState(str, Enum)`: `FETCHED`, `PENDING`, `ABSENT`, `FAILED`.
  - `@dataclass(frozen=True) SavedFile(path: Path, sha256: str, bytes: int, is_revision: bool)`.
  - `@dataclass(frozen=True) ManifestRow(kind: FileKind, fmt: FileFormat, day: date, state: DayState, attempts: int, last_status: int | None, last_detail: str, sha256: str | None, path: str | None)`.
  - `class ArchiveStore`: `__init__(self, root: Path, session_factory)`; `save_file(self, kind, fmt, day: date, body: bytes) -> SavedFile` (validates first; writes atomically to `root/{kind}/{YYYY}/{filename}`; if a file with that name already exists with a different hash, writes `{filename}.{sha256[:8]}` and returns `is_revision=True`; identical bytes are not rewritten); `mark(self, kind, fmt, day, state: DayState, *, status: int | None = None, detail: str = "", sha256: str | None = None, path: str | None = None) -> None` (upserts the manifest row, increments `attempts`); `get(self, kind, fmt, day) -> ManifestRow | None`; `rows(self, start: date, end: date) -> list[ManifestRow]`.
  - Manifest table `nse_manifest` with a unique `(kind, format, trading_date)`; it uses its own `DeclarativeBase`, and `ArchiveStore.__init__` creates the table if missing.

- [ ] **Step 1: Write the failing tests**: `test_valid_zip_and_plain_files_pass_validation` (synthetic fixtures built in the test with `zipfile`); `test_html_error_page_with_200_is_rejected` (Review Focus 2); `test_empty_body_and_truncated_zip_are_rejected`; `test_wrong_header_is_rejected_naming_the_kind`; `test_bom_prefixed_plain_file_passes` (Review Focus 4); `test_saved_bytes_are_identical_to_the_input` (read back byte for byte, including CRLF); `test_saving_identical_bytes_twice_keeps_one_file`; `test_different_bytes_for_the_same_day_are_saved_as_a_revision_with_a_hash_suffix` (`is_revision=True`, both files exist); `test_manifest_upserts_and_counts_attempts`; `test_paths_work_under_a_tmp_path_on_windows_style_roots`.
- [ ] **Step 2: Run** `python -m pytest tests/harness/sensors/test_archive_store.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** with atomic writes (temp file in the same directory, then `os.replace`) and SHA-256 over the raw bytes.
- [ ] **Step 4: Run** the tests. Expected: all pass.
- [ ] **Step 5: Commit** `feat(sensors): validated raw-file archive and manifest`.

---

### Task 4: Event-store registration of files

**Files:**
- Create: `backend/harness/sensors/nse_register.py`
- Test: `backend/tests/harness/sensors/test_register.py`

**Interfaces:**
- Consumes: `EventStore` (`add(kind, key, event_time, available_time, payload, source="") -> bool`), `event_time_for`, `assumed_available_time`, `SavedFile`.
- Produces:
  - `availability_for(day: date, fetched_at: datetime) -> tuple[datetime, Literal["observed", "assumed"]]`: the earlier of `fetched_at` and `assumed_available_time(day)`; `observed` when `fetched_at` is not later than the bound, else `assumed`; raises `ValueError` for a naive `fetched_at`.
  - `@dataclass(frozen=True) RegisteredFile(key: str, available_time: datetime, availability: str, added: bool)`.
  - `register_file(events: EventStore, saved: SavedFile, *, kind: FileKind, fmt: FileFormat, day: date, url: str, fetched_at: datetime) -> RegisteredFile`: item kind `"nse_file"`, key `f"{kind.value}|{fmt.value}|{day:%Y-%m-%d}|{saved.sha256[:16]}"`, `event_time = event_time_for(day)`, `source="nse_archive"`, payload `{kind, format, trading_date, url, sha256, bytes, path, fetched_at (ISO), availability, terms_status: "unreviewed"}`.
  - **Revision rule:** a revision (`saved.is_revision`) is registered with `available_time = fetched_at` and `availability = "observed"` regardless of the bound (the revision did not exist before we saw it).

- [ ] **Step 1: Write the failing tests**: `test_old_file_fetched_years_later_is_assumed_at_the_bound` (day 2024-06-04, fetched 2026-11-24: `available_time == 2024-06-05 02:30 UTC`, `assumed`); `test_file_fetched_the_same_evening_is_observed_at_the_fetch_time` (fetched 2024-06-04 14:00 UTC: `available_time == fetched_at`, `observed`); `test_a_fetch_exactly_at_the_bound_is_observed`; `test_naive_fetched_at_is_rejected`; `test_registered_item_payload_and_key` (key contains the 16-character hash prefix, `terms_status == "unreviewed"`); `test_two_formats_for_one_day_get_distinct_keys`; `test_a_revision_is_a_new_item_observed_at_the_fetch_time` (uses `is_revision=True`); `test_registering_the_same_file_twice_adds_once` (`added` False the second time); `test_a_replay_clock_before_the_bound_cannot_see_a_backfilled_file` (event store `as_of` at 2024-06-05 02:29 UTC returns nothing, at 02:30 returns the item; Review Focus 3).
- [ ] **Step 2: Run** `python -m pytest tests/harness/sensors/test_register.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** both functions.
- [ ] **Step 4: Run** the tests. Expected: all pass.
- [ ] **Step 5: Commit** `feat(sensors): honest availability times for archived files`.

---

### Task 5: Parsers and parsed items

**Files:**
- Create: `backend/harness/sensors/nse_parse.py`
- Test: `backend/tests/harness/sensors/test_parse.py`

**Interfaces:**
- Consumes: `EventStore`, `RegisteredFile` (Task 4).
- Produces:
  - `class ParseError(ValueError)`: message names the filename and the unexpected header.
  - `parse_participant_oi(body: bytes, *, filename: str) -> dict`: returns `{"trading_date": "YYYY-MM-DD", "participants": {"Client": {...}, "DII": {...}, "FII": {...}, "Pro": {...}, "TOTAL": {...}}}` where each inner dict maps snake_case column names (`future_index_long`, `option_index_put_short`, `total_long_contracts` and so on) to ints. The date comes from the title row ("... as on Jun 03,2024"); the header row's trailing tab and whitespace are stripped.
  - `parse_index_close(body: bytes, *, filename: str) -> dict`: returns `{"trading_date": "YYYY-MM-DD", "indices": {name: {"open", "high", "low", "close", "points_change", "pct_change", "volume", "turnover_cr", "pe", "pb", "div_yield"}}}` with floats and `None` for `-` or blank (as in the India VIX row). Source columns: `Index Name, Index Date, Open Index Value, High Index Value, Low Index Value, Closing Index Value, Points Change, Change(%), Volume, Turnover (Rs. Cr.), P/E, P/B, Div Yield`; dates are `DD-MM-YYYY`.
  - `register_parsed(events: EventStore, registered: RegisteredFile, kind: FileKind, parsed: dict, *, day: date) -> bool`: item kind `"participant_oi"` or `"index_close"`, key `f"{day:%Y-%m-%d}|{registered.key.rsplit('|', 1)[1]}"`, the same `event_time`, `available_time` and `source` as the file item, payload `{**parsed, "file_key": registered.key}`.

- [ ] **Step 1: Write the failing tests** with small inline fixtures that copy the real header layout (the participant file's first line is `"Participant wise Open Interest (no. of contracts) in Equity Derivatives as on Jun 03,2024"`, doubled quotes, then the header row, then the five rows): `test_participant_oi_values_and_date` (FII `future_index_short`, TOTAL rows balance); `test_participant_oi_strips_header_whitespace_and_tab`; `test_index_close_values_and_vix_row_with_dashes_as_none`; `test_crlf_and_utf8_bom_are_tolerated` (Review Focus 4); `test_an_unexpected_header_raises_parse_error_naming_file_and_header`; `test_a_row_with_a_non_numeric_value_raises_parse_error`; `test_parsers_never_read_wall_time` (monkeypatch `datetime`/`time` access is unnecessary: assert the module source contains no `now(` or `time.time`); `test_register_parsed_copies_times_and_links_the_file_key`.
- [ ] **Step 2: Run** `python -m pytest tests/harness/sensors/test_parse.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** with the `csv` module on decoded text (`utf-8-sig`); decoding is for parsing only, never for storage.
- [ ] **Step 4: Run** the tests. Expected: all pass.
- [ ] **Step 5: Commit** `feat(sensors): participant open interest and index close parsers`.

---

### Task 6: `NseArchive`: one trading day end to end

**Files:**
- Create: `backend/harness/sensors/nse_archive.py`
- Test: `backend/tests/harness/sensors/test_nse_archive.py`

**Interfaces:**
- Consumes: `Fetcher`, `FetchResult`, `Outcome`, `RefusedError` (Task 2); `ArchiveStore`, `DayState`, `PayloadError`, `ManifestRow` (Task 3); `register_file` (Task 4); `parse_*`, `register_parsed` (Task 5); `formats_for`, `url_for`, `SMALL_KINDS` (Task 1); `EventStore`; `Clock`.
- Produces:
  - `class DayStatus(str, Enum)`: `COMPLETE`, `NO_SESSION`, `PARTIAL`, `PENDING`.
  - `@dataclass(frozen=True) DayReport(day: date, status: DayStatus, kinds: dict[str, str])` (kind value to a short outcome: `fetched`, `held`, `pending`, `absent`, `failed`).
  - `class NseArchive`: `__init__(self, *, fetcher: Fetcher, archive: ArchiveStore, events: EventStore, clock: Clock, grace_days: int = 3)`; `fetch_day(self, day: date) -> DayReport`; `day_status(self, day: date, today: date) -> DayStatus` (computed from the manifest only, no network).
  - `today` for grace maths is `clock().astimezone(IST).date()`; `fetched_at = clock()`.

- [ ] **Step 1: Write the failing tests** with a scripted fake transport, `ArchiveStore` on `tmp_path`, an in-memory `EventStore` and a controlled clock: `test_a_normal_day_fetches_registers_and_parses_all_kinds` (4 kinds fetched; `participant_oi` and `index_close` items exist; manifest rows `FETCHED`; status `COMPLETE`); `test_held_files_are_not_fetched_again` (second call makes zero requests); `test_overlap_day_fetches_both_formats_and_is_complete_with_either` (2024-07-01 requests new and old for cash and F&O); `test_404_inside_the_grace_window_stays_pending` (clock three days after the date minus one second: Review Focus 1); `test_both_small_files_404_after_the_window_is_no_session`; `test_one_small_file_404_after_the_window_is_partial_not_no_session`; `test_a_transient_failure_is_pending_never_no_session` (5xx on all attempts); `test_an_html_200_is_failed_and_nothing_is_registered` (Review Focus 2: no archive file, no event-store item, state `FAILED`); `test_a_refusal_propagates_and_marks_nothing_complete` (`RefusedError` escapes; the files fetched earlier that day stay `FETCHED`); `test_a_revision_is_registered_when_a_held_file_changes_via_force` is NOT here (verify is Task 7).
- [ ] **Step 2: Run** `python -m pytest tests/harness/sensors/test_nse_archive.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement `fetch_day`**: for each kind and each format in `formats_for`, skip when the manifest row is `FETCHED`; fetch; on `OK` validate, save, register, parse (small kinds) and mark `FETCHED`; on `PayloadError` mark `FAILED`; on `NOT_FOUND` mark `PENDING` inside the grace window else `ABSENT`; on `TRANSIENT` mark `PENDING`. `day_status`: `COMPLETE` when every kind has at least one `FETCHED` format; `NO_SESSION` when both small kinds are `ABSENT` and the date is past the window; `PARTIAL` when some kind is `FETCHED` and any other kind is `ABSENT` or `FAILED` past the window; otherwise `PENDING`.
- [ ] **Step 4: Run** the tests. Expected: all pass.
- [ ] **Step 5: Commit** `feat(sensors): fetch a whole trading day with provisional 404s`.

---

### Task 7: Commands (`backfill`, `daily`, `verify`, `status`)

**Files:**
- Create: `backend/harness/sensors/nse_commands.py`
- Test: `backend/tests/harness/sensors/test_commands.py`

**Interfaces:**
- Consumes: `NseArchive`, `DayReport`, `DayStatus` (Task 6), `weekdays` (Task 1), `ArchiveStore.rows`, `register_file` and the fetch path for revisions.
- Produces:
  - `@dataclass(frozen=True) RunSummary(days_processed: int, complete: int, no_session: int, partial: int, pending: int, stopped_by_refusal: bool, message: str)`.
  - `backfill(archive: NseArchive, start: date, end: date, *, today: date, progress: Callable[[DayReport], None] | None = None) -> RunSummary`: iterates `weekdays(start, end)`, skips days already `COMPLETE` or `NO_SESSION` per `archive.day_status`, processes the rest; on `RefusedError` returns a summary with `stopped_by_refusal=True` and a message naming the date and URL (the manifest is consistent for resuming).
  - `daily(archive: NseArchive, *, today: date, lookback_days: int = 7) -> RunSummary`: processes every weekday from `today - lookback_days` through `today` that is not `COMPLETE` or `NO_SESSION` (catches up missed evenings and retries pending days).
  - `@dataclass(frozen=True) Revision(kind: str, fmt: str, day: date, old_sha256: str, new_sha256: str)`; `verify(archive: NseArchive, *, today: date, days: int) -> list[Revision]`: re-fetches the files of the last `days` weekdays that are `FETCHED`, and for a different hash saves it as a revision and registers it (observed at the fetch time); identical bytes change nothing.
  - `@dataclass(frozen=True) StatusReport(start: date, end: date, counts: dict[str, int], gaps: list[tuple[date, str]])`; `status(archive: NseArchive, start: date, end: date, *, today: date) -> StatusReport` (reads the manifest only; `gaps` lists dates that are `PARTIAL` or `PENDING` with the missing kinds).

- [ ] **Step 1: Write the failing tests** (fake transport; two or three weekdays; controlled clock): `test_backfill_fetches_each_weekday_once_and_skips_weekends`; `test_rerunning_backfill_makes_no_requests_and_adds_no_items` (Review Focus 5); `test_backfill_resumes_after_a_refusal_midway` (the first run stops at day 2 with `stopped_by_refusal=True`; the second run fetches only the remaining files; event-store item count equals the number of distinct files); `test_backfill_reports_no_session_for_a_weekday_holiday_pair_of_404s_past_the_window`; `test_daily_catches_up_a_missed_evening`; `test_daily_retries_pending_days_inside_the_window`; `test_verify_registers_a_revision_when_bytes_differ_and_nothing_when_identical`; `test_status_lists_partial_and_pending_gaps`.
- [ ] **Step 2: Run** `python -m pytest tests/harness/sensors/test_commands.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the four functions on top of `NseArchive`; `verify` uses the fetcher directly for each held file's URL.
- [ ] **Step 4: Run** the tests. Expected: all pass.
- [ ] **Step 5: Commit** `feat(sensors): backfill, daily catch-up, verify and status`.

---

### Task 8: CLI, gitignore and README

**Files:**
- Modify: `backend/harness/sensors/nse_commands.py` (add `main`), `.gitignore` (add the single line `backend/data/`, staging only that hunk), `backend/harness/README.md` (a short "NSE archive sensor" section)
- Test: `backend/tests/harness/sensors/test_cli.py`

**Interfaces:**
- Produces: `main(argv: list[str] | None = None) -> int` and `if __name__ == "__main__"` guard in `nse_commands.py`, plus `backend/harness/sensors/__main__.py` is NOT needed: the entry point is `python -m harness.sensors.nse_commands`. Subcommands `backfill --from YYYY-MM-DD [--to YYYY-MM-DD|today]`, `daily`, `verify --days N`, `status [--from ... --to ...]`, `live-check --date YYYY-MM-DD`; shared options `--root` (default `backend/data/nse_archive` resolved from the package location, not the cwd), `--db` (default `backend/data/harness_store.db`), `--accept-unreviewed-terms`. Exit codes: 0 success, 2 usage or missing flag, 3 stopped by refusal.
- A command that makes a real request (`backfill`, `daily`, `verify`, `live-check`) without `--accept-unreviewed-terms` prints one line explaining the unreviewed NSE terms and exits 2 before any transport is created. `status` needs no flag and makes no request. `live-check` fetches one given trading day into a temporary root and event store, prints one line per kind (outcome, bytes, sha256 prefix) and writes nothing under the default root.
- The CLI builds the real `UrllibTransport`, `Fetcher`, `ArchiveStore`, `EventStore` (file-backed SQLite at `--db`) and a system-clock; `main` accepts an optional `transport` keyword (default `None`) so tests inject a fake and never touch the network.

- [ ] **Step 1: Write the failing tests**: `test_real_request_commands_refuse_without_the_flag` (exit 2, fake transport never called, for `backfill`, `daily`, `verify`, `live-check`); `test_status_runs_without_the_flag_and_makes_no_request`; `test_backfill_with_the_flag_runs_against_a_fake_transport_and_exits_0`; `test_a_refusal_exits_3_and_prints_the_date_and_url`; `test_default_paths_are_independent_of_the_cwd` (compute the defaults from two different cwd values and compare); `test_live_check_writes_nothing_under_the_default_root`; `test_bad_date_exits_2`.
- [ ] **Step 2: Run** `python -m pytest tests/harness/sensors/test_cli.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `main` with `argparse`; add `backend/data/` to `.gitignore` (stage only that line); write the README section (what it archives, the six file kinds and coverage from the spec, the three commands, the flag and why, the availability rule, the "does not do" list: no live quotes, no cash or F&O normalising, no scheduling).
- [ ] **Step 4: Run** `python -m pytest tests/harness/sensors -q`, then the whole backend suite once. Expected: all pass, no regressions.
- [ ] **Step 5: Commit** `feat(sensors): NSE archive CLI with the terms flag, plus docs`.

---

## Self-review

- **Spec coverage:** section 2 file kinds and formats: Task 1; fetching, throttle, retries, refusal stop, cookie warm-up: Task 2; integrity, raw storage, revisions' files: Task 3; point-in-time rule, key scheme, revisions as new items: Task 4; compact parsed items: Task 5; 404 states, grace window, `no_session`/`missing_kind`, overlap handling: Task 6; backfill, daily catch-up, verify, status: Task 7; flag, defaults, gitignore, README, live check: Task 8. Not in this plan by design: the real backfill run, scheduling, cash and F&O normalisers (H1), live quotes.
- **Type consistency:** `FileKind`, `FileFormat`, `DayState`, `DayStatus`, `SavedFile`, `RegisteredFile`, `DayReport`, `RunSummary` are defined once and reused with the same names.
- **Proportion:** the plan states interfaces, test names and the values the spec pins; function bodies are left to the implementer.
